"""The CDK stack, deployed for real into the AWS Emulator's CloudFormation, and dashyard
run in AWS mode against what that created.

This is the nearest thing to a real deployment that can run in CI. The emulator checks the
template the way AWS does (it is how an invalid security-group description and a
certificate that was not issued were caught), resolves every reference, issues real
Cognito tokens, and answers IAM policy questions. What it cannot do is run a dashboard's
container: its registry takes no image pushes. So this proves everything up to the image
pull, and nothing after it.
"""

import dataclasses
import datetime
import json
import os
import sys
import time
import uuid
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import boto3
import jwt
import pytest
from botocore.exceptions import ClientError
from conftest import HTML, dashboard_yaml, register
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from fastapi.testclient import TestClient

from dashyard.app import create_app
from dashyard.config import Settings

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT / "infra"))
sys.path.insert(0, str(ROOT / "scripts"))
import cognito as cognito_script  # noqa: E402
import template as generator  # noqa: E402

DOMAIN = "dash.example.com"
PASSWORD = "Correct-Horse-9-Battery"
DIGEST = "sha256:" + "ab" * 32


@pytest.fixture(scope="module")
def emulator(settings_for_emulator):
    """Point every default AWS client in this process at the emulator, for this module."""
    wanted = {
        "AWS_ENDPOINT_URL": settings_for_emulator.s3_endpoint_url,
        "AWS_CA_BUNDLE": str(Path(settings_for_emulator.s3_ca_bundle).resolve()),
        "AWS_ACCESS_KEY_ID": "emulator",
        "AWS_SECRET_ACCESS_KEY": "emulator",
        "AWS_REGION": "us-east-1",
        "AWS_DEFAULT_REGION": "us-east-1",
    }
    before = {k: os.environ.get(k) for k in wanted}
    os.environ.update(wanted)
    yield
    for key, value in before.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value


@pytest.fixture(scope="module")
def settings_for_emulator() -> Settings:
    return Settings(mode="local")  # only for where the emulator is and which CA it uses


@pytest.fixture(scope="module")
def certificate(emulator) -> str:
    """A self-signed wildcard certificate, imported into the emulator's ACM. (One that is
    only requested is not issued, and a listener refuses it, as on AWS.)"""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, DOMAIN)])
    now = datetime.datetime.now(datetime.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=30))
        .add_extension(
            x509.SubjectAlternativeName([x509.DNSName(DOMAIN), x509.DNSName(f"*.{DOMAIN}")]),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )
    return boto3.client("acm").import_certificate(
        Certificate=cert.public_bytes(serialization.Encoding.PEM),
        PrivateKey=key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        ),
    )["CertificateArn"]


def remove(name: str) -> None:
    """Delete a stack and wait, so that the next run starts clean. (Some things can exist
    once per account, such as the GitHub sign-in provider.)"""
    cfn = boto3.client("cloudformation")
    cfn.delete_stack(StackName=name)
    for _ in range(120):
        found = [s for s in cfn.list_stacks()["StackSummaries"] if s["StackName"] == name]
        if not found or found[0]["StackStatus"] in ("DELETE_COMPLETE", "DELETE_FAILED"):
            return
        time.sleep(0.5)


RELEASED = {}


