"""dashyard's own state: dashboard definitions and instance records, as objects in S3.

There is no database. This is the only module that touches dashyard's bucket, and it never
touches a dashboard's data.
"""

import hashlib
import json
import secrets

import boto3
from botocore.exceptions import ClientError

from . import contract
from .config import Settings

# What S3 answers when a conditional write loses: the condition failed, or (for a create)
# another write to the same key was in flight.
CONFLICT_CODES = ("PreconditionFailed", "ConditionalRequestConflict", "412", "409")


def _digest(person: str) -> str:
    """People are filed under a digest of their email, not the email itself."""
    return hashlib.sha256(person.encode()).hexdigest()


# The format of what dashyard keeps in its bucket. Raise it, and add a migration below, in
# any release that changes stored records so that the release before could not read them.
STATE_FORMAT = 1
FORMAT_KEY = "system/format.json"

# format N -> a function that brings a bucket from format N to N+1. Each is given the
# Storage, must be safe to run twice (two dashyards may start at once, or one may die
# half-way), and must leave records the previous release wrote readable until it is done.
MIGRATIONS: dict[int, object] = {}


class StateTooNew(RuntimeError):
    """The bucket was written by a newer dashyard than this one."""


class Conflict(Exception):
    """The object was changed by someone else since it was read."""


