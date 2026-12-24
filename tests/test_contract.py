"""dashboard.yaml is validated up front, and every problem is reported at once."""

from datetime import UTC, datetime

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


def moment(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=UTC)


def test_keep_warm_windows():
    spec = parse_dashboard(
        dashboard_yaml(
            keep_warm=[
                {
                    "days": ["mon", "tue", "wed", "thu", "fri"],
                    "from": "08:30",
                    "to": "18:00",
                    "timezone": "Europe/London",
                },
                {"days": ["sat"], "from": "10:00", "to": "12:00"},
            ]
        )
    )
    # Winter: London is on UTC. 2026-12-14 is a Monday.
    assert not spec.kept_up(moment("2026-12-14T08:29:59"))
    assert spec.kept_up(moment("2026-12-14T08:30:00"))
    assert spec.kept_up(moment("2026-12-14T17:59:59"))
    assert not spec.kept_up(moment("2026-12-14T18:00:00"))
    assert not spec.kept_up(moment("2026-12-13T12:00:00"))  # Sunday
    assert spec.kept_up(moment("2026-12-19T11:00:00")) and not spec.kept_up(
        moment("2026-12-19T12:00:00")
    )
    # Summer: London is an hour ahead of UTC, so 08:30 there is 07:30 UTC. 2026-06-15 is a Monday.
    assert spec.kept_up(moment("2026-06-15T07:30:00")) and not spec.kept_up(
        moment("2026-06-15T07:29:00")
    )
    assert not spec.kept_up(moment("2026-06-15T17:00:00"))  # 18:00 in London
    # Late on a Friday in New York is already Saturday in UTC: the day is the local one.
    ny = parse_dashboard(
        dashboard_yaml(
            keep_warm=[
                {"days": ["fri"], "from": "20:00", "to": "23:00", "timezone": "America/New_York"}
            ]
        )
    )
    assert ny.kept_up(moment("2026-12-19T02:00:00")) and not ny.kept_up(
        moment("2026-12-18T02:00:00")
    )

    assert not parse_dashboard(dashboard_yaml()).kept_up(moment("2026-12-14T09:00:00"))
    assert parse_dashboard(dashboard_yaml(always_on=True)).kept_up(moment("2026-12-13T03:00:00"))
    every_day = parse_dashboard(dashboard_yaml(keep_warm=[{"from": "00:00", "to": "23:59"}]))
    assert every_day.kept_up(moment("2026-12-13T03:00:00"))


@pytest.mark.parametrize(
    "window, problem",
    [
        ({"from": "18:00", "to": "08:30"}, "earlier than 'to'"),
        ({"from": "09:00", "to": "09:00"}, "earlier than 'to'"),
        ({"from": "9:00", "to": "18:00"}, "keep_warm.0.from"),
        ({"from": "09:00", "to": "24:00"}, "keep_warm.0.to"),
        ({"from": "09:00"}, "keep_warm.0.to"),
        ({"from": "09:00", "to": "18:00", "timezone": "Mars/Olympus"}, "not a time zone"),
        ({"from": "09:00", "to": "18:00", "days": ["monday"]}, "keep_warm.0.days"),
        ({"from": "09:00", "to": "18:00", "days": []}, "keep_warm.0.days"),
        ({"from": "09:00", "to": "18:00", "until": "x"}, "until"),
    ],
)
def test_keep_warm_mistakes_are_explained(window, problem):
    assert problem in "\n".join(errors(dashboard_yaml(keep_warm=[window])))


def test_an_unquoted_time_is_explained_rather_than_misread():
    text = "name: a\nimage: a:1\nport: 80\naccess: {groups: [g]}\nkeep_warm:\n  - from: 08:30\n    to: 18:00\n"
    assert 'write times in quotes, like "08:30"' in "\n".join(errors(text))


# --- secrets: names of secrets in Secrets Manager, never values --------------------------

WITH_SECRETS = Policy(secrets_prefix="dashyard/")


def test_secrets_are_named_and_only_a_dashboards_own_may_be():
    text = dashboard_yaml(
        "sales",
        secrets={"DB_PASSWORD": "dashyard/sales/db:password", "API_TOKEN": "dashyard/sales/api"},
    )
    spec = parse_dashboard(text, WITH_SECRETS)
    assert spec.secrets == {
        "DB_PASSWORD": "dashyard/sales/db:password",
        "API_TOKEN": "dashyard/sales/api",
    }
    # A name that would be refused in env as looking like a secret is what secrets is for.
    assert "looks like a secret" in errors(dashboard_yaml(env={"DB_PASSWORD": "x"}))[0]
    assert "name it under 'secrets'" in errors(dashboard_yaml(env={"DB_PASSWORD": "x"}))[0]

    for theirs in (
        "dashyard/ops/db",
        "dashyard/salesforce/db",
        "dashyard/db",
        "prod/sales/db",
        "sales/db",
    ):
        with pytest.raises(ContractError) as refused:
            parse_dashboard(dashboard_yaml("sales", secrets={"X": theirs}), WITH_SECRETS)
        assert "not one of this dashboard's own secrets" in refused.value.errors[0], theirs
        assert "'dashyard/sales/'" in refused.value.errors[0]


def test_a_deployment_without_a_secrets_prefix_gives_no_secrets():
    with pytest.raises(ContractError) as refused:
        parse_dashboard(dashboard_yaml("sales", secrets={"X": "dashyard/sales/db"}), Policy())
    assert "not set up to give dashboards secrets" in refused.value.errors[0]
    parse_dashboard(dashboard_yaml("sales"), Policy())  # no secrets asked for: nothing to say


@pytest.mark.parametrize(
    "secrets, problem",
    [
        ({"X": "hunter2 is my password"}, "not the name of a secret"),
        (
            {"X": "arn:aws:secretsmanager:eu-west-2:123456789012:secret:other-AbCdEf"},
            "not the name of a secret",
        ),
        ({"X": "dashyard/sales/db:a:b"}, "not the name of a secret"),
        ({"X": ""}, "not the name of a secret"),
        ({"AWS_SECRET_ACCESS_KEY": "dashyard/sales/k"}, "set by dashyard"),
        ({"DASHYARD_NAME": "dashyard/sales/k"}, "set by dashyard"),
        ({"not a name": "dashyard/sales/k"}, "not a valid environment variable name"),
    ],
)
def test_a_secret_reference_is_a_name_to_look_up(secrets, problem):
    assert problem in errors(dashboard_yaml("sales", secrets=secrets))[0]


def test_a_variable_cannot_be_both_a_setting_and_a_secret():
    text = dashboard_yaml("sales", env={"REGION": "EMEA"}, secrets={"REGION": "dashyard/sales/r"})
    assert "set in both 'env' and 'secrets'" in errors(text)[0]