def deploy(name: str, **config) -> dict:
    """Create a stack in the emulator from the released template (the one template with
    every option a parameter), with these options as its parameters. Returns its outputs."""
    if not RELEASED:
        RELEASED.update(generator.build())
    body = json.dumps(RELEASED, separators=(",", ":"))
    assert len(body) < 51200, "too big to pass inline; CloudFormation would need it in S3"
    given = generator.parameters_for(
        domain=DOMAIN, image="public.ecr.aws/example/dashyard:0.0.0", **config
    )
    cfn = boto3.client("cloudformation")
    cfn.create_stack(
        StackName=name,
        TemplateBody=body,
        Capabilities=["CAPABILITY_NAMED_IAM"],
        Parameters=[{"ParameterKey": k, "ParameterValue": v} for k, v in given.items()],
    )
    for _ in range(180):
        found = cfn.describe_stacks(StackName=name)["Stacks"][0]
        if not found["StackStatus"].endswith("IN_PROGRESS"):
            break
        time.sleep(0.5)
    if found["StackStatus"] != "CREATE_COMPLETE":
        events = cfn.describe_stack_events(StackName=name)["StackEvents"]
        failed = [
            f"{e['LogicalResourceId']} ({e['ResourceType']}): {e.get('ResourceStatusReason')}"
            for e in events
            if "FAILED" in e["ResourceStatus"]
        ]
        remove(name)
        pytest.fail(f"{name}: {found['StackStatus']}\n" + "\n".join(failed))
    return {o["OutputKey"]: o["OutputValue"] for o in found["Outputs"]}


@pytest.fixture(scope="module")
def stack(emulator, certificate) -> dict:
    """The stack with a Cognito user pool of its own and a GitHub push role."""
    name = f"dashyard-{uuid.uuid4().hex[:8]}"
    outputs = deploy(
        name,
        certificate_arn=certificate,
        oidc_issuer=None,
        oidc_client_id=None,
        cognito="true",
        cognito_domain_prefix=name,
        data_buckets="sales-data,shared-data",
        github_repositories="my-org/sales-dashboard",
        secrets_prefix="dashyard/",
    )
    yield {"name": name, **outputs}
    remove(name)


@pytest.fixture(scope="module")
def environment(stack) -> dict:
    """What dashyard's own task is given: read back from the deployed task definition, with
    every reference resolved by CloudFormation."""
    ecs = boto3.client("ecs")
    service = ecs.list_services(cluster=stack["ClusterName"])["serviceArns"]
    described = ecs.describe_services(cluster=stack["ClusterName"], services=service)
    definition = ecs.describe_task_definition(
        taskDefinition=described["services"][0]["taskDefinition"]
    )["taskDefinition"]
    return {
        e["name"]: e["value"] for c in definition["containerDefinitions"] for e in c["environment"]
    }


@pytest.fixture(scope="module")
def people(stack) -> dict:
    """An administrator and an analyst in the stack's pool, made with the same script the
    docs tell people to use. Returns their ID tokens, and the admin's access token."""
    os.environ["COGNITO_PASSWORD"] = PASSWORD
    base = ["--stack", stack["name"]]
    cognito_script.main([*base, "user", "root@example.com", "--groups", "admins"])
    cognito_script.main([*base, "user", "ann@example.com", "--groups", "analysts"])
    idp = boto3.client("cognito-idp")

    def tokens(email: str) -> dict:
        return idp.admin_initiate_auth(
            UserPoolId=stack["UserPoolId"],
            ClientId=stack["UserPoolClientId"],
            AuthFlow="ADMIN_USER_PASSWORD_AUTH",
            AuthParameters={"USERNAME": email, "PASSWORD": PASSWORD},
        )["AuthenticationResult"]

    root, ann = tokens("root@example.com"), tokens("ann@example.com")
    return {"root": root["IdToken"], "ann": ann["IdToken"], "root_access": root["AccessToken"]}


@pytest.fixture(scope="module")
def dashyard(stack, environment, people, settings_for_emulator):
    """dashyard in AWS mode, configured exactly as its task would be, against the emulator:
    the real Fargate runner, real IAM calls, state in the stack's bucket."""
    before = {k: os.environ.get(k) for k in environment}
    os.environ.update(environment)
    try:
        settings = Settings()
    finally:
        for key, value in before.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
    # Everything is as its task would get it, the pool's issuer included. The one thing
    # that differs from AWS is where that issuer is reached (the emulator, which answers for
    # its host name) and the private certificate it is reached with.
    assert (
        settings.oidc_issuer
        == jwt.decode(people["root"], options={"verify_signature": False})["iss"]
    )
    settings = dataclasses.replace(
        settings,
        oidc_endpoint_url=settings_for_emulator.s3_endpoint_url,
        oidc_ca_bundle=str(Path(settings_for_emulator.s3_ca_bundle).resolve()),
    )
    app = create_app(settings)
    yield app, settings
    app.state.audit_flush()


