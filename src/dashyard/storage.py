"""dashyard's own state: dashboard definitions and instance records, as objects in S3.

There is no database. This is the only module that touches dashyard's bucket, and it never
touches a dashboard's data.
"""

import json
import secrets

import boto3
from botocore.exceptions import ClientError

from . import contract
from .config import Settings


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

    def _put(self, key: str, body: str, content_type: str) -> None:
        self.s3.put_object(
            Bucket=self.bucket, Key=key, Body=body.encode(), ContentType=content_type
        )

    def _get(self, key: str) -> str | None:
        try:
            return self.s3.get_object(Bucket=self.bucket, Key=key)["Body"].read().decode()
        except ClientError as e:
            if e.response["Error"]["Code"] in ("NoSuchKey", "404"):
                return None
            raise

    def secret(self) -> str:
        """The secret that signs dashyard's cookies: made once, then kept in the bucket, so
        a restart does not sign everyone out. No dashboard can read this bucket."""
        key = "system/secret"
        value = self._get(key)
        if value is None:
            value = secrets.token_urlsafe(48)
            self._put(key, value, "text/plain")
        return value

    # dashboards (the YAML exactly as registered)

    def put_dashboard(self, name: str, yaml_text: str) -> None:
        self._put(contract.dashboard_key(name), yaml_text, "application/yaml")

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

    # the last output of a dashboard's previous container, kept when it stops

    def put_log(self, name: str, text: str) -> None:
        self._put(contract.log_key(name), text, "text/plain")

    def get_log(self, name: str) -> str:
        return self._get(contract.log_key(name)) or ""

    # which GitHub repository may deploy which dashboard (YAML, as saved)

    def get_deployers_text(self) -> str:
        return self._get("system/deployers.yaml") or ""

    def put_deployers(self, yaml_text: str) -> None:
        self._put("system/deployers.yaml", yaml_text, "application/yaml")

    def get_deployer_pins(self) -> dict[str, str]:
        """ "<dashboard>/<owner/repo>" -> the GitHub repository id that first deployed it."""
        return json.loads(self._get("system/deployer-pins.json") or "{}")

    def put_deployer_pins(self, pins: dict[str, str]) -> None:
        self._put("system/deployer-pins.json", json.dumps(pins), "application/json")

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

    # instances

    def put_instance(self, instance: contract.Instance) -> None:
        key = contract.instance_key(instance.name)
        self._put(key, instance.model_dump_json(), "application/json")

    def get_instance(self, name: str) -> contract.Instance | None:
        text = self._get(contract.instance_key(name))
        return contract.Instance.model_validate_json(text) if text is not None else None