class Storage:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.bucket = settings.bucket
        if settings.is_aws:  # the task role may use the state bucket, and no other
            self.s3 = boto3.client("s3", region_name=settings.region)
        else:
            self.s3 = boto3.client(
                "s3",
                endpoint_url=settings.s3_endpoint_url,
                aws_access_key_id=settings.s3_access_key,
                aws_secret_access_key=settings.s3_secret_key,
                region_name=settings.region,
                verify=settings.s3_ca_bundle or None,
            )

    def ensure_bucket(self) -> None:
        """Local convenience; in AWS the bucket is created by the stack."""
        try:
            self.s3.head_bucket(Bucket=self.bucket)
        except ClientError:
            self.s3.create_bucket(Bucket=self.bucket)

    def _put(
        self, key: str, body: str, content_type: str, *, version: str | None = None,
        create_only: bool = False,
    ) -> None:  # fmt: skip
        """Write an object. With ``version`` (from ``_read``) only if it is still that
        version; with ``create_only`` only if it does not exist. Otherwise raises Conflict:
        S3 itself checks, so this holds between processes, not just threads."""
        condition = {}
        if version is not None:
            condition["IfMatch"] = version
        elif create_only:
            condition["IfNoneMatch"] = "*"
        try:
            self.s3.put_object(
                Bucket=self.bucket, Key=key, Body=body.encode(), ContentType=content_type,
                **condition,
            )  # fmt: skip
        except ClientError as e:
            if condition and e.response["Error"]["Code"] in CONFLICT_CODES:
                raise Conflict(key) from e
            raise

    def _read(self, key: str) -> tuple[str | None, str | None]:
        """An object's text and its version (ETag), or (None, None) if there is none."""
        try:
            found = self.s3.get_object(Bucket=self.bucket, Key=key)
        except ClientError as e:
            if e.response["Error"]["Code"] in ("NoSuchKey", "404"):
                return None, None
            raise
        return found["Body"].read().decode(), found["ETag"]

    def _get(self, key: str) -> str | None:
        return self._read(key)[0]

    def _update(self, key: str, content_type: str, change, default: str) -> str:
        """Read, change and write back an object without losing anyone else's change:
        if it was written in between, start again from what is there now. ``change`` gets
        the current text and returns the new one, or None to leave it as it is."""
        for _ in range(8):
            text, version = self._read(key)
            new = change(text if text is not None else default)
            if new is None:
                return text if text is not None else default
            try:
                self._put(key, new, content_type, version=version, create_only=version is None)
                return new
            except Conflict:
                continue
        raise Conflict(key)

    def check_format(self, release: str = "") -> int:
        """Make sure this dashyard can read what is in the bucket, bringing older state up
        to date first. Called once at start, before anything else is read.

        A bucket with no marker is a new one, or one from before there was a marker: both
        are format 1. Returns the format the bucket was found in."""
        found = json.loads(self._get(FORMAT_KEY) or '{"format": 1}')["format"]
        if found > STATE_FORMAT:
            raise StateTooNew(
                f"the state in bucket '{self.bucket}' is in format {found}, written by a newer "
                f"dashyard; this one reads up to format {STATE_FORMAT}. Deploy the newer "
                "release again. Rolling back past a format change needs the bucket restored "
                "to how it was before the upgrade (in AWS it keeps earlier versions for 30 days)"
            )
        for step in range(found, STATE_FORMAT):
            MIGRATIONS[step](self)

            def advance(text: str, step=step) -> str | None:
                if json.loads(text)["format"] > step:
                    return None  # another dashyard, starting at the same time, recorded it
                return json.dumps({"format": step + 1, "release": release})

            self._update(FORMAT_KEY, "application/json", advance, '{"format": 1}')
        if self._get(FORMAT_KEY) is None:
            try:
                marker = json.dumps({"format": STATE_FORMAT, "release": release})
                self._put(FORMAT_KEY, marker, "application/json", create_only=True)
            except Conflict:
                pass  # another dashyard wrote it first
        return found

    def secret(self) -> str:
        """The secret that signs dashyard's cookies: made once, then kept in the bucket, so
        a restart does not sign everyone out. No dashboard can read this bucket."""
        key = "system/secret"
        value = self._get(key)
        if value is None:
            value = secrets.token_urlsafe(48)
            try:  # two dashyards starting at once must end up with the same secret
                self._put(key, value, "text/plain", create_only=True)
            except Conflict:
                value = self._get(key)
        return value

    # dashboards (the YAML exactly as registered)

    def put_dashboard(self, name: str, yaml_text: str, version: str | None = None) -> None:
        """Save a definition. With ``version``: only if nobody has saved it since that
        version was read (raises Conflict otherwise)."""
        self._put(contract.dashboard_key(name), yaml_text, "application/yaml", version=version)

    def read_dashboard(self, name: str) -> tuple[str | None, str | None]:
        """A definition's text and its version, for an edit that must not overwrite
        someone else's."""
        return self._read(contract.dashboard_key(name))

    def get_dashboard_text(self, name: str) -> str | None:
        return self._get(contract.dashboard_key(name))

    def get_dashboard(self, name: str) -> contract.DashboardSpec | None:
        text = self.get_dashboard_text(name)
        return contract.parse_dashboard(text) if text is not None else None

    def list_names(self) -> list[str]:
        """The names of the registered dashboards, without reading any of them."""
        prefix = contract.DASHBOARDS_PREFIX
        names = []
        for page in self.s3.get_paginator("list_objects_v2").paginate(
            Bucket=self.bucket, Prefix=prefix, Delimiter="/"
        ):
            names += [p["Prefix"][len(prefix) : -1] for p in page.get("CommonPrefixes", [])]
        return sorted(names)

    def list_dashboards(self) -> list[contract.DashboardSpec]:
        specs = (self.get_dashboard(n) for n in self.list_names())
        return [s for s in specs if s is not None]

    def delete_definition(self, name: str) -> None:
        self.s3.delete_object(Bucket=self.bucket, Key=contract.dashboard_key(name))

    def delete_instance(self, name: str) -> None:
        for key in (contract.instance_key(name), contract.log_key(name)):
            self.s3.delete_object(Bucket=self.bucket, Key=key)

    # usage: who opened a dashboard and how long it ran (see contract.apply_usage)

    def get_usage(self, name: str) -> dict:
        return json.loads(self._get(contract.usage_key(name)) or "{}")

    def record_usage(self, name: str, event: str, who: str, at: float) -> None:
        """Count one event, without losing one counted by another process meanwhile."""
        self._update(
            contract.usage_key(name),
            "application/json",
            lambda text: json.dumps(contract.apply_usage(json.loads(text), event, who, at)),
            "{}",
        )

    # the last output of a dashboard's previous container, kept when it stops

    def put_log(self, name: str, text: str) -> None:
        self._put(contract.log_key(name), text, "text/plain")

    def get_log(self, name: str) -> str:
        return self._get(contract.log_key(name)) or ""

    # which GitHub repository may deploy which dashboard (YAML, as saved)

    def get_deployers_text(self) -> str:
        return self._get("system/deployers.yaml") or ""

    def read_deployers(self) -> tuple[str, str | None]:
        text, version = self._read("system/deployers.yaml")
        return text or "", version

    def put_deployers(self, yaml_text: str, version: str | None = None) -> None:
        self._put("system/deployers.yaml", yaml_text, "application/yaml", version=version)

    def get_deployer_pins(self) -> dict[str, str]:
        """ "<dashboard>/<owner/repo>" -> the GitHub repository id that first deployed it."""
        return json.loads(self._get("system/deployer-pins.json") or "{}")

    def update_deployer_pins(self, change) -> dict[str, str]:
        """Change the pins safely against other writers. ``change`` gets the current pins
        and returns the new ones, or None to leave them. Returns the pins as they now are."""

        def as_text(text: str) -> str | None:
            new = change(json.loads(text))
            return None if new is None else json.dumps(new)

        return json.loads(
            self._update("system/deployer-pins.json", "application/json", as_text, "{}")
        )

    # the audit log: one small object per event, never changed afterwards

    def put_audit(self, record: dict) -> None:
        scope = record.get("dashboard") or "_system"
        stamp = record["at"].replace("-", "").replace(":", "")
        key = f"audit/{scope}/{stamp}-{secrets.token_hex(3)}.json"
        self._put(key, json.dumps(record), "application/json")

    def list_audit(self, scope: str, limit: int = 25) -> list[dict]:
        """The most recent events of a dashboard (or ``_system``), newest first."""
        keys = [
            obj["Key"]
            for page in self.s3.get_paginator("list_objects_v2").paginate(
                Bucket=self.bucket, Prefix=f"audit/{scope}/"
            )
            for obj in page.get("Contents", [])
        ]
        recent = sorted(keys)[-limit:]
        return [json.loads(text) for key in reversed(recent) if (text := self._get(key))]

    # "sign this person out everywhere": sessions that began before this moment are over

    def put_ended(self, person: str, moment: float) -> None:
        self._put(
            f"system/ended/{_digest(person)}.json",
            json.dumps({"before": moment}),
            "application/json",
        )

    def get_ended(self, person: str) -> float:
        text = self._get(f"system/ended/{_digest(person)}.json")
        return float(json.loads(text)["before"]) if text else 0.0

    # instances

    def put_instance(self, instance: contract.Instance) -> None:
        key = contract.instance_key(instance.name)
        self._put(key, instance.model_dump_json(), "application/json")

    def change_instance(self, name: str, change) -> contract.Instance | None:
        """Change a dashboard's instance record without overwriting what another dashyard
        process wrote meanwhile. ``change`` is given the record as it is now (or None) and
        returns the record to store, or None to leave it. It may be called more than once.
        Returns the record as it then stands."""

        def as_text(text: str) -> str | None:
            current = contract.Instance.model_validate_json(text) if text else None
            wanted = change(current)
            return None if wanted is None else wanted.model_dump_json()

        text = self._update(contract.instance_key(name), "application/json", as_text, "")
        return contract.Instance.model_validate_json(text) if text else None

    def get_instance(self, name: str) -> contract.Instance | None:
        text = self._get(contract.instance_key(name))
        return contract.Instance.model_validate_json(text) if text is not None else None