def client(app, host: str, token: str | None = None) -> TestClient:
    found = TestClient(app, base_url=f"https://{host}.{DOMAIN}", follow_redirects=False)
    if token:
        found.headers["Authorization"] = f"Bearer {token}"
    return found


# --- the template deploys ------------------------------------------------------------


def test_the_stack_deploys_and_every_setting_dashyard_reads_is_resolved(stack, environment):
    assert stack["AdminUrl"] == f"https://admin.{DOMAIN}"
    assert stack["SignInRedirectUri"] == f"https://login.{DOMAIN}/auth/callback"
    assert environment["DASHYARD_MODE"] == "aws" and environment["DASHYARD_HTTPS"] == "true"
    assert environment["DASHYARD_DATA_BUCKETS"] == "sales-data,shared-data"
    assert environment["DASHYARD_REQUIRE_DIGESTS"] == "true"
    assert environment["DASHYARD_OIDC_CLIENT_ID"] == stack["UserPoolClientId"]
    assert environment["DASHYARD_OIDC_ISSUER"].endswith(stack["UserPoolId"])
    assert environment["DASHYARD_OIDC_GROUPS_CLAIM"] == "cognito:groups"
    for name, value in environment.items():
        assert value and "{" not in value and "Fn::" not in value, (name, value)  # no loose ends
    boto3.client("s3").head_bucket(Bucket=environment["DASHYARD_BUCKET"])
    boundary = boto3.client("iam").get_policy(
        PolicyArn=environment["DASHYARD_DASHBOARD_BOUNDARY_ARN"]
    )
    assert boundary["Policy"]["Arn"] == stack["DashboardBoundaryArn"]


def test_the_same_template_with_other_parameters_is_a_different_deployment(emulator, certificate):
    """Your own provider, any bucket, two dashyards, tags allowed: all by parameter."""
    name = f"dashyard-{uuid.uuid4().hex[:8]}"
    outputs = deploy(
        name,
        certificate_arn=certificate,
        oidc_issuer="https://id.example.com/realms/acme",
        oidc_client_id="dashyard-client",
        oidc_groups_claim="roles",
        admin_groups="platform-team,data-leads",
        data_buckets="*",
        image_registries="public.ecr.aws/my-org/,grafana/",
        require_digests="false",
        dashyard_instances="2",
    )
    try:
        assert "UserPoolId" not in outputs and "GitHubPushRoleArn" not in outputs
        ecs = boto3.client("ecs")
        services = ecs.list_services(cluster=outputs["ClusterName"])["serviceArns"]
        (service,) = ecs.describe_services(cluster=outputs["ClusterName"], services=services)[
            "services"
        ]
        assert service["desiredCount"] == 2
        definition = ecs.describe_task_definition(taskDefinition=service["taskDefinition"])
        (container,) = definition["taskDefinition"]["containerDefinitions"]
        assert container["image"] == "public.ecr.aws/example/dashyard:0.0.0"
        environment = {e["name"]: e["value"] for e in container["environment"]}
        assert environment["DASHYARD_OIDC_ISSUER"] == "https://id.example.com/realms/acme"
        assert environment["DASHYARD_OIDC_CLIENT_ID"] == "dashyard-client"
        assert environment["DASHYARD_OIDC_GROUPS_CLAIM"] == "roles"
        assert environment["DASHYARD_ADMIN_GROUPS"] == "platform-team,data-leads"
        assert environment["DASHYARD_DATA_BUCKETS"] == "*"
        assert environment["DASHYARD_REQUIRE_DIGESTS"] == "false"
        assert environment["DASHYARD_SECRETS_PREFIX"] == ""
        assert environment["DASHYARD_DOMAIN"] == DOMAIN
        registries = environment["DASHYARD_IMAGE_REGISTRIES"].split(",")
        assert (
            registries[1:] == ["public.ecr.aws/my-org/", "grafana/"] and "dkr.ecr" in registries[0]
        )
        iam = boto3.client("iam")
        boundary = iam.get_policy(PolicyArn=outputs["DashboardBoundaryArn"])["Policy"]
        document = iam.get_policy_version(
            PolicyArn=outputs["DashboardBoundaryArn"], VersionId=boundary["DefaultVersionId"]
        )["PolicyVersion"]["Document"]
        allow = next(s for s in document["Statement"] if s["Effect"] == "Allow")
        assert allow["Resource"] == "*"  # any bucket, as asked
    finally:
        remove(name)


