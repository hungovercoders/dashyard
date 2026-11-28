"""dashboard.yaml is validated up front, and every problem is reported at once."""

import pytest
from conftest import dashboard_yaml, register

from dashyard.contract import RESERVED_NAMES, ContractError, parse_dashboard


def errors(text: str, **kwargs) -> list[str]:
    with pytest.raises(ContractError) as e:
        parse_dashboard(text, **kwargs)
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
    assert "dashyard's own bucket" in errors(text, state_bucket="dashyard-state")[0]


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


def test_not_yaml_and_not_a_mapping():
    assert "not valid YAML" in errors("name: [unclosed")[0]
    assert "must be a mapping" in errors("- just\n- a list")[0]
