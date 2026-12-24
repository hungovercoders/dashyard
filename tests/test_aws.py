"""AWS mode, as far as it can be checked without an AWS account: the CloudFormation
template the stack produces, and the Fargate runner against stand-ins for ECS and IAM.

None of this proves a real deployment works. `task verify-aws` does that, against one.
"""

import dataclasses
import json
import sys
from pathlib import Path
from unittest.mock import ANY

import aws_cdk as cdk
import pytest
from aws_cdk.assertions import Match, Template
from botocore.exceptions import ClientError

from dashyard.config import Settings
from dashyard.contract import Policy
from dashyard.runner import NO_TIMEOUT, TIMEOUT_EXIT_CODE, FargateRunner, Job, data_policy

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT / "infra"))
from stack import DashyardStack, StackConfigError  # noqa: E402

CONFIG = {
    "domain": "dash.example.com",
    "certificate_arn": "arn:aws:acm:eu-west-1:111122223333:certificate/abc",
    "oidc_issuer": "https://id.example.com",
    "oidc_client_id": "dashyard",
    "data_buckets": "sales-data, shared-data",
}
BOUNDARY = "arn:aws:iam::111122223333:policy/boundary"


# --- the stack ------------------------------------------------------------------------


@pytest.fixture(scope="module")
def template() -> Template:
    return Template.from_stack(DashyardStack(cdk.App(), "dashyard", **CONFIG))


@pytest.mark.parametrize("missing", list(CONFIG))
def test_the_stack_fails_clearly_without_a_domain_certificate_or_provider(missing):
    with pytest.raises(StackConfigError) as e:
        DashyardStack(cdk.App(), "dashyard", **{**CONFIG, missing: None})
    assert f"-c {missing}=" in str(e.value)


def test_the_stack_has_what_dashyard_needs(template):
    template.resource_count_is("AWS::S3::Bucket", 1)
    template.resource_count_is("AWS::ECR::Repository", 1)
    template.resource_count_is("AWS::ECS::Cluster", 1)
    template.resource_count_is("AWS::ECS::Service", 1)  # dashyard; dashboards are plain tasks
    template.resource_count_is("AWS::ECS::TaskDefinition", 2)  # dashyard, and the template
    template.resource_count_is("AWS::EC2::NatGateway", 0)
    template.has_resource_properties(
        "AWS::ElasticLoadBalancingV2::Listener",
        {"Port": 443, "Certificates": [{"CertificateArn": CONFIG["certificate_arn"]}]},
    )
    template.has_resource_properties(
        "AWS::S3::Bucket",
        {
            "PublicAccessBlockConfiguration": {
                "BlockPublicAcls": True, "BlockPublicPolicy": True, "IgnorePublicAcls": True,
                "RestrictPublicBuckets": True,
            }
        },
    )  # fmt: skip
    environment = {
        e["Name"]: e["Value"]
        for d in template.find_resources("AWS::ECS::TaskDefinition").values()
        for c in d["Properties"]["ContainerDefinitions"]
        for e in c.get("Environment", [])
    }
    assert environment["DASHYARD_MODE"] == "aws" and environment["DASHYARD_HTTPS"] == "true"
    assert environment["DASHYARD_DOMAIN"] == "dash.example.com"
    assert environment["DASHYARD_OIDC_ISSUER"] == "https://id.example.com"
    for name in Settings.__dataclass_fields__:  # everything aws mode reads is provided
        if name in ("account_id", "ecs_cluster", "task_template", "subnets",
                    "dashboard_security_group", "dashboard_boundary_arn"):  # fmt: skip
            assert f"DASHYARD_{name.upper()}" in environment
    assert not any(
        "SECRET" in n for n in environment if n != "DASHYARD_SECRETS_PREFIX"
    )  # no secrets in the template


def test_the_state_bucket_keeps_earlier_versions_for_a_month(template):
    template.has_resource_properties(
        "AWS::S3::Bucket",
        {
            "VersioningConfiguration": {"Status": "Enabled"},
            "LifecycleConfiguration": {
                "Rules": Match.array_with(
                    [{"NoncurrentVersionExpiration": {"NoncurrentDays": 30}, "Status": "Enabled"}]
                )
            },
        },
    )


def test_the_audit_log_is_kept_a_year(template):
    template.has_resource_properties(
        "AWS::S3::Bucket",
        {
            "LifecycleConfiguration": {
                "Rules": Match.array_with(
                    [{"Prefix": "audit/", "ExpirationInDays": 365, "Status": "Enabled"}]
                )
            }
        },
    )


def test_dashboard_tasks_accept_connections_from_dashyard_only(template):
    groups = template.find_resources("AWS::EC2::SecurityGroup")
    dashboards = next(
        k for k, v in groups.items() if "dashboards" in v["Properties"]["GroupDescription"]
    )
    assert "SecurityGroupIngress" not in groups[dashboards]["Properties"]  # nothing inline
    rules = template.find_resources("AWS::EC2::SecurityGroupIngress")
    into_dashboards = [
        r["Properties"] for r in rules.values()
        if r["Properties"]["GroupId"]["Fn::GetAtt"][0] == dashboards
    ]  # fmt: skip
    assert len(into_dashboards) == 1
    rule = into_dashboards[0]
    assert "CidrIp" not in rule and "CidrIpv6" not in rule  # not from an address range
    source = rule["SourceSecurityGroupId"]["Fn::GetAtt"][0]
    assert "Dashyard" in source and source != dashboards  # dashyard's service group
    # And that group is not the load balancer's: only dashyard's own tasks are in it.
    service = next(iter(template.find_resources("AWS::ECS::Service").values()))
    network = service["Properties"]["NetworkConfiguration"]["AwsvpcConfiguration"]
    assert network["SecurityGroups"][0]["Fn::GetAtt"][0] == source