def test_parameters_the_stack_would_refuse_do_not_deploy(emulator, certificate):
    cfn = boto3.client("cloudformation")
    name = f"dashyard-{uuid.uuid4().hex[:8]}"
    with pytest.raises(ClientError, match="DataBuckets"):  # refused before anything is made
        deploy(name, certificate_arn=certificate, cognito="true", data_buckets="s3://sales-data/")
    with pytest.raises(pytest.fail.Exception):  # a rule: Cognito and a provider of your own
        deploy(
            name,
            certificate_arn=certificate,
            cognito="true",
            oidc_issuer="https://id.example.com",
            data_buckets="sales-data",
        )
    assert name not in [
        s["StackName"] for s in cfn.describe_stacks()["Stacks"] if "COMPLETE" == s["StackStatus"]
    ]


def test_the_private_variant_deploys_with_no_route_out(emulator, certificate):
    name = f"dashyard-{uuid.uuid4().hex[:8]}"
    out = deploy(
        name,
        certificate_arn=certificate,
        oidc_issuer="https://id.example.com",
        oidc_client_id="dashyard",
        data_buckets="sales-data",
        private_dashboards="true",
    )
    assert out["DashboardsPrivate"] == "true"
    ec2, ecs = boto3.client("ec2"), boto3.client("ecs")
    service = ecs.list_services(cluster=out["ClusterName"])["serviceArns"]
    definition = ecs.describe_task_definition(
        taskDefinition=ecs.describe_services(cluster=out["ClusterName"], services=service)[
            "services"
        ][0]["taskDefinition"]
    )["taskDefinition"]
    env = {
        e["name"]: e["value"] for c in definition["containerDefinitions"] for e in c["environment"]
    }
    assert env["DASHYARD_ASSIGN_PUBLIC_IP"] == "false"
    subnets = env["DASHYARD_SUBNETS"].split(",")
    assert len(subnets) == 2
    tables = ec2.describe_route_tables(
        Filters=[{"Name": "association.subnet-id", "Values": subnets}]
    )["RouteTables"]
    assert tables
    for table in tables:
        for route in table["Routes"]:
            assert not route.get("GatewayId", "").startswith("igw-"), route
            assert not route.get("NatGatewayId"), route
    vpc = ec2.describe_subnets(SubnetIds=subnets)["Subnets"][0]["VpcId"]
    endpoints = ec2.describe_vpc_endpoints(Filters=[{"Name": "vpc-id", "Values": [vpc]}])
    services = sorted(e["ServiceName"].split(".")[-1] for e in endpoints["VpcEndpoints"])
    assert services == ["api", "dkr", "logs", "s3"]
    remove(name)


def test_the_github_push_role_exists_with_its_trust(stack):
    arn = stack["GitHubPushRoleArn"]
    role = boto3.client("iam").get_role(RoleName=arn.rsplit("/", 1)[1])["Role"]
    trust = role["AssumeRolePolicyDocument"]["Statement"][0]
    assert trust["Action"] == "sts:AssumeRoleWithWebIdentity"
    assert trust["Condition"]["StringLike"] == {
        "token.actions.githubusercontent.com:sub": ["repo:my-org/sales-dashboard:*"]
    }


# --- Cognito ----------------------------------------------------------------------------


