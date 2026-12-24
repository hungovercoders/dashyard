"""dashboard.yaml is validated up front, and every problem is reported at once."""

import pytest
from conftest import dashboard_yaml, register

from dashyard.contract import (
    RESERVED_NAMES,
    ContractError,
    Policy,
    image_allowed,
    parse_dashboard,
)


def errors(text: str, policy: Policy | None = None) -> list[str]:
    with pytest.raises(ContractError) as e:
        parse_dashboard(text, policy)
    return e.value.errors


def test_the_example_is_valid(example_yaml):
    spec = parse_dashboard(example_yaml)
    assert (spec.name, spec.port, spec.always_on) == ("sales", 8501, False)
    assert spec.data == ["s3://dashyard-demo/sales/"]
    assert spec.access.groups == ["analysts"]
    assert spec.env == {"DATA_URI": "s3://dashyard-demo/sales/", "REGION_FILTER": "EMEA"}


def test_defaults():
    spec = parse_dashboard("name: a\nimage: a:1\nport: 80\naccess: {groups: [g]}")
    assert (spec.cpu, spec.memory, spec.idle_timeout_seconds) == (256, 512, 300)
    assert (spec.data, spec.env, spec.always_on) == ([], {}, False)


def test_every_problem_is_reported_together():
    found = errors(
        """
name: Sales_Dashboard
image: "has a space"
port: 99999
data: [s3://bucket/no-trailing-slash, "https://example.com/x/"]
access: {groups: []}
cpu: 300
env: {DB_PASSWORD: hunter2, AWS_REGION: eu-west-1}
colour: blue
"""
    )
    text = "\n".join(found)
    for expected in ("name:", "image:", "port:", "data:", "access.groups:", "env:", "colour:"):
        assert expected in text, f"no error mentions {expected}\n{text}"
    assert len(found) >= 7


@pytest.mark.parametrize("name", sorted(RESERVED_NAMES))
def test_reserved_names_cannot_be_registered(admin, name):
    assert f"name: '{name}' is reserved by dashyard" in errors(dashboard_yaml(name))[0]
    response = register(admin, dashboard_yaml(name))
    assert response.status_code == 422
    assert "reserved" in response.json()["errors"][0]
    assert admin.get(f"/api/dashboards/{name}").status_code == 404


@pytest.mark.parametrize("name", ["Sales", "1st", "a_b", "-a", "a-", "a.b", "", "x" * 41])
def test_a_name_must_be_a_plain_dns_label(name):
    assert errors(dashboard_yaml(name))[0].startswith("name:")


@pytest.mark.parametrize(
    "location, problem",
    [
        ("s3://bucket/sales", "must end with '/'"),
        ("s3://bucket/sales/*/", "not allowed"),
        ("s3://bucket/${aws:username}/", "not allowed"),
        ("s3://Bucket/sales/", "not an S3 location"),
        ("bucket/sales/", "not an S3 location"),
        ("s3:///sales/", "not an S3 location"),
    ],
)
def test_data_locations_are_plain_s3_folders(location, problem):
    assert problem in errors(dashboard_yaml(data=[location]))[0]


def test_a_whole_bucket_is_a_valid_location():
    assert parse_dashboard(dashboard_yaml(data=["s3://bucket/", "s3://other"])).data


def test_a_dashboard_may_not_read_dashyards_own_bucket():
    text = dashboard_yaml(data=["s3://dashyard-state/dashboards/"])
    assert "dashyard's own bucket" in errors(text, Policy(state_bucket="dashyard-state"))[0]


ECR = "123456789012.dkr.ecr.eu-west-1.amazonaws.com/dashboards"


def test_data_may_only_name_allowed_buckets():
    policy = Policy(data_buckets=("sales-data", "shared"))
    ok = dashboard_yaml(data=["s3://sales-data/2026/", "s3://shared/"])
    assert parse_dashboard(ok, policy).data == ["s3://sales-data/2026/", "s3://shared/"]
    found = errors(
        dashboard_yaml(data=["s3://sales-data/x/", "s3://payroll/", "s3://hr-records/y/"]), policy
    )
    assert len(found) == 2  # each bucket that is not allowed, and only those
    assert "'payroll' is not one this dashyard lets dashboards read" in found[0]
    assert "Allowed: sales-data, shared" in found[0] and "'hr-records'" in found[1]
    # A bucket whose name merely starts like an allowed one is another bucket.
    assert errors(dashboard_yaml(data=["s3://sales-data-private/"]), policy)
    assert parse_dashboard(dashboard_yaml(data=[]), policy).data == []


@pytest.mark.parametrize(
    "image, allowed",
    [
        (f"{ECR}:sales-abc123", True),
        (f"{ECR}@sha256:0123abcd", True),
        (f"{ECR}/team/app:1", True),
        (ECR, True),
        (f"{ECR}-evil:latest", False),  # a neighbour whose name starts the same
        (f"{ECR}.evil.example/x:1", False),
        ("123456789012.dkr.ecr.eu-west-1.amazonaws.com/other:1", False),
        (f"evil.example/{ECR}:1", False),
        ("grafana/grafana:11.4.0", True),
        ("grafana/grafana-oss:11.4.0", True),  # "grafana/" is a whole namespace
        ("grafanalabs/grafana:1", False),
        ("docker.io/grafana/grafana:11.4.0", False),  # compared as written
        ("nginx:latest", False),
    ],
)
def test_images_may_only_come_from_allowed_registries(image, allowed):
    registries = (ECR, "grafana/")
    assert image_allowed(image, registries) is allowed
    policy = Policy(image_registries=registries)
    if allowed:
        assert parse_dashboard(dashboard_yaml(image=image), policy).image == image
    else:
        found = errors(dashboard_yaml(image=image), policy)
        assert "is not from a registry this dashyard runs images from" in found[0]
        assert "grafana/" in found[0]