def _environment(template: Template) -> dict:
    return {
        e["Name"]: e["Value"]
        for d in template.find_resources("AWS::ECS::TaskDefinition").values()
        for c in d["Properties"]["ContainerDefinitions"]
        for e in c.get("Environment", [])
    }


def test_the_allowlists_reach_dashyard_and_default_to_the_stacks_own_registry(template):
    environment = _environment(template)
    assert environment["DASHYARD_DATA_BUCKETS"] == "sales-data,shared-data"
    registries = environment["DASHYARD_IMAGE_REGISTRIES"]
    # The stack's own ECR repository, and nothing after it.
    assert "Dashboards" in str(registries) and registries["Fn::Join"][1][-2:] == [{"Ref": ANY}, ","]

    more = {**CONFIG, "image_registries": "public.ecr.aws/my-org/, grafana/"}
    environment = _environment(Template.from_stack(DashyardStack(cdk.App(), "dashyard", **more)))
    joined = str(environment["DASHYARD_IMAGE_REGISTRIES"])
    assert "Dashboards" in joined and "public.ecr.aws/my-org/,grafana/" in joined


def test_digests_are_required_unless_switched_off_at_deploy_time(template):
    assert _environment(template)["DASHYARD_REQUIRE_DIGESTS"] == "true"
    off = Template.from_stack(
        DashyardStack(cdk.App(), "dashyard", **{**CONFIG, "require_digests": "false"})
    )
    assert _environment(off)["DASHYARD_REQUIRE_DIGESTS"] == "false"
    with pytest.raises(StackConfigError, match="true or false"):
        DashyardStack(cdk.App(), "dashyard", **{**CONFIG, "require_digests": "no"})


def test_any_bucket_or_registry_has_to_be_asked_for_by_name(template):
    wide = {**CONFIG, "data_buckets": "*", "image_registries": "*"}
    open_template = Template.from_stack(DashyardStack(cdk.App(), "dashyard", **wide))
    allow, deny = _statements(open_template, "DashboardBoundary")
    assert allow["Resource"] == "*" and deny["Effect"] == "Deny"  # still never its own bucket
    environment = _environment(open_template)
    assert environment["DASHYARD_DATA_BUCKETS"] == "*"
    # After the stack's own repository; dashyard reads a * among them as any registry.
    assert environment["DASHYARD_IMAGE_REGISTRIES"]["Fn::Join"][1][-1] == ",*"
    assert Policy.allowlist("123456789012.dkr.ecr.eu-west-2.amazonaws.com/dashboards,*") is None
    assert Policy.allowlist("123456789012.dkr.ecr.eu-west-2.amazonaws.com/dashboards,") == (
        "123456789012.dkr.ecr.eu-west-2.amazonaws.com/dashboards",
    )
    with pytest.raises(StackConfigError, match="not a bucket name"):
        DashyardStack(cdk.App(), "dashyard", **{**CONFIG, "data_buckets": "s3://sales-data/"})


def _statements(template: Template, logical_id_part: str) -> list[dict]:
    found = []
    for kind in ("AWS::IAM::Policy", "AWS::IAM::ManagedPolicy"):
        for key, resource in template.find_resources(kind).items():
            if logical_id_part in key:
                found += resource["Properties"]["PolicyDocument"]["Statement"]
    return found


def test_the_boundary_caps_dashboards_at_read_only_s3_in_the_allowed_buckets(template):
    allow, deny = _statements(template, "DashboardBoundary")
    assert allow["Effect"] == "Allow"
    assert allow["Resource"] == [
        "arn:aws:s3:::sales-data",
        "arn:aws:s3:::shared-data",
        "arn:aws:s3:::sales-data/*",
        "arn:aws:s3:::shared-data/*",
    ]
    assert sorted(allow["Action"]) == ["s3:GetBucketLocation", "s3:GetObject", "s3:ListBucket"]
    assert deny["Effect"] == "Deny" and deny["Action"] == "s3:*"  # never dashyard's own bucket
    assert "State" in json.dumps(deny["Resource"])


def test_dashyard_can_only_create_bounded_roles_and_reads_no_data(template):
    statements = _statements(template, "DashyardTaskDefTaskRole")
    by_action = {}
    for statement in statements:
        actions = (
            statement["Action"] if isinstance(statement["Action"], list) else [statement["Action"]]
        )
        for action in actions:
            by_action[action] = statement
    for action in ("iam:CreateRole", "iam:PutRolePolicy"):
        statement = by_action[action]
        assert ":role/dashyard/*" in json.dumps(statement["Resource"])
        assert "DashboardBoundary" in json.dumps(
            statement["Condition"]["StringEquals"]["iam:PermissionsBoundary"]
        )
    for action in by_action:
        if action.startswith("iam:") and action != "iam:PassRole":
            assert ":role/dashyard/*" in json.dumps(by_action[action]["Resource"]), action
    # Nothing that could lift the boundary, change who may assume a role, or attach a
    # managed policy; and no IAM wildcard.
    forbidden_actions = (
        "iam:DeleteRolePermissionsBoundary",
        "iam:PutRolePermissionsBoundary",
        "iam:UpdateAssumeRolePolicy",
        "iam:AttachRolePolicy",
        "iam:*",
        "*",
    )
    for forbidden in forbidden_actions:
        assert forbidden not in by_action
    assert by_action["iam:PassRole"]["Condition"] == {
        "StringEquals": {"iam:PassedToService": "ecs-tasks.amazonaws.com"}
    }
    # Its S3 access is its own state bucket and nothing else.
    for action, statement in by_action.items():
        if action.startswith("s3:"):
            resources = json.dumps(statement["Resource"])
            assert "State" in resources and '"*"' not in resources