def test_the_pool_is_set_up_as_the_stack_says(stack):
    idp = boto3.client("cognito-idp")
    pool = idp.describe_user_pool(UserPoolId=stack["UserPoolId"])["UserPool"]
    assert pool["AdminCreateUserConfig"]["AllowAdminCreateUserOnly"] is True  # no self sign-up
    assert pool["Policies"]["PasswordPolicy"]["MinimumLength"] == 12
    assert pool["Domain"] == stack["name"]
    app_client = idp.describe_user_pool_client(
        UserPoolId=stack["UserPoolId"], ClientId=stack["UserPoolClientId"]
    )["UserPoolClient"]
    assert "ClientSecret" not in app_client  # a public client
    assert app_client["AllowedOAuthFlows"] == ["code"]
    assert app_client["CallbackURLs"] == [f"https://login.{DOMAIN}/auth/callback"]
    assert app_client["LogoutURLs"] == [f"https://login.{DOMAIN}/signed-out"]
    assert "ALLOW_USER_PASSWORD_AUTH" not in app_client["ExplicitAuthFlows"]
    groups = [g["GroupName"] for g in idp.list_groups(UserPoolId=stack["UserPoolId"])["Groups"]]
    assert "admins" in groups  # made by the stack, for the first administrator


def test_the_helper_script_makes_people_and_refuses_weak_or_wrong_passwords(stack, people, capsys):
    claims = jwt.decode(people["ann"], options={"verify_signature": False})
    assert (claims["email"], claims["cognito:groups"], claims["token_use"]) == (
        "ann@example.com", ["analysts"], "id",
    )  # fmt: skip
    assert claims["aud"] == stack["UserPoolClientId"] and claims["exp"] - claims["iat"] == 3600
    base = ["--stack", stack["name"]]
    os.environ["COGNITO_PASSWORD"] = "short"
    with pytest.raises(SystemExit, match="password not accepted"):
        cognito_script.main([*base, "user", "weak@example.com"])
    os.environ["COGNITO_PASSWORD"] = "not-the-right-password-1"
    with pytest.raises(SystemExit, match="incorrect email or password"):
        cognito_script.main([*base, "token", "ann@example.com"])
    os.environ["COGNITO_PASSWORD"] = PASSWORD
    capsys.readouterr()
    cognito_script.main([*base, "token", "ann@example.com"])
    printed = capsys.readouterr().out.strip()
    assert jwt.decode(printed, options={"verify_signature": False})["email"] == "ann@example.com"


def test_dashyard_accepts_the_pools_tokens_and_reads_groups_from_them(dashyard, people):
    app, _ = dashyard
    assert client(app, "admin", people["root"]).get("/api/dashboards").status_code == 200
    assert client(app, "admin", people["ann"]).get("/api/dashboards").status_code == 403
    assert client(app, "admin", people["root_access"]).get("/api/dashboards").status_code == 401
    assert client(app, "admin", people["root"] + "x").get("/api/dashboards").status_code == 401
    assert client(app, "admin").get("/api/dashboards").status_code == 401
    assert client(app, "admin").post("/dev/token").status_code == 404  # no dev stub here


def test_a_browser_is_sent_to_the_pools_sign_in_page_and_sign_out_goes_there_too(dashyard, stack):
    app, settings = dashyard
    login = client(app, "login")
    to_pool = login.get("/login?app=admin&state=s1&next=/", headers=HTML)
    assert to_pool.status_code == 303
    location = urlsplit(to_pool.headers["location"])
    assert location.path.endswith("/oauth2/authorize")  # the pool's hosted sign-in
    assert {
        k: v[0]
        for k, v in parse_qs(location.query).items()
        if k not in ("state", "nonce", "code_challenge")
    } == {
        "response_type": "code",
        "client_id": stack["UserPoolClientId"],
        "redirect_uri": f"https://login.{DOMAIN}/auth/callback",
        "scope": "openid email profile",
        "code_challenge_method": "S256",
    }
    assert "__Host-dashyard-login-" in to_pool.headers["set-cookie"]
    out = login.get("/logout", headers=HTML)
    assert out.status_code == 303
    away = urlsplit(out.headers["location"])
    assert away.path.endswith("/logout")
    # Cognito's own name for where to come back to, not the standard one.
    assert parse_qs(away.query) == {
        "client_id": [stack["UserPoolClientId"]],
        "logout_uri": [f"https://login.{DOMAIN}/signed-out"],
    }