def test_bucket_and_registry_problems_are_reported_together():
    policy = Policy(state_bucket="state", data_buckets=("allowed",), image_registries=(ECR,))
    text = dashboard_yaml(image="nginx:latest", data=["s3://state/", "s3://nope/", "s3://allowed/"])
    found = errors(text, policy)
    assert len(found) == 3
    assert [f.split(":")[0] for f in found] == ["data", "data", "image"]


DIGEST = "sha256:" + "0123456789abcdef" * 4


@pytest.mark.parametrize(
    "image, pinned",
    [
        (f"{ECR}@{DIGEST}", True),
        (f"{ECR}:sales-abc123@{DIGEST}", True),  # a tag for people, the digest for the runner
        (f"{ECR}:sales-abc123", False),
        (f"{ECR}:latest", False),
        (ECR, False),
        (f"{ECR}@sha256:abc123", False),  # not a whole digest
        (f"{ECR}@{DIGEST.upper()}", False),
        (f"{ECR}@md5:{'0' * 32}", False),
        (f"{ECR}:sha256-{'0' * 64}", False),  # a tag that only looks like one
        (f"{ECR}@{DIGEST}-extra", False),
    ],
)
def test_images_must_be_named_by_digest_where_that_is_required(image, pinned):
    policy = Policy(require_digest=True)
    if pinned:
        assert parse_dashboard(dashboard_yaml(image=image), policy).image == image
    else:
        found = errors(dashboard_yaml(image=image), policy)
        assert "only runs images named by digest" in found[0] and "@sha256:" in found[0]
    assert parse_dashboard(dashboard_yaml(image=image), Policy()).image == image  # not required


def test_a_digest_does_not_excuse_the_registry_allowlist():
    policy = Policy(image_registries=(ECR,), require_digest=True)
    assert parse_dashboard(dashboard_yaml(image=f"{ECR}@{DIGEST}"), policy)
    found = errors(dashboard_yaml(image=f"evil.example/miner@{DIGEST}"), policy)
    assert len(found) == 1 and "registry" in found[0]
    both = errors(dashboard_yaml(image="evil.example/miner:latest"), policy)
    assert len(both) == 2  # wrong registry, and not pinned


def test_an_allowlist_setting_of_nothing_or_a_star_means_anything():
    assert Policy.allowlist("") is None and Policy.allowlist(" * ") is None
    assert Policy.allowlist("a, b ,,c") == ("a", "b", "c")
    assert Policy.allowlist("a,*") is None
    assert parse_dashboard(dashboard_yaml(image="anything:1"), Policy()).image == "anything:1"


def test_access_groups_are_required():
    assert "access" in errors("name: a\nimage: a:1\nport: 80")[0]
    assert "access.groups" in errors(dashboard_yaml(access={"groups": []}))[0]


@pytest.mark.parametrize("cpu, memory", [(256, 4096), (300, 512), (1024, 1024)])
def test_sizes_must_be_valid_on_fargate(cpu, memory):
    assert errors(dashboard_yaml(cpu=cpu, memory=memory))


def test_env_is_plain_settings_only():
    assert parse_dashboard(dashboard_yaml(env={"LIMIT": 5, "RATE": 0.5})).env == {
        "LIMIT": "5",
        "RATE": "0.5",
    }
    assert "looks like a secret" in errors(dashboard_yaml(env={"API_TOKEN": "x"}))[0]
    assert "set by dashyard" in errors(dashboard_yaml(env={"DASHYARD_NAME": "x"}))[0]
    assert "set by dashyard" in errors(dashboard_yaml(env={"AWS_ACCESS_KEY_ID": "x"}))[0]
    assert "not a valid" in errors(dashboard_yaml(env={"1ST": "x"}))[0]
    assert errors(dashboard_yaml(env={"FLAG": True}))  # quote it: a container only sees text


def test_health_path_and_start_timeout():
    spec = parse_dashboard(dashboard_yaml(health_path="/_stcore/health", start_timeout_seconds=60))
    assert (spec.health_path, spec.start_timeout_seconds) == ("/_stcore/health", 60)
    plain = parse_dashboard(dashboard_yaml())
    assert (plain.health_path, plain.start_timeout_seconds) == (None, None)
    assert parse_dashboard(dashboard_yaml(health_path="/health?full=1")).health_path
    for bad in ("health", "http://evil.example/x", "/a b", ""):
        assert errors(dashboard_yaml(health_path=bad))[0].startswith("health_path:"), bad
    assert errors(dashboard_yaml(start_timeout_seconds=5))[0].startswith("start_timeout_seconds:")
    assert errors(dashboard_yaml(start_timeout_seconds=99999))


def test_not_yaml_and_not_a_mapping():
    assert "not valid YAML" in errors("name: [unclosed")[0]
    assert "must be a mapping" in errors("- just\n- a list")[0]
