"""Settings, read once from environment variables."""

import os
from dataclasses import dataclass, field


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default)


@dataclass(frozen=True)
class Settings:
    # "local": Docker runner and the AWS Emulator. "aws": Fargate runner and S3.
    mode: str = field(default_factory=lambda: _env("DASHYARD_MODE", "local"))
    # dashyard's own bucket: dashboard definitions and state. Never a dashboard's data.
    bucket: str = field(default_factory=lambda: _env("DASHYARD_BUCKET", "dashyard-state"))
    region: str = field(default_factory=lambda: _env("AWS_REGION", "us-east-1"))
    # The apps domain, as browsers see it (with the port, if it is not the default one).
    # Dashboards are served at <name>.<domain>, the admin UI at admin.<domain> and sign-in
    # at login.<domain>.
    domain: str = field(default_factory=lambda: _env("DASHYARD_DOMAIN", "localhost:8000"))
    https: bool = field(default_factory=lambda: _env("DASHYARD_HTTPS") == "true")
    # What any dashboard may be given, whoever registers it. Comma-separated; empty or "*"
    # means no restriction (the default locally; the AWS stack always sets both).
    #   data buckets: the only S3 buckets a dashboard's `data` may name
    #   image registries: the only places a dashboard's `image` may come from, as written
    #     in dashboard.yaml, e.g. "123456789012.dkr.ecr.eu-west-1.amazonaws.com/dashboards"
    data_buckets: str = field(default_factory=lambda: _env("DASHYARD_DATA_BUCKETS"))
    image_registries: str = field(default_factory=lambda: _env("DASHYARD_IMAGE_REGISTRIES"))
    # "true": a dashboard's image must be named by digest (repo@sha256:...), not by a tag
    # that can later point at different code. Off locally, where images are built in place
    # and have no digest; the AWS stack turns it on.
    require_digests: bool = field(
        default_factory=lambda: _env("DASHYARD_REQUIRE_DIGESTS") == "true"
    )
    # What Fargate charges where this runs, to turn a dashboard's running time into an
    # estimated cost in the admin UI. Unset (prices differ by region and change): running
    # time is shown in vCPU-hours and GB-hours instead.
    vcpu_hour_price: float = field(
        default_factory=lambda: float(_env("DASHYARD_VCPU_HOUR_PRICE") or 0)
    )
    gb_hour_price: float = field(default_factory=lambda: float(_env("DASHYARD_GB_HOUR_PRICE") or 0))
    # Dashboards may be given secrets from AWS Secrets Manager whose names start with this
    # followed by the dashboard's own name ("dashyard/" -> "dashyard/sales/..."). Empty:
    # no secrets at all. Locally the AWS Emulator's Secrets Manager stands in.
    secrets_prefix: str = field(
        default_factory=lambda: _env("DASHYARD_SECRETS_PREFIX", "dashyard/")
    )
    # A container that has not answered an HTTP request this long after starting is stopped.
    start_timeout_seconds: int = field(
        default_factory=lambda: int(_env("DASHYARD_START_TIMEOUT_SECONDS", "300"))
    )
    # Backstop for a dashboard that is not always_on: one start never runs longer than this,
    # even if dashyard itself is gone and nothing is left to notice that it is idle.
    max_run_seconds: int = field(
        default_factory=lambda: int(_env("DASHYARD_MAX_RUN_SECONDS", "43200"))
    )

    # local mode
    s3_endpoint_url: str = field(
        default_factory=lambda: _env("DASHYARD_S3_ENDPOINT_URL", "https://127.0.0.1:9297")
    )
    s3_access_key: str = field(default_factory=lambda: _env("DASHYARD_S3_ACCESS_KEY", "dashyard"))
    s3_secret_key: str = field(
        default_factory=lambda: _env("DASHYARD_S3_SECRET_KEY", "dashyard-secret")
    )
    # The emulator's certificate, rewritten each time it starts.
    s3_ca_bundle: str = field(
        default_factory=lambda: _env("DASHYARD_S3_CA_BUNDLE", ".emulator/9297/ca.pem")
    )
    # The Docker network the emulator is on, its name there, and its image (which also
    # holds the forwarder each dashboard container gets; see DockerRunner).
    docker_network: str = field(
        default_factory=lambda: _env("DASHYARD_DOCKER_NETWORK", "dashyard_default")
    )
    emulator_host: str = field(default_factory=lambda: _env("DASHYARD_EMULATOR_HOST", "aws"))
    emulator_image: str = field(
        default_factory=lambda: _env("DASHYARD_EMULATOR_IMAGE", "dashyard-aws-emulator")
    )

    # aws mode (all set by the CDK stack)
    account_id: str = field(default_factory=lambda: _env("DASHYARD_ACCOUNT_ID"))
    ecs_cluster: str = field(default_factory=lambda: _env("DASHYARD_ECS_CLUSTER"))
    task_template: str = field(default_factory=lambda: _env("DASHYARD_TASK_TEMPLATE"))
    subnets: str = field(default_factory=lambda: _env("DASHYARD_SUBNETS"))
    # "false" where dashboard tasks run in private subnets (the stack's private_dashboards).
    assign_public_ip: bool = field(
        default_factory=lambda: _env("DASHYARD_ASSIGN_PUBLIC_IP", "true") != "false"
    )
    dashboard_security_group: str = field(
        default_factory=lambda: _env("DASHYARD_DASHBOARD_SECURITY_GROUP")
    )
    # Where dashboard containers' output goes (CloudWatch Logs), for the admin UI to read.
    dashboard_log_group: str = field(default_factory=lambda: _env("DASHYARD_DASHBOARD_LOG_GROUP"))
    # Every dashboard's role is created with this permissions boundary.
    dashboard_boundary_arn: str = field(
        default_factory=lambda: _env("DASHYARD_DASHBOARD_BOUNDARY_ARN")
    )

    # Sign-in with any OpenID Connect provider. Setting the issuer switches it on and
    # switches the local dev stub off.
    oidc_issuer: str = field(default_factory=lambda: _env("DASHYARD_OIDC_ISSUER"))
    oidc_client_id: str = field(default_factory=lambda: _env("DASHYARD_OIDC_CLIENT_ID"))
    oidc_client_secret: str = field(default_factory=lambda: _env("DASHYARD_OIDC_CLIENT_SECRET"))
    # A CA certificate file to trust when talking to the provider, for one whose certificate
    # is not signed by a public authority (an in-house Keycloak, the AWS Emulator's Cognito).
    oidc_ca_bundle: str = field(default_factory=lambda: _env("DASHYARD_OIDC_CA_BUNDLE"))
    # Where to reach the provider, when that is not the issuer's own address: requests for
    # the issuer's host go here instead, still naming that host. Like AWS_ENDPOINT_URL, and
    # for the same case: the AWS Emulator standing in for Cognito.
    oidc_endpoint_url: str = field(default_factory=lambda: _env("DASHYARD_OIDC_ENDPOINT_URL"))
    # "true" if the provider is a Cognito user pool, which names one sign-out parameter
    # differently. Only needed where the issuer's address does not already say so.
    oidc_cognito: bool = field(default_factory=lambda: _env("DASHYARD_OIDC_COGNITO") == "true")
    oidc_scopes: str = field(
        default_factory=lambda: _env("DASHYARD_OIDC_SCOPES", "openid email profile")
    )
    # The ID token claim that lists the groups a person is in.
    oidc_groups_claim: str = field(
        default_factory=lambda: _env("DASHYARD_OIDC_GROUPS_CLAIM", "groups")
    )
    # Deploys from GitHub Actions: workflows prove which repository they are with GitHub's
    # own OpenID Connect token. Only the issuer is configurable (GitHub Enterprise Server).
    github_issuer: str = field(
        default_factory=lambda: _env(
            "DASHYARD_GITHUB_ISSUER", "https://token.actions.githubusercontent.com"
        )
    )
    # Who may use the admin UI and API: people in any of these groups (comma-separated).
    admin_groups: str = field(default_factory=lambda: _env("DASHYARD_ADMIN_GROUPS", "admins"))
    # Signs dashyard's cookies. Unset = one is generated and kept in dashyard's bucket.
    session_secret: str = field(default_factory=lambda: _env("DASHYARD_SESSION_SECRET"))
    # How long the provider's word about a person (who they are, which groups they are in)
    # is taken for. No session outlives it; past half of it, the next page a person opens
    # asks the provider again, which they do not notice while still signed in there.
    session_hours: float = field(default_factory=lambda: float(_env("DASHYARD_SESSION_HOURS", "1")))
    # The local dev stub: who everyone is signed in as when no provider is configured.
    dev_email: str = field(default_factory=lambda: _env("DASHYARD_DEV_EMAIL", "dev@localhost"))
    dev_groups: str = field(default_factory=lambda: _env("DASHYARD_DEV_GROUPS", "admins,analysts"))

    def __post_init__(self) -> None:
        if self.mode not in ("local", "aws"):
            raise ValueError(f"DASHYARD_MODE must be 'local' or 'aws', got {self.mode!r}")
        if self.oidc_issuer and not self.oidc_client_id:
            raise ValueError(
                "DASHYARD_OIDC_ISSUER is set, so DASHYARD_OIDC_CLIENT_ID is needed too"
            )
        if self.is_aws and not self.oidc_issuer:
            # Without this, a deployment would sign everyone in as the dev stub's admin.
            raise ValueError(
                "DASHYARD_MODE=aws needs a sign-in provider: set DASHYARD_OIDC_ISSUER and "
                "DASHYARD_OIDC_CLIENT_ID. The dev sign-in is for local use only."
            )

    @property
    def is_aws(self) -> bool:
        return self.mode == "aws"

    @property
    def scheme(self) -> str:
        return "https" if self.https else "http"

    def url(self, host: str, path: str = "/") -> str:
        """The address of a dashboard, or of ``admin`` / ``login``, as browsers see it."""
        return f"{self.scheme}://{host}.{self.domain}{path}"