# --- dashyard in AWS mode -----------------------------------------------------------------


@pytest.fixture(scope="module")
def sales(dashyard, people, environment) -> dict:
    """A dashboard registered through the API with an administrator's Cognito token."""
    app, _ = dashyard
    name = f"sales-{uuid.uuid4().hex[:6]}"
    image = f"{environment['DASHYARD_IMAGE_REGISTRIES'].split(',')[0]}@{DIGEST}"
    api = client(app, "admin", people["root"])
    created = register(api, dashboard_yaml(name, image=image, data=["s3://sales-data/2026/"]))
    assert created.status_code == 201, created.text
    return {"name": name, "image": image, "api": api}


def test_the_deployments_allowlists_apply(dashyard, people, environment, sales):
    api = sales["api"]
    by_tag = register(
        api,
        dashboard_yaml(
            "x", image=f"{environment['DASHYARD_IMAGE_REGISTRIES'].split(',')[0]}:latest"
        ),
    )
    assert by_tag.status_code == 422 and "named by digest" in by_tag.text
    elsewhere = register(api, dashboard_yaml("x", image=f"docker.io/evil/miner@{DIGEST}"))
    assert elsewhere.status_code == 422 and "registry" in elsewhere.text
    other_bucket = register(api, dashboard_yaml("x", image=sales["image"], data=["s3://payroll/"]))
    assert other_bucket.status_code == 422 and "payroll" in other_bucket.text


def test_registering_creates_the_dashboards_role_as_iam_requires(sales, environment):
    iam = boto3.client("iam")
    role = iam.get_role(RoleName=f"dashyard-{sales['name']}")["Role"]
    assert role["Path"] == "/dashyard/"
    assert (
        role["PermissionsBoundary"]["PermissionsBoundaryArn"]
        == environment["DASHYARD_DASHBOARD_BOUNDARY_ARN"]
    )
    trust = role["AssumeRolePolicyDocument"]["Statement"][0]
    assert trust["Principal"] == {"Service": "ecs-tasks.amazonaws.com"}
    assert trust["Condition"] == {
        "StringEquals": {"aws:SourceAccount": environment["DASHYARD_ACCOUNT_ID"]}
    }
    policy = iam.get_role_policy(RoleName=role["RoleName"], PolicyName="data")["PolicyDocument"]
    assert policy["Statement"][0]["Resource"] == "arn:aws:s3:::sales-data/2026/*"


def test_iam_itself_says_the_role_reads_its_data_and_nothing_else(sales, environment):
    iam = boto3.client("iam")
    arn = iam.get_role(RoleName=f"dashyard-{sales['name']}")["Role"]["Arn"]

    def decision(action: str, resource: str, **context) -> str:
        entries = [
            {
                "ContextKeyName": k.replace("_", ":"),
                "ContextKeyValues": [v],
                "ContextKeyType": "string",
            }
            for k, v in context.items()
        ]
        found = iam.simulate_principal_policy(
            PolicySourceArn=arn,
            ActionNames=[action],
            ResourceArns=[resource],
            ContextEntries=entries,
        )
        return found["EvaluationResults"][0]["EvalDecision"]

    data, state = "arn:aws:s3:::sales-data", f"arn:aws:s3:::{environment['DASHYARD_BUCKET']}"
    assert decision("s3:GetObject", f"{data}/2026/orders.parquet") == "allowed"
    assert decision("s3:ListBucket", data, s3_prefix="2026/") == "allowed"
    for action, resource, context in [
        ("s3:GetObject", f"{data}/2025/orders.parquet", {}),  # elsewhere in its bucket
        ("s3:ListBucket", data, {"s3_prefix": "2025/"}),
        ("s3:PutObject", f"{data}/2026/x", {}),  # read only
        ("s3:DeleteObject", f"{data}/2026/x", {}),
        (
            "s3:GetObject",
            "arn:aws:s3:::shared-data/x",
            {},
        ),  # allowed to dashyard, not declared here
        ("s3:GetObject", f"{state}/system/secret", {}),  # never dashyard's own bucket
        ("s3:GetObject", "arn:aws:s3:::some-other-bucket/x", {}),
        ("iam:CreateRole", "*", {}),
        ("ecs:RunTask", "*", {}),
    ]:
        assert decision(action, resource, **context) != "allowed", (action, resource)


