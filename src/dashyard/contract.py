"""The dashboard contract: dashboard.yaml, the instance record, and the S3 layout.

See docs/dashboard-contract.md. Validation reports every problem at once, in plain words.
"""

import hashlib
import re
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

# The name becomes a DNS label (sales.<apps domain>), a container name and part of an IAM
# role name, so it is kept short and plain.
NAME = r"^[a-z]([a-z0-9-]{0,38}[a-z0-9])?$"
NAME_RE = re.compile(NAME)
# Hosts dashyard keeps for itself, now or later. A dashboard may not take them.
RESERVED_NAMES = frozenset({"login", "auth", "admin", "www", "api"})
# A Secrets Manager secret name, optionally followed by ":key" for one field of a JSON secret.
SECRET_REF_RE = re.compile(r"^[A-Za-z0-9/_+=.@-]{1,400}(:[A-Za-z0-9_.-]{1,128})?$")
DIGEST_RE = re.compile(r"@sha256:[0-9a-f]{64}$")
BUCKET_RE = re.compile(r"^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$")
# Characters S3 documents as safe in keys. Notably no "*", "?" or "$": a data location ends
# up in an IAM policy, where those would mean something.
PREFIX_RE = re.compile(r"^[A-Za-z0-9!_.'()/=+@, -]*$")
ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
# dashyard sets these itself; a dashboard.yaml may not override them.
RESERVED_ENV = ("AWS_", "DASHYARD_")
SECRET_WORDS = ("PASSWORD", "PASSWD", "SECRET", "TOKEN", "API_KEY", "APIKEY", "PRIVATE_KEY",
                "ACCESS_KEY", "CREDENTIAL")  # fmt: skip

# Fargate task sizes: cpu units -> allowed memory (MiB). Enforced locally too, so a
# dashboard that validates on a laptop also runs in AWS.
FARGATE_SIZES: dict[int, range] = {
    256: range(512, 2049, 512),
    512: range(1024, 4097, 1024),
    1024: range(2048, 8193, 1024),
    2048: range(4096, 16385, 1024),
    4096: range(8192, 30721, 1024),
}


class ContractError(ValueError):
    """A dashboard.yaml broke the contract. ``errors`` is a list of plain messages."""

    def __init__(self, errors: list[str]):
        self.errors = errors
        super().__init__("; ".join(errors))


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Access(_Strict):
    # Who may view the dashboard: anyone whose sign-in token lists one of these groups.
    groups: list[str] = Field(min_length=1)

    @field_validator("groups")
    @classmethod
    def _groups(cls, v: list[str]) -> list[str]:
        for group in v:
            if not group or group != group.strip() or len(group) > 256:
                raise ValueError(f"{group!r} is not a usable group name")
        return v


DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]  # as datetime.weekday() counts them
Day = Literal["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
CLOCK = r"^([01][0-9]|2[0-3]):[0-5][0-9]$"


class WarmWindow(_Strict):
    """A stretch of the week during which a dashboard is kept running, so that nobody
    waits for it to start: between ``from`` and ``to`` on ``days``, in ``timezone``."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    days: list[Day] = Field(default_factory=lambda: list(DAYS), min_length=1)
    start: str = Field(alias="from", pattern=CLOCK)
    end: str = Field(alias="to", pattern=CLOCK)
    timezone: str = "UTC"

    @field_validator("start", "end", mode="before")
    @classmethod
    def _clock(cls, v):
        # YAML reads an unquoted 08:30 as the number 510 (sexagesimal). Say what to do.
        if isinstance(v, int):
            raise ValueError('write times in quotes, like "08:30"')
        return v

    @field_validator("timezone")
    @classmethod
    def _timezone(cls, v: str) -> str:
        try:
            ZoneInfo(v)
        except (ZoneInfoNotFoundError, ValueError) as e:
            raise ValueError(f"'{v}' is not a time zone name like Europe/London or UTC") from e
        return v

    @model_validator(mode="after")
    def _order(self) -> "WarmWindow":
        if self.start >= self.end:
            raise ValueError(
                "'from' must be earlier than 'to' on the same day; for a window that runs "
                "past midnight, write two"
            )
        return self

    def covers(self, moment: datetime) -> bool:
        local = moment.astimezone(ZoneInfo(self.timezone))
        return DAYS[local.weekday()] in self.days and self.start <= f"{local:%H:%M}" < self.end


def split_secret(ref: str) -> tuple[str, str | None]:
    """``dashyard/sales/db:password`` -> ``("dashyard/sales/db", "password")``."""
    name, _, key = ref.partition(":")
    return name, key or None


def split_s3_uri(uri: str) -> tuple[str, str]:
    """``s3://bucket/some/prefix/`` -> ``("bucket", "some/prefix/")``."""
    bucket, _, prefix = uri.removeprefix("s3://").partition("/")
    return bucket, prefix


class DashboardSpec(_Strict):
    name: str
    image: str = Field(pattern=r"^\S+$", max_length=255)
    port: int = Field(ge=1, le=65535)
    data: list[str] = Field(default_factory=list, max_length=20)
    access: Access
    cpu: int = 256
    memory: int = 512
    # Stopped after this long with no requests and no open WebSocket.
    idle_timeout_seconds: int = Field(default=300, ge=60, le=86400)
    always_on: bool = False
    # Times of the week to keep it running whether or not anyone is looking. Outside them
    # it scales to zero as usual.
    keep_warm: list[WarmWindow] = Field(default_factory=list, max_length=20)
    # How dashyard decides the container is ready. Left out: any answer to a request for
    # "/" counts, even a slow one. Given: only a 2xx or 3xx answer from this path does.
    health_path: str | None = Field(
        default=None, pattern=r"^/[A-Za-z0-9._~!$&'()*+,;=:@/%?-]*$", max_length=200
    )
    # How long the container may take to become ready. Left out: the deployment's default.
    start_timeout_seconds: int | None = Field(default=None, ge=10, le=3600)
    env: dict[str, str] = Field(default_factory=dict)
    # Environment variable -> the name of a secret in AWS Secrets Manager (optionally
    # ":key" for one field of a JSON secret). Never a value: dashyard stores only the name.
    secrets: dict[str, str] = Field(default_factory=dict, max_length=20)

    @field_validator("secrets")
    @classmethod
    def _secrets(cls, v: dict[str, str]) -> dict[str, str]:
        for name, ref in v.items():
            if not ENV_NAME_RE.fullmatch(name):
                raise ValueError(f"{name!r} is not a valid environment variable name")
            if name.upper().startswith(RESERVED_ENV):
                raise ValueError(f"{name} is set by dashyard and cannot be overridden")
            if not SECRET_REF_RE.fullmatch(ref):
                raise ValueError(
                    f"{name}: {ref!r} is not the name of a secret, like dashyard/sales/db "
                    "or dashyard/sales/db:password for one field of a JSON secret. It is "
                    "a name to look up, never the secret itself"
                )
        return v

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        if not NAME_RE.fullmatch(v):
            raise ValueError(
                "must be 1-40 characters: lowercase letters, digits and hyphens, starting "
                "with a letter and not ending with a hyphen (it becomes a subdomain)"
            )
        if v in RESERVED_NAMES:
            raise ValueError(f"'{v}' is reserved by dashyard; choose another name")
        return v

    @field_validator("data")
    @classmethod
    def _data(cls, v: list[str]) -> list[str]:
        for uri in v:
            bucket, prefix = split_s3_uri(uri)
            if not uri.startswith("s3://") or not BUCKET_RE.fullmatch(bucket):
                raise ValueError(f"{uri!r} is not an S3 location like s3://my-bucket/sales/")
            if prefix and not prefix.endswith("/"):
                raise ValueError(
                    f"{uri!r} must end with '/': a location is a folder, so that "
                    "'sales/' does not also cover 'sales-private/'"
                )
            if not PREFIX_RE.fullmatch(prefix):
                raise ValueError(
                    f"{uri!r} has characters that are not allowed in a data location "
                    "(wildcards such as * and ? are not supported)"
                )
        return v

    @field_validator("env", mode="before")
    @classmethod
    def _env_values(cls, v):
        # YAML reads `LIMIT: 5` as a number; a container only ever sees text.
        if isinstance(v, dict):
            return {k: str(x) if type(x) in (int, float) else x for k, x in v.items()}
        return v

    @field_validator("env")
    @classmethod
    def _env(cls, v: dict[str, str]) -> dict[str, str]:
        for name in v:
            upper = name.upper()
            if not ENV_NAME_RE.fullmatch(name):
                raise ValueError(f"{name!r} is not a valid environment variable name")
            if upper.startswith(RESERVED_ENV):
                raise ValueError(f"{name} is set by dashyard and cannot be overridden")
            if any(word in upper for word in SECRET_WORDS):
                raise ValueError(
                    f"{name} looks like a secret, and env values are stored and shown as "
                    "plain text. Put it in Secrets Manager and name it under 'secrets' instead"
                )
        return v

    def kept_up(self, moment: datetime) -> bool:
        """True if dashyard should have this running at ``moment`` without any visitor."""
        return self.always_on or any(window.covers(moment) for window in self.keep_warm)

    @model_validator(mode="after")
    def _one_source_each(self) -> "DashboardSpec":
        both = sorted(set(self.env) & set(self.secrets))
        if both:
            raise ValueError(f"{', '.join(both)}: set in both 'env' and 'secrets'; choose one")
        return self

    @model_validator(mode="after")
    def _size(self) -> "DashboardSpec":
        if self.cpu not in FARGATE_SIZES:
            raise ValueError(f"cpu must be one of {sorted(FARGATE_SIZES)} (Fargate CPU units)")
        allowed = FARGATE_SIZES[self.cpu]
        if self.memory not in allowed:
            raise ValueError(
                f"memory {self.memory} is not valid for cpu {self.cpu}: use "
                f"{allowed.start}-{allowed.stop - 1} MiB in steps of {allowed.step}"
            )
        return self


class Instance(BaseModel):
    """A dashboard's running (or last) container. Stored at dashboards/{name}/instance.json."""

    name: str
    status: Literal["starting", "running", "stopped"]
    instance_id: str
    port: int  # the port the container listens on, from dashboard.yaml when it started
    health_path: str | None = None  # as in dashboard.yaml when it started
    start_timeout_seconds: int | None = None
    started_at: datetime
    stopped_at: datetime | None = None
    handle: str | None = None  # runner's reference: container name or task ARN
    address: str | None = None  # host:port dashyard proxies to, once known
    error: str | None = None  # why it stopped, if it did not stop on purpose
    # When a dashyard process last saw it in use (seconds since the epoch). Shared here so
    # that a second process, which sees none of the traffic, does not take it for idle.
    last_used: float | None = None
    held: bool = False  # stopped by an admin: an always_on dashboard is not restarted


def _messages(e: ValidationError) -> list[str]:
    out = []
    for err in e.errors():
        loc = ".".join(str(p) for p in err["loc"])
        msg = err["msg"].removeprefix("Value error, ")
        out.append(f"{loc}: {msg}" if loc else msg)
    return out


@dataclass(frozen=True)
class Policy:
    """What this deployment allows any dashboard, whoever registers it.

    ``data_buckets`` and ``image_registries`` are allowlists; None means no restriction.
    """

    state_bucket: str | None = None  # dashyard's own bucket: never a dashboard's data
    data_buckets: tuple[str, ...] | None = None
    image_registries: tuple[str, ...] | None = None
    # Every image must be named by digest (...@sha256:<64 hex>), so what runs cannot change
    # without the definition changing.
    require_digest: bool = False
    # Secrets a dashboard names must be its own: under "<prefix><dashboard name>/". None:
    # this deployment gives dashboards no secrets at all.
    secrets_prefix: str | None = None

    @staticmethod
    def allowlist(setting: str) -> tuple[str, ...] | None:
        """A comma-separated setting as an allowlist. Empty or ``*`` means anything."""
        items = tuple(item.strip() for item in setting.split(",") if item.strip())
        return None if not items or "*" in items else items


def image_allowed(image: str, registries: tuple[str, ...]) -> bool:
    """True if the image reference is one of ``registries`` or lies under one.

    Entries are compared as written, up to a boundary: ``example.com/team`` covers
    ``example.com/team:v1`` and ``example.com/team/app@sha256:...`` but not
    ``example.com/team-evil``.
    """
    for registry in registries:
        if image == registry or (
            image.startswith(registry) and (registry.endswith("/") or image[len(registry)] in ":@/")
        ):
            return True
    return False


def policy_problems(spec: "DashboardSpec", policy: Policy) -> list[str]:
    """Everything about a valid dashboard.yaml that this deployment does not allow."""
    problems = []
    for uri in spec.data:
        bucket = split_s3_uri(uri)[0]
        if bucket == policy.state_bucket:
            problems.append(
                f"data: s3://{bucket}/ is dashyard's own bucket; a dashboard may not read it"
            )
        elif policy.data_buckets is not None and bucket not in policy.data_buckets:
            problems.append(
                f"data: the bucket '{bucket}' is not one this dashyard lets dashboards read. "
                f"Allowed: {', '.join(policy.data_buckets)}"
            )
    if policy.image_registries is not None and not image_allowed(
        spec.image, policy.image_registries
    ):
        problems.append(
            f"image: '{spec.image}' is not from a registry this dashyard runs images from. "
            f"Allowed: {', '.join(policy.image_registries)}"
        )
    if spec.secrets and not policy.secrets_prefix:
        problems.append(
            "secrets: this dashyard is not set up to give dashboards secrets "
            "(it is deployed without a secrets prefix)"
        )
    elif spec.secrets:
        own = f"{policy.secrets_prefix}{spec.name}/"
        for name, ref in spec.secrets.items():
            if not ref.startswith(own):
                problems.append(
                    f"secrets.{name}: '{split_secret(ref)[0]}' is not one of this dashboard's "
                    f"own secrets. They are the ones whose names start with '{own}'"
                )
    if policy.require_digest and not DIGEST_RE.search(spec.image):
        problems.append(
            f"image: '{spec.image}' is named by tag, and a tag can be moved to different code "
            "later. This dashyard only runs images named by digest: "
            "<repository>@sha256:<64 hex digits> (docker push prints it)"
        )
    return problems


def parse_dashboard(text: str, policy: Policy | None = None) -> DashboardSpec:
    """Validate a dashboard.yaml. Raises ContractError listing everything wrong with it.

    With a ``policy`` it must also be something this deployment allows; without one (a
    definition read back from storage) only the format is checked."""
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as e:
        raise ContractError([f"not valid YAML: {e}"]) from e
    if not isinstance(data, dict):
        raise ContractError(["dashboard.yaml must be a mapping with name, image, port and access"])
    try:
        spec = DashboardSpec.model_validate(data)
    except ValidationError as e:
        raise ContractError(_messages(e)) from e
    problems = policy_problems(spec, policy) if policy else []
    if problems:
        raise ContractError(problems)
    return spec


class Deployer(_Strict):
    """A GitHub repository that may deploy a dashboard, optionally from one ref only."""

    repository: str = Field(pattern=r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
    ref: str | None = Field(default=None, pattern=r"^refs/\S+$")
    # The repository's permanent GitHub id. A name can be taken over by someone else; this
    # cannot. Left out, dashyard pins the id of the first repository to deploy by this name.
    repository_id: str | None = Field(default=None, pattern=r"^[0-9]+$")

    @field_validator("repository_id", mode="before")
    @classmethod
    def _id_as_text(cls, v):
        return str(v) if type(v) is int else v

    def matches(self, claims: dict) -> bool:
        same_repo = self.repository.lower() == str(claims.get("repository", "")).lower()
        same_id = self.repository_id is None or self.repository_id == str(
            claims.get("repository_id", "")
        )
        return same_repo and same_id and (self.ref is None or self.ref == claims.get("ref"))


def parse_deployers(text: str) -> dict[str, list[Deployer]]:
    """Validate the allowlist: dashboard name -> the repositories that may deploy it."""
    try:
        data = yaml.safe_load(text) or {}
    except yaml.YAMLError as e:
        raise ContractError([f"not valid YAML: {e}"]) from e
    if not isinstance(data, dict):
        raise ContractError(["must be a mapping of dashboard name to a list of repositories"])
    errors, out = [], {}
    for name, entries in data.items():
        if not isinstance(name, str) or not NAME_RE.fullmatch(name) or name in RESERVED_NAMES:
            errors.append(f"{name}: not a valid dashboard name")
            continue
        try:
            out[name] = [Deployer.model_validate(e) for e in entries or []]
        except (ValidationError, TypeError) as e:
            found = _messages(e) if isinstance(e, ValidationError) else ["must be a list"]
            errors += [f"{name}: {m}" for m in found]
    if errors:
        raise ContractError(errors)
    return out


def new_instance_id() -> str:
    """Sortable by start time; lowercase so it is safe in container names and tags."""
    return f"{datetime.now(UTC):%Y%m%dt%H%M%Sz}-{secrets.token_hex(4)}"


DASHBOARDS_PREFIX = "dashboards/"


def dashboard_key(name: str) -> str:
    return f"{DASHBOARDS_PREFIX}{name}/dashboard.yaml"


# --- usage: a small running summary per dashboard, updated only when something happens ---

USAGE_DAYS = 90  # how much history a dashboard's summary keeps


def usage_key(name: str) -> str:
    return f"{DASHBOARDS_PREFIX}{name}/usage.json"


def _day(moment: float) -> str:
    return datetime.fromtimestamp(moment, UTC).strftime("%Y-%m-%d")


def _add_running(usage: dict, start: float, end: float) -> None:
    """Count the seconds from ``start`` to ``end`` against the (UTC) days they fell on."""
    while start < end:
        midnight = (
            datetime.fromtimestamp(start, UTC)
            .replace(hour=0, minute=0, second=0, microsecond=0)
            .timestamp()
            + 86400
        )
        upto = min(end, midnight)
        day = usage["days"].setdefault(_day(start), {})
        day["seconds"] = day.get("seconds", 0) + (upto - start)
        start = upto


def apply_usage(usage: dict, event: str, who: str, at: float) -> dict:
    """Bring a dashboard's usage summary up to date with one event. Returns it.

    ``{"days": {"2026-12-24": {"sessions": 3, "viewers": [...], "seconds": 5400.0}},
    "last_opened": <time>, "running_since": <time or None>}``. Viewers are kept as short
    digests: enough to count distinct people, not a list of who looked."""
    usage.setdefault("days", {})
    if event == "session.opened":
        day = usage["days"].setdefault(_day(at), {})
        day["sessions"] = day.get("sessions", 0) + 1
        digest = hashlib.sha256(who.strip().lower().encode()).hexdigest()[:16]
        day["viewers"] = sorted({*day.get("viewers", []), digest})
        usage["last_opened"] = at
    elif event == "container.started":
        if usage.get("running_since"):  # a stop was missed: count up to this start
            _add_running(usage, usage["running_since"], at)
        usage["running_since"] = at
    elif event == "container.stopped" and usage.get("running_since"):
        _add_running(usage, usage["running_since"], at)
        usage["running_since"] = None
    oldest = _day(at - USAGE_DAYS * 86400)
    usage["days"] = {d: v for d, v in usage["days"].items() if d >= oldest}
    return usage


def summarize_usage(usage: dict, now: float, cpu: int, memory: int, days: int = 30) -> dict:
    """The last ``days`` days of a usage summary, as the admin UI and API show it.

    Running time includes a container that is running now. ``vcpu_hours`` and ``gb_hours``
    are what Fargate bills by, for the dashboard's current size."""
    counted = {d: dict(v) for d, v in usage.get("days", {}).items()}
    if usage.get("running_since"):
        scratch = {"days": counted}
        _add_running(scratch, usage["running_since"], now)
    since = _day(now - (days - 1) * 86400)
    recent = {d: v for d, v in counted.items() if d >= since}
    hours = sum(v.get("seconds", 0) for v in recent.values()) / 3600
    return {
        "days": days,
        "last_opened": (
            datetime.fromtimestamp(usage["last_opened"], UTC) if usage.get("last_opened") else None
        ),
        "viewers": len({p for v in recent.values() for p in v.get("viewers", [])}),
        "sessions": sum(v.get("sessions", 0) for v in recent.values()),
        "running_hours": round(hours, 2),
        "vcpu_hours": round(hours * cpu / 1024, 2),
        "gb_hours": round(hours * memory / 1024, 2),
        "by_day": [
            {
                "day": d,
                "sessions": v.get("sessions", 0),
                "viewers": len(v.get("viewers", [])),
                "running_hours": round(v.get("seconds", 0) / 3600, 2),
            }
            for d, v in sorted(recent.items(), reverse=True)
        ],
    }


def log_key(name: str) -> str:
    return f"{DASHBOARDS_PREFIX}{name}/last.log"


def instance_key(name: str) -> str:
    return f"{DASHBOARDS_PREFIX}{name}/instance.json"