def test_the_template_task_has_the_timeout_sidecar(template):
    template.has_resource_properties(
        "AWS::ECS::TaskDefinition",
        {
            "ContainerDefinitions": Match.array_with(
                [Match.object_like({"Name": "dashboard", "Essential": True}),
                 Match.object_like({"Name": "timeout", "Essential": True})]
            )
        },
    )  # fmt: skip


# --- the policy a dashboard's role gets -----------------------------------------------


def test_the_data_policy_covers_exactly_the_declared_locations():
    policy = data_policy(("s3://my-bucket/sales/", "s3://whole-bucket/"))
    assert policy["Statement"] == [
        {"Effect": "Allow", "Action": "s3:GetObject", "Resource": "arn:aws:s3:::my-bucket/sales/*"},
        {
            "Effect": "Allow",
            "Action": "s3:ListBucket",
            "Resource": "arn:aws:s3:::my-bucket",
            "Condition": {"StringLike": {"s3:prefix": ["sales/", "sales/*"]}},
        },
        {"Effect": "Allow", "Action": "s3:GetBucketLocation", "Resource": "arn:aws:s3:::my-bucket"},
        {"Effect": "Allow", "Action": "s3:GetObject", "Resource": "arn:aws:s3:::whole-bucket/*"},
        {"Effect": "Allow", "Action": "s3:ListBucket", "Resource": "arn:aws:s3:::whole-bucket"},
        {
            "Effect": "Allow",
            "Action": "s3:GetBucketLocation",
            "Resource": "arn:aws:s3:::whole-bucket",
        },
    ]
    actions = {s["Action"] for s in policy["Statement"]}
    assert not any("Put" in a or "Delete" in a or "*" in a for a in actions)  # read only
    assert data_policy(()) is None


# --- the Fargate runner, against stand-ins ---------------------------------------------


class _Exceptions:
    ClientError = ClientError

    class EntityAlreadyExistsException(Exception):
        pass

    class NoSuchEntityException(Exception):
        pass


class FakeIam:
    exceptions = _Exceptions

    def __init__(self):
        self.roles: dict[str, dict] = {}
        self.policies: dict[str, dict] = {}

    def create_role(self, **kwargs):
        if kwargs["RoleName"] in self.roles:
            raise self.exceptions.EntityAlreadyExistsException()
        arn = f"arn:aws:iam::111122223333:role{kwargs['Path']}{kwargs['RoleName']}"
        self.roles[kwargs["RoleName"]] = {**kwargs, "Arn": arn}
        return {"Role": {"Arn": arn}}

    def get_role(self, RoleName):  # noqa: N803
        return {"Role": self.roles[RoleName]}

    def put_role_policy(self, RoleName, PolicyName, PolicyDocument):  # noqa: N803
        self.policies[RoleName] = {PolicyName: json.loads(PolicyDocument)}

    def delete_role_policy(self, RoleName, PolicyName):  # noqa: N803
        if PolicyName not in self.policies.get(RoleName, {}):
            raise self.exceptions.NoSuchEntityException()
        del self.policies[RoleName]

    def delete_role(self, RoleName):  # noqa: N803
        if RoleName not in self.roles:
            raise self.exceptions.NoSuchEntityException()
        del self.roles[RoleName]


class FakeEcs:
    exceptions = _Exceptions

    def __init__(self):
        self.registered: list[dict] = []
        self.ran: list[dict] = []
        self.stopped: list[str] = []
        self.tasks: dict[str, dict] = {}
        self.not_assumable_yet = 0

    def describe_task_definition(self, taskDefinition):  # noqa: N803
        return {
            "taskDefinition": {
                "executionRoleArn": "arn:aws:iam::111122223333:role/execution",
                "taskRoleArn": "arn:aws:iam::111122223333:role/template-placeholder",
                "containerDefinitions": [
                    {"name": "dashboard", "image": "busybox", "essential": True},
                    {"name": "timeout", "image": "busybox", "essential": True},
                ],
            }
        }

    def register_task_definition(self, **kwargs):
        self.registered.append(kwargs)
        return {"taskDefinition": {"taskDefinitionArn": f"arn:taskdef/{kwargs['family']}:1"}}

    def run_task(self, **kwargs):
        if self.not_assumable_yet:
            self.not_assumable_yet -= 1
            error = {
                "Code": "InvalidParameterException",
                "Message": "ECS was unable to assume the role",
            }
            raise ClientError({"Error": error}, "RunTask")
        self.ran.append(kwargs)
        arn = f"arn:task/{len(self.ran)}"
        self.tasks[arn] = {"lastStatus": "PROVISIONING", "containers": [], "attachments": []}
        return {"tasks": [{"taskArn": arn}]}

    def describe_tasks(self, cluster, tasks):
        return {"tasks": [self.tasks[t] for t in tasks if t in self.tasks]}

    def stop_task(self, cluster, task, reason):
        self.stopped.append(task)


class FakeLogs:
    class exceptions:  # noqa: N801
        class ResourceNotFoundException(Exception):
            pass

    def __init__(self):
        self.streams: dict[tuple[str, str], list[str]] = {}
        self.asked: list[dict] = []

    def get_log_events(self, **kwargs):
        self.asked.append(kwargs)
        key = (kwargs["logGroupName"], kwargs["logStreamName"])
        if key not in self.streams:
            raise self.exceptions.ResourceNotFoundException()
        return {"events": [{"message": m} for m in self.streams[key][-kwargs["limit"] :]]}