def test_starting_registers_a_task_definition_and_runs_a_task_as_ecs_requires(
    dashyard, sales, environment
):
    app, _ = dashyard
    api, name = sales["api"], sales["name"]
    assert api.post(f"/api/dashboards/{name}/start").json()["status"] == "starting"
    instance = app.state.storage.get_instance(name)
    assert instance.handle.startswith("arn:aws:ecs:")

    ecs = boto3.client("ecs")
    task = ecs.describe_tasks(cluster=environment["DASHYARD_ECS_CLUSTER"], tasks=[instance.handle])[
        "tasks"
    ][0]
    definition = ecs.describe_task_definition(taskDefinition=task["taskDefinitionArn"])[
        "taskDefinition"
    ]
    assert definition["family"] == f"dashyard-{name}"
    assert definition["taskRoleArn"].endswith(f":role/dashyard/dashyard-{name}")
    containers = {c["name"]: c for c in definition["containerDefinitions"]}
    assert containers["dashboard"]["image"] == sales["image"]
    assert containers["dashboard"]["portMappings"][0]["containerPort"] == 8501
    assert "timeout" in containers  # the backstop sidecar came across from the template
    passed = [
        e["name"] for o in task["overrides"]["containerOverrides"] for e in o.get("environment", [])
    ]
    assert "DASHYARD_NAME" in passed and "DASHYARD_VIEWER_PUBLIC_KEY" in passed
    assert not [n for n in passed if "ACCESS_KEY" in n or "SESSION_TOKEN" in n]  # no keys
    details = {d["name"]: d["value"] for a in task["attachments"] for d in a["details"]}
    assert details["subnetId"] in environment["DASHYARD_SUBNETS"].split(",")

    # The emulator has no image to run (its registry takes no pushes), so the task stops,
    # and dashyard reports why, once, in words an administrator can act on.
    for _ in range(60):
        state = api.get(f"/api/dashboards/{name}").json()
        if state["status"] == "stopped":
            break
        time.sleep(0.5)
    assert state["status"] == "stopped"
    assert state["error"].startswith("the container never ran\nCannotPullContainerError")
    assert state["error"].count("CannotPullContainerError") == 1
    assert api.get(f"/api/dashboards/{name}/logs").status_code == 200  # nothing written: no error
    kinds = [e["event"] for e in api.get(f"/api/dashboards/{name}/audit").json()]
    assert {"dashboard.registered", "container.started", "container.stopped"} <= set(kinds)


def test_a_dashboards_secrets_reach_ecs_by_name_and_only_ecs_may_read_them(
    dashyard, people, environment, stack
):
    app, _ = dashyard
    name = f"ops-{uuid.uuid4().hex[:6]}"
    image = f"{environment['DASHYARD_IMAGE_REGISTRIES'].split(',')[0]}@{DIGEST}"
    api = client(app, "admin", people["root"])
    vault = boto3.client("secretsmanager")
    wanted = {"DB_PASSWORD": f"dashyard/{name}/db:password", "API_TOKEN": f"dashyard/{name}/api"}
    text = dashboard_yaml(name, image=image, data=["s3://sales-data/2026/"], secrets=wanted)

    # Not there yet: said at registration, and nothing is made.
    refused = register(api, text)
    assert refused.status_code == 422 and "does not exist in Secrets Manager" in refused.text
    with pytest.raises(ClientError):
        boto3.client("iam").get_role(RoleName=f"dashyard-{name}")

    db = vault.create_secret(Name=f"dashyard/{name}/db", SecretString='{"password": "hunter2"}')
    token = vault.create_secret(Name=f"dashyard/{name}/api", SecretString="tok-123")
    assert register(api, text).status_code == 201
    someone_elses = dashboard_yaml(name, image=image, secrets={"X": "dashyard/other/db"})
    assert "not one of this dashboard's own secrets" in register(api, someone_elses).text

    # Started: the task definition names each secret by its full ARN, for ECS to fetch.
    assert api.post(f"/api/dashboards/{name}/start").json()["status"] == "starting"
    ecs = boto3.client("ecs")
    handle = app.state.storage.get_instance(name).handle
    task = ecs.describe_tasks(cluster=environment["DASHYARD_ECS_CLUSTER"], tasks=[handle])
    definition = ecs.describe_task_definition(taskDefinition=task["tasks"][0]["taskDefinitionArn"])[
        "taskDefinition"
    ]
    main = next(c for c in definition["containerDefinitions"] if c["name"] == "dashboard")
    assert {s["name"]: s["valueFrom"] for s in main["secrets"]} == {
        "DB_PASSWORD": f"{db['ARN']}:password::",
        "API_TOKEN": token["ARN"],
    }
    everything = json.dumps([definition, task["tasks"][0]["overrides"]], default=str)
    assert "hunter2" not in everything and "tok-123" not in everything  # names, never values
    stored = app.state.storage
    for key in (f"dashboards/{name}/dashboard.yaml", f"dashboards/{name}/instance.json"):
        assert "hunter2" not in (stored._get(key) or "")

    # And IAM's own answer on who may read them.
    iam = boto3.client("iam")

    def may(role_arn: str, action: str, resource: str) -> bool:
        found = iam.simulate_principal_policy(
            PolicySourceArn=role_arn, ActionNames=[action], ResourceArns=[resource]
        )
        return found["EvaluationResults"][0]["EvalDecision"] == "allowed"

    elsewhere = db["ARN"].replace(f"secret:dashyard/{name}/db", "secret:prod/payroll")
    read, look = "secretsmanager:GetSecretValue", "secretsmanager:DescribeSecret"
    execution = definition["executionRoleArn"]
    assert may(execution, read, db["ARN"]) and not may(execution, read, elsewhere)
    dashyards_own = boto3.client("ecs").describe_task_definition(
        taskDefinition=_dashyard_task_definition(stack["name"])
    )["taskDefinition"]["taskRoleArn"]
    assert may(dashyards_own, look, db["ARN"]) and not may(dashyards_own, look, elsewhere)
    assert not may(dashyards_own, read, db["ARN"])  # dashyard itself never reads one
    the_dashboards = iam.get_role(RoleName=f"dashyard-{name}")["Role"]["Arn"]
    assert not may(the_dashboards, read, db["ARN"])  # nor the container, by API: only its env

    api.post(f"/api/dashboards/{name}/stop")
    assert api.delete(f"/api/dashboards/{name}").status_code in (200, 204)
    for made in (db, token):
        vault.delete_secret(SecretId=made["ARN"], ForceDeleteWithoutRecovery=True)


def _dashyard_task_definition(stack_name: str) -> str:
    resources = boto3.client("cloudformation").describe_stack_resources(StackName=stack_name)
    return next(
        r["PhysicalResourceId"]
        for r in resources["StackResources"]
        if r["ResourceType"] == "AWS::ECS::TaskDefinition"
        and "Dashboard" not in r["LogicalResourceId"]
    )


def test_removing_the_dashboard_removes_its_role(sales):
    assert sales["api"].delete(f"/api/dashboards/{sales['name']}").status_code == 204
    iam = boto3.client("iam")
    with pytest.raises(iam.exceptions.NoSuchEntityException):
        iam.get_role(RoleName=f"dashyard-{sales['name']}")