@pytest.fixture
def fargate(monkeypatch):
    settings = Settings(
        mode="aws", oidc_issuer="https://id.example.com", oidc_client_id="dashyard",
        account_id="111122223333", ecs_cluster="cluster", task_template="template",
        subnets="subnet-a,subnet-b", dashboard_security_group="sg-dashboards",
        dashboard_boundary_arn=BOUNDARY, dashboard_log_group="/dashyard/dashboards",
    )  # fmt: skip
    monkeypatch.setattr("dashyard.runner.time.sleep", lambda _: None)
    return FargateRunner(settings, ecs=FakeEcs(), iam=FakeIam(), cloudwatch=FakeLogs())


JOB = Job(
    "sales", "repo:sales", 8501, 512, 1024, timeout_seconds=43200, data=("s3://my-bucket/sales/",)
)


def test_registering_creates_a_bounded_role_for_exactly_the_data(fargate):
    arn = fargate.prepare(JOB)
    assert arn == "arn:aws:iam::111122223333:role/dashyard/dashyard-sales"
    role = fargate.iam.roles["dashyard-sales"]
    assert role["Path"] == "/dashyard/" and role["PermissionsBoundary"] == BOUNDARY
    trust = json.loads(role["AssumeRolePolicyDocument"])["Statement"][0]
    assert trust["Principal"] == {"Service": "ecs-tasks.amazonaws.com"}
    assert trust["Condition"] == {"StringEquals": {"aws:SourceAccount": "111122223333"}}
    assert fargate.iam.policies["dashyard-sales"] == {"data": data_policy(JOB.data)}

    # Changing the data replaces the policy; having none removes it.
    moved = Job("sales", "repo:sales", 8501, 512, 1024, data=("s3://other/x/",))
    assert fargate.prepare(moved) == arn
    assert "other" in json.dumps(fargate.iam.policies["dashyard-sales"])
    assert "my-bucket" not in json.dumps(fargate.iam.policies["dashyard-sales"])
    fargate.prepare(Job("sales", "repo:sales", 8501, 512, 1024))
    assert "dashyard-sales" not in fargate.iam.policies

    fargate.forget("sales")
    assert fargate.iam.roles == {}
    fargate.forget("sales")  # harmless twice


def test_starting_runs_the_image_unmodified_with_its_own_role_and_no_keys(fargate):
    env = {"REGION_FILTER": "EMEA", "DASHYARD_NAME": "sales"}
    handle = fargate.start(JOB, "i-1", env)
    task_def = fargate.ecs.registered[0]
    assert task_def["family"] == "dashyard-sales"
    assert (task_def["cpu"], task_def["memory"]) == ("512", "1024")
    assert task_def["taskRoleArn"].endswith(":role/dashyard/dashyard-sales")
    main = task_def["containerDefinitions"][0]
    assert main["image"] == "repo:sales"
    assert main["portMappings"] == [{"containerPort": 8501, "protocol": "tcp"}]
    assert "command" not in main and "entryPoint" not in main  # the image's own start-up

    run = fargate.ecs.ran[0]
    network = run["networkConfiguration"]["awsvpcConfiguration"]
    assert network["securityGroups"] == ["sg-dashboards"]
    assert network["subnets"] == ["subnet-a", "subnet-b"]
    dashboard, timeout = run["overrides"]["containerOverrides"]
    passed = {e["name"]: e["value"] for e in dashboard["environment"]}
    assert passed == env  # credentials come from the task role, never as variables
    assert timeout["environment"] == [{"name": "TIMEOUT_SECONDS", "value": "43200"}]

    always_on = Job("ops", "repo:ops", 80, 256, 512, timeout_seconds=None)
    fargate.start(always_on, "i-2", {})
    limit = fargate.ecs.ran[1]["overrides"]["containerOverrides"][1]["environment"][0]["value"]
    assert limit == NO_TIMEOUT
    assert handle == "arn:task/1"


def test_a_new_role_that_ecs_cannot_assume_yet_is_retried(fargate):
    fargate.ecs.not_assumable_yet = 2
    assert fargate.start(JOB, "i-1", {}) == "arn:task/1"
    fargate.ecs.not_assumable_yet = 10
    with pytest.raises(ClientError):
        fargate.start(JOB, "i-2", {})


def test_address_poll_and_stop(fargate):
    handle = fargate.start(JOB, "i-1", {})
    task = fargate.ecs.tasks[handle]
    assert fargate.poll(handle).running and fargate.address(handle, 8501) is None
    task["attachments"] = [{"details": [{"name": "privateIPv4Address", "value": "10.0.1.7"}]}]
    task["lastStatus"] = "RUNNING"
    assert fargate.address(handle, 8501) == "10.0.1.7:8501"

    task["lastStatus"] = "STOPPED"
    task["stoppedReason"] = "Essential container in task exited"
    task["containers"] = [{"name": "dashboard", "exitCode": 1}, {"name": "timeout"}]
    state = fargate.poll(handle)
    assert (state.running, state.exit_code) == (False, 1) and "Essential" in state.detail
    task["containers"] = [
        {"name": "dashboard", "exitCode": 137},
        {"name": "timeout", "exitCode": 124},
    ]
    assert fargate.poll(handle).exit_code == TIMEOUT_EXIT_CODE

    fargate.stop(handle)
    assert fargate.ecs.stopped == [handle]
    assert fargate.poll("arn:task/unknown").gone


def test_logs_come_from_the_tasks_own_stream(fargate):
    handle = "arn:aws:ecs:eu-west-1:111122223333:task/cluster/0123456789abcdef"
    assert fargate.logs(handle) == ""  # nothing written yet: not an error
    stream = ("/dashyard/dashboards", "dashboard/dashboard/0123456789abcdef")
    fargate.cloudwatch.streams[stream] = [f"line {i}\n" for i in range(10)]
    assert fargate.logs(handle, lines=3) == "line 7\nline 8\nline 9"
    asked = fargate.cloudwatch.asked[-1]
    assert (asked["limit"], asked["startFromHead"]) == (3, False)


def test_dashyard_may_read_the_dashboards_log_group_and_no_other(template):
    statements = _statements(template, "DashyardTaskDefTaskRole")
    logs = [s for s in statements if "logs:GetLogEvents" in json.dumps(s["Action"])]
    assert len(logs) == 1 and logs[0]["Action"] == "logs:GetLogEvents"
    assert "DashboardLogs" in json.dumps(logs[0]["Resource"]) and logs[0]["Resource"] != "*"
    assert "DashboardLogs" in json.dumps(_environment(template)["DASHYARD_DASHBOARD_LOG_GROUP"])


def test_the_app_prepares_on_register_and_forgets_on_delete(admin, runner):
    from conftest import dashboard_yaml, register

    register(admin, dashboard_yaml("sales"))
    assert runner.prepared[0].data == ("s3://some-data/sales/",)
    register(admin, dashboard_yaml("sales"))  # unchanged: nothing to do
    assert len(runner.prepared) == 1
    register(admin, dashboard_yaml("sales", data=["s3://some-data/other/"]))
    assert runner.prepared[1].data == ("s3://some-data/other/",)
    admin.delete("/api/dashboards/sales")
    assert runner.forgotten == ["sales"]


# --- optional: the role GitHub Actions pushes images with --------------------------------


def _stack(**changes) -> Template:
    return Template.from_stack(DashyardStack(cdk.App(), "dashyard", **{**CONFIG, **changes}))


def test_without_asking_there_is_no_github_role_and_no_private_networking(template):
    template.resource_count_is("AWS::IAM::OIDCProvider", 0)
    template.resource_count_is("AWS::EC2::VPCEndpoint", 0)
    assert not [k for k in template.find_resources("AWS::IAM::Role") if "GitHub" in k]
    assert "GitHubPushRoleArn" not in template.find_outputs("*")
    assert _environment(template)["DASHYARD_ASSIGN_PUBLIC_IP"] == "true"
    assert template.find_outputs("DashboardsPrivate")["DashboardsPrivate"]["Value"] == "false"


def test_the_github_push_role_trusts_exactly_the_named_repositories():
    template = _stack(github_repositories="my-org/sales-dashboard, my-org/ops")
    template.resource_count_is("AWS::IAM::OIDCProvider", 1)
    roles = template.find_resources("AWS::IAM::Role")
    role = next(v for k, v in roles.items() if "GitHubPushRole" in k)
    trust = role["Properties"]["AssumeRolePolicyDocument"]["Statement"]
    assert len(trust) == 1 and trust[0]["Action"] == "sts:AssumeRoleWithWebIdentity"
    federated = json.dumps(trust[0]["Principal"]["Federated"])
    assert ":oidc-provider/token.actions.githubusercontent.com" in federated
    assert "GitHubOidc" in role["DependsOn"]  # created after the provider it trusts
    assert trust[0]["Condition"] == {
        "StringEquals": {"token.actions.githubusercontent.com:aud": "sts.amazonaws.com"},
        "StringLike": {
            "token.actions.githubusercontent.com:sub": [
                "repo:my-org/sales-dashboard:*",
                "repo:my-org/ops:*",
            ]
        },
    }
    statements = _statements(template, "GitHubPushRole")
    for statement in statements:
        actions = (
            statement["Action"] if isinstance(statement["Action"], list) else [statement["Action"]]
        )
        assert all(a.startswith("ecr:") for a in actions), actions  # ECR, and nothing else
        if actions != ["ecr:GetAuthorizationToken"]:  # that one cannot be limited to a repository
            assert (
                "Dashboards" in json.dumps(statement["Resource"]) and statement["Resource"] != "*"
            )
    granted = {
        a
        for s in statements
        for a in (s["Action"] if isinstance(s["Action"], list) else [s["Action"]])
    }
    assert "ecr:PutImage" in granted
    assert not granted & {
        "ecr:BatchGetImage",
        "ecr:GetDownloadUrlForLayer",
        "ecr:*",
        "ecr:DeleteRepository",
    }
    assert "GitHubPushRole" in json.dumps(template.find_outputs("GitHubPushRoleArn"))


def test_an_existing_github_provider_is_used_rather_than_created():
    arn = "arn:aws:iam::111122223333:oidc-provider/token.actions.githubusercontent.com"
    template = _stack(github_repositories="my-org/ops", github_oidc_provider_arn=arn)
    template.resource_count_is("AWS::IAM::OIDCProvider", 0)
    role = next(
        v for k, v in template.find_resources("AWS::IAM::Role").items() if "GitHubPushRole" in k
    )
    assert role["Properties"]["AssumeRolePolicyDocument"]["Statement"][0]["Principal"] == {
        "Federated": arn
    }


@pytest.mark.parametrize("repositories", ["my-org/*", "*/ops", "my-org", "my-org/a/b", "*"])
def test_the_github_role_cannot_be_opened_to_a_whole_owner(repositories):
    with pytest.raises(StackConfigError, match="not owner/name"):
        _stack(github_repositories=repositories)


# --- optional: a Cognito user pool of dashyard's own -------------------------------------


@pytest.fixture(scope="module")
def with_cognito() -> Template:
    config = {k: v for k, v in CONFIG.items() if not k.startswith("oidc")}
    return Template.from_stack(
        DashyardStack(
            cdk.App(), "dashyard", oidc_issuer=None, oidc_client_id=None, cognito="true", **config
        )
    )


def test_without_asking_there_is_no_user_pool(template):
    template.resource_count_is("AWS::Cognito::UserPool", 0)
    assert "UserPoolId" not in template.find_outputs("*")


def test_cognito_takes_the_place_of_a_provider_of_your_own(with_cognito):
    with_cognito.resource_count_is("AWS::Cognito::UserPool", 1)
    with_cognito.has_resource_properties(
        "AWS::Cognito::UserPool",
        {
            "AdminCreateUserConfig": {"AllowAdminCreateUserOnly": True},  # no self sign-up
            "UsernameAttributes": ["email"],
            "Policies": {"PasswordPolicy": {"MinimumLength": 12}},
        },
    )
    pool = next(iter(with_cognito.find_resources("AWS::Cognito::UserPool").values()))
    assert pool["DeletionPolicy"] == "Retain"  # it holds people's accounts
    with_cognito.has_resource_properties(
        "AWS::Cognito::UserPoolClient",
        {
            "GenerateSecret": False,  # a public client: nothing secret lands in the template
            "AllowedOAuthFlows": ["code"],
            "AllowedOAuthScopes": ["openid", "email", "profile"],
            "CallbackURLs": ["https://login.dash.example.com/auth/callback"],
            "LogoutURLs": ["https://login.dash.example.com/signed-out"],
            "ExplicitAuthFlows": ["ALLOW_ADMIN_USER_PASSWORD_AUTH", "ALLOW_REFRESH_TOKEN_AUTH"],
            "SupportedIdentityProviders": ["COGNITO"],
        },
    )
    with_cognito.has_resource_properties("AWS::Cognito::UserPoolGroup", {"GroupName": "admins"})
    environment = _environment(with_cognito)
    assert "Users" in json.dumps(environment["DASHYARD_OIDC_ISSUER"])  # the pool's own issuer
    assert "Users" in json.dumps(environment["DASHYARD_OIDC_CLIENT_ID"])
    assert environment["DASHYARD_OIDC_GROUPS_CLAIM"] == "cognito:groups"
    assert not any("SECRET" in n for n in environment if n != "DASHYARD_SECRETS_PREFIX")
    for output in ("UserPoolId", "UserPoolClientId", "SignInPage"):
        assert output in with_cognito.find_outputs("*")


def test_the_first_admin_group_gets_a_cognito_group(with_cognito):
    config = {k: v for k, v in CONFIG.items() if not k.startswith("oidc")}
    two = Template.from_stack(
        DashyardStack(
            cdk.App(), "dashyard", oidc_issuer=None, oidc_client_id=None, cognito="true",
            admin_groups="platform-team, data-leads", cognito_domain_prefix="acme-dashyard", **config,
        )
    )  # fmt: skip
    names = sorted(
        g["Properties"]["GroupName"]
        for g in two.find_resources("AWS::Cognito::UserPoolGroup").values()
    )
    assert names == ["platform-team"]  # the rest are made when someone is first put in them
    assert _environment(two)["DASHYARD_ADMIN_GROUPS"] == "platform-team,data-leads"
    two.has_resource_properties("AWS::Cognito::UserPoolDomain", {"Domain": "acme-dashyard"})


def test_cognito_and_your_own_provider_are_one_or_the_other():
    with pytest.raises(StackConfigError, match="cannot be combined"):
        DashyardStack(cdk.App(), "dashyard", cognito="true", **CONFIG)
    neither = {k: v for k, v in CONFIG.items() if not k.startswith("oidc")}
    with pytest.raises(StackConfigError) as e:
        DashyardStack(cdk.App(), "dashyard", oidc_issuer=None, oidc_client_id=None, **neither)
    assert "-c oidc_issuer=" in str(e.value) and "-c cognito=true" in str(e.value)
    with pytest.raises(StackConfigError, match="needs cognito=true"):
        DashyardStack(cdk.App(), "dashyard", cognito_domain_prefix="x", **CONFIG)
    with pytest.raises(StackConfigError, match="lowercase"):
        DashyardStack(
            cdk.App(), "dashyard", oidc_issuer=None, oidc_client_id=None, cognito="true",
            cognito_domain_prefix="Not Valid", **neither,
        )  # fmt: skip
    with pytest.raises(StackConfigError, match="true or false"):
        DashyardStack(cdk.App(), "dashyard", cognito="yes", **CONFIG)


def test_no_description_in_the_stack_has_a_character_ec2_rejects(template, private, with_cognito):
    """EC2 allows a fixed set of characters in descriptions (no apostrophe, for one), and
    refuses the whole deploy otherwise. Found by deploying to the emulator."""
    allowed = set(
        "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789 ._-:/()#,@[]+=&;{}!$*"
    )
    for t in (template, private, with_cognito):
        for kind in (
            "AWS::EC2::SecurityGroup",
            "AWS::EC2::SecurityGroupIngress",
            "AWS::EC2::SecurityGroupEgress",
        ):
            for key, resource in t.find_resources(kind).items():
                properties = resource["Properties"]
                texts = [properties.get("GroupDescription"), properties.get("Description")]
                for rule in properties.get("SecurityGroupIngress", []) + properties.get(
                    "SecurityGroupEgress", []
                ):
                    texts.append(rule.get("Description"))
                for text in texts:
                    if isinstance(text, str):  # the ones written here, not CDK's generated ones
                        assert set(text) <= allowed, (key, text)


def test_one_dashyard_task_unless_more_are_asked_for(template):
    template.has_resource_properties("AWS::ECS::Service", {"DesiredCount": 1})
    two = _stack(dashyard_instances="2")
    two.has_resource_properties("AWS::ECS::Service", {"DesiredCount": 2})
    for bad in ("0", "two", "50"):
        with pytest.raises(StackConfigError, match="1 to 4"):
            _stack(dashyard_instances=bad)


# --- optional: secrets for dashboards ---------------------------------------------------


def _allowing(template: Template, action: str) -> list[dict]:
    return [
        {"policy": name, **s}
        for name, p in template.find_resources("AWS::IAM::Policy").items()
        for s in p["Properties"]["PolicyDocument"]["Statement"]
        if action in ([s["Action"]] if isinstance(s["Action"], str) else s["Action"])
    ]


def test_without_asking_nothing_may_touch_secrets_manager(template):
    assert "secretsmanager" not in json.dumps(template.to_json())
    assert _environment(template)["DASHYARD_SECRETS_PREFIX"] == ""


def test_with_a_prefix_ecs_may_read_and_dashyard_may_only_look_up_secrets_under_it():
    template = _stack(secrets_prefix="dashyard/")
    assert _environment(template)["DASHYARD_SECRETS_PREFIX"] == "dashyard/"
    (read,) = _allowing(template, "secretsmanager:GetSecretValue")
    (look,) = _allowing(template, "secretsmanager:DescribeSecret")
    assert read["policy"].startswith("DashboardExecutionRole")  # ECS, for the container
    assert not look["policy"].startswith("DashboardExecutionRole")  # dashyard itself
    assert look["Action"] == "secretsmanager:DescribeSecret"  # and nothing more
    for statement in (read, look):
        assert json.dumps(statement["Resource"]).endswith(':secret:dashyard/*"]]}')
    # Nothing in the boundary: a dashboard's own role still cannot call Secrets Manager.
    boundary = template.find_resources("AWS::IAM::ManagedPolicy")
    assert "secretsmanager" not in json.dumps(boundary)


def test_private_dashboards_with_secrets_get_an_endpoint_to_fetch_them_through():
    def endpoints(**config) -> str:
        found = _stack(private_dashboards="true", **config).find_resources("AWS::EC2::VPCEndpoint")
        return json.dumps([e["Properties"]["ServiceName"] for e in found.values()])

    assert "secretsmanager" in endpoints(secrets_prefix="dashyard/")
    assert "secretsmanager" not in endpoints()


@pytest.mark.parametrize("bad", ["dashyard", "/", "a/b/", "*/", "dash yard/", ""])
def test_a_secrets_prefix_must_be_one_name_and_a_slash(bad):
    with pytest.raises(StackConfigError, match="secrets_prefix"):
        _stack(secrets_prefix=bad)


def test_fargate_names_secrets_by_arn_and_never_reads_them():
    settings = Settings(account_id="123456789012")

    class FakeSecrets:
        exceptions = type("E", (), {"ClientError": ClientError})
        calls: list = []

        def describe_secret(self, SecretId):  # noqa: N803
            self.calls.append(("describe_secret", SecretId))
            if SecretId == "dashyard/sales/gone":
                raise ClientError(
                    {"Error": {"Code": "ResourceNotFoundException"}}, "DescribeSecret"
                )
            return {
                "ARN": f"arn:aws:secretsmanager:eu-west-2:123456789012:secret:{SecretId}-AbCdEf"
            }

    ecs, secrets = FakeEcs(), FakeSecrets()
    runner = FargateRunner(settings, ecs=ecs, iam=FakeIam(), cloudwatch=FakeLogs(), secrets=secrets)
    job = dataclasses.replace(
        JOB,
        secrets=(
            ("DB_PASSWORD", "dashyard/sales/db:password"),
            ("API_TOKEN", "dashyard/sales/api"),
        ),
    )
    runner.start(job, "abc123", {"DASHYARD_NAME": "sales"})
    registered = ecs.registered[-1]
    main = next(c for c in registered["containerDefinitions"] if c["name"] == "dashboard")
    arn = "arn:aws:secretsmanager:eu-west-2:123456789012:secret:dashyard/sales/"
    assert main["secrets"] == [
        {"name": "DB_PASSWORD", "valueFrom": f"{arn}db-AbCdEf:password::"},
        {"name": "API_TOKEN", "valueFrom": f"{arn}api-AbCdEf"},
    ]
    assert {c[0] for c in secrets.calls} == {"describe_secret"}  # looked up, not read
    passed = json.dumps(ecs.ran[-1]["overrides"])
    assert "DB_PASSWORD" not in passed and "API_TOKEN" not in passed  # not as plain settings
    # No secrets: the key is left out altogether.
    runner.start(JOB, "abc124", {})
    main = next(c for c in ecs.registered[-1]["containerDefinitions"] if c["name"] == "dashboard")
    assert "secrets" not in main
    # One that is not there is said before anything is created.
    missing = dataclasses.replace(JOB, secrets=(("X", "dashyard/sales/gone"),))
    made = len(runner.iam.roles) if hasattr(runner.iam, "roles") else None
    with pytest.raises(ValueError, match="'dashyard/sales/gone' does not exist in Secrets Manager"):
        runner.prepare(missing)
    assert made is None or len(runner.iam.roles) == made


# --- optional: dashboards with no route to the internet ---------------------------------


@pytest.fixture(scope="module")
def private() -> Template:
    return _stack(private_dashboards="true")


def test_private_dashboards_run_in_subnets_with_no_route_out(private):
    subnets = private.find_resources("AWS::EC2::Subnet")
    isolated = [k for k in subnets if "dashboards" in k]
    assert len(isolated) == 2
    # Not one route from those subnets' route tables: nothing leads to an internet or NAT gateway.
    tables = {
        a["Properties"]["RouteTableId"]["Ref"]
        for k, a in private.find_resources("AWS::EC2::SubnetRouteTableAssociation").items()
        if "dashboards" in k
    }
    assert len(tables) == 2
    for route in private.find_resources("AWS::EC2::Route").values():
        assert route["Properties"]["RouteTableId"]["Ref"] not in tables
    private.resource_count_is("AWS::EC2::NatGateway", 0)

    environment = _environment(private)
    assert environment["DASHYARD_ASSIGN_PUBLIC_IP"] == "false"
    assert all(name in json.dumps(environment["DASHYARD_SUBNETS"]) for name in isolated)
    assert "public" not in json.dumps(environment["DASHYARD_SUBNETS"]).lower()
    assert private.find_outputs("DashboardsPrivate")["DashboardsPrivate"]["Value"] == "true"


def test_private_dashboards_reach_only_ecr_logs_and_the_allowed_buckets(private):
    endpoints = private.find_resources("AWS::EC2::VPCEndpoint")
    services = sorted(json.dumps(e["Properties"]["ServiceName"]) for e in endpoints.values())
    assert len(endpoints) == 4
    for wanted in (".ecr.api", ".ecr.dkr", ".logs", ".s3"):
        assert any(wanted in s for s in services), (wanted, services)
    gateway = next(e for e in endpoints.values() if e["Properties"]["VpcEndpointType"] == "Gateway")
    statements = gateway["Properties"]["PolicyDocument"]["Statement"]
    data, layers = statements
    assert sorted(data["Action"]) == ["s3:GetBucketLocation", "s3:GetObject", "s3:ListBucket"]
    assert data["Resource"] == [
        "arn:aws:s3:::sales-data",
        "arn:aws:s3:::shared-data",
        "arn:aws:s3:::sales-data/*",
        "arn:aws:s3:::shared-data/*",
    ]
    assert layers["Action"] == "s3:GetObject" and "starport-layer-bucket" in json.dumps(
        layers["Resource"]
    )
    # Nothing can be written to S3 through it, to any bucket, with any credentials.
    assert "Put" not in json.dumps(statements) and '"*"' not in json.dumps(
        [s["Resource"] for s in statements]
    )


def test_the_sidecar_image_comes_from_this_account_when_dashboards_are_private(private, template):
    def sidecar_image(t: Template) -> str:
        for definition in t.find_resources("AWS::ECS::TaskDefinition").values():
            for container in definition["Properties"]["ContainerDefinitions"]:
                if container["Name"] == "timeout":
                    return json.dumps(container["Image"])
        raise AssertionError("no timeout container")

    assert "public.ecr.aws" in sidecar_image(template)
    assert "public.ecr.aws" not in sidecar_image(private) and "dkr.ecr" in sidecar_image(private)
    # ...through a pull-through cache: ECR fetches the public image itself, so nothing is
    # built from a checkout and the task needs no route out.
    assert "/ecr-public/docker/library/busybox:stable" in sidecar_image(private)
    private.has_resource_properties(
        "AWS::ECR::PullThroughCacheRule",
        {"EcrRepositoryPrefix": "ecr-public", "UpstreamRegistryUrl": "public.ecr.aws"},
    )
    template.resource_count_is("AWS::ECR::PullThroughCacheRule", 0)
    assert "ecr:BatchImportUpstreamImage" in json.dumps(private.to_json())
    assert "ecr:BatchImportUpstreamImage" not in json.dumps(template.to_json())


def test_given_a_released_image_nothing_is_built_from_the_checkout():
    released = _stack(image="public.ecr.aws/example/dashyard:0.1.0", private_dashboards="true")
    text = json.dumps(released.to_json())
    assert "public.ecr.aws/example/dashyard:0.1.0" in text
    assert "cdk-hnb659fds" not in text  # no CDK asset: no bootstrap needed to deploy it


def test_private_dashboards_cannot_be_combined_with_other_registries_or_any_bucket_policy():
    with pytest.raises(StackConfigError, match="cannot be combined"):
        _stack(private_dashboards="true", image_registries="grafana/")
    with pytest.raises(StackConfigError, match="true or false"):
        _stack(private_dashboards="yes")
    open_buckets = _stack(private_dashboards="true", data_buckets="*")
    gateway = next(
        e for e in open_buckets.find_resources("AWS::EC2::VPCEndpoint").values()
        if e["Properties"]["VpcEndpointType"] == "Gateway"
    )  # fmt: skip
    assert "PolicyDocument" not in gateway["Properties"]  # nothing to restrict it to


def test_tasks_in_private_subnets_get_no_public_address(fargate):
    import dataclasses

    fargate.settings = dataclasses.replace(fargate.settings, assign_public_ip=False)
    fargate.start(JOB, "i-1", {})
    network = fargate.ecs.ran[0]["networkConfiguration"]["awsvpcConfiguration"]
    assert network["assignPublicIp"] == "DISABLED"


# --- docs/security.md says what the stack really creates --------------------------------


def test_the_security_page_lists_the_roles_the_stack_creates_and_real_tests():
    import re

    page = (ROOT / "docs" / "security.md").read_text()
    everything = _stack(
        oidc_issuer=None, oidc_client_id=None, cognito="true",
        github_repositories="my-org/sales", secrets_prefix="dashyard/",
    )  # fmt: skip
    created = {re.sub(r"[0-9A-F]{8}$", "", k) for k in everything.find_resources("AWS::IAM::Role")}
    section = page.split("## IAM roles the stack creates")[1].split("\n## ")[0]
    listed = set(re.findall(r"^\| `(\w+)` \|", section, re.M))
    assert listed == created  # a role added to the stack must be explained there

    referenced = re.findall(r"`(tests/\w+\.py)::(\w+)`", page)
    assert len(referenced) > 15
    for file, test in referenced:
        assert f"def {test}(" in (ROOT / file).read_text(), f"{file}::{test}"
