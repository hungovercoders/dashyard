"""Secrets for dashboards: named in dashboard.yaml, kept in Secrets Manager, and never
held by dashyard."""

import json

import boto3
import pytest
from conftest import HTML, dashboard_yaml, register

from dashyard.runner import DockerRunner, Job

NAMES = {"DB_PASSWORD": "dashyard/sales/db:password", "API_TOKEN": "dashyard/sales/api"}


def test_registering_passes_the_names_on_and_keeps_no_values(admin, on, app, runner):
    assert register(admin, dashboard_yaml("sales", secrets=NAMES)).status_code == 201
    assert dict(runner.prepared[-1].secrets) == NAMES
    on("sales").get("/")
    job = runner.started[-1]["job"]
    assert dict(job.secrets) == NAMES
    assert not set(NAMES) & set(runner.started[-1]["env"])  # not among the plain settings
    # What dashyard stores and shows is the names.
    assert admin.get("/api/dashboards/sales").json()["secrets"] == NAMES
    (event,) = [
        e
        for e in admin.get("/api/dashboards/sales/audit").json()
        if e["event"] == "dashboard.registered"
    ]
    assert event["secrets"] == sorted(NAMES.values())
    page = on("admin", groups=["admins"]).get("/dashboards/sales", headers=HTML).text
    assert "dashyard/sales/db:password" in page


def test_a_secret_that_is_not_there_is_refused_at_registration(admin, runner):
    runner.missing_secrets = {"dashyard/sales/db"}
    refused = register(admin, dashboard_yaml("sales", secrets=NAMES))
    assert refused.status_code == 422
    assert "does not exist" in json.dumps(refused.json())
    assert admin.get("/api/dashboards/sales").status_code == 404  # nothing was stored


def test_another_dashboards_secret_is_refused(admin):
    refused = register(admin, dashboard_yaml("sales", secrets={"X": "dashyard/ops/db"}))
    assert refused.status_code == 422
    assert "not one of this dashboard's own secrets" in json.dumps(refused.json())


# --- locally, against the AWS Emulator's Secrets Manager -------------------------------


@pytest.fixture
def vault(settings):
    client = boto3.client(
        "secretsmanager",
        endpoint_url=settings.s3_endpoint_url,
        aws_access_key_id=settings.s3_access_key,
        aws_secret_access_key=settings.s3_secret_key,
        region_name=settings.region,
        verify=settings.s3_ca_bundle or None,
    )
    made = []

    def put(name: str, value: str) -> None:
        client.create_secret(Name=name, SecretString=value)
        made.append(name)

    yield put
    for name in made:
        client.delete_secret(SecretId=name, ForceDeleteWithoutRecovery=True)


def job(name: str, **secrets) -> Job:
    return Job(name, "img", 8501, 256, 512, secrets=tuple(secrets.items()))


def test_the_local_runner_finds_and_reads_secrets_from_the_emulator(settings, vault):
    name = settings.bucket  # unique per test
    vault(f"dashyard/{name}/db", json.dumps({"password": "hunter2", "user": "ann"}))
    vault(f"dashyard/{name}/api", "tok-123")
    runner = DockerRunner(settings)
    wanted = job(name, DB_PASSWORD=f"dashyard/{name}/db:password", API_TOKEN=f"dashyard/{name}/api")
    runner.prepare(wanted)  # all there: nothing to say
    assert runner._secret_values(wanted) == {"DB_PASSWORD": "hunter2", "API_TOKEN": "tok-123"}
    assert runner._secret_values(job(name)) == {}

    with pytest.raises(ValueError, match=f"'dashyard/{name}/gone' does not exist"):
        runner.prepare(job(name, X=f"dashyard/{name}/gone"))
    with pytest.raises(RuntimeError, match="the secret for X could not be read"):
        runner._secret_values(job(name, X=f"dashyard/{name}/db:no-such-field"))
    with pytest.raises(RuntimeError, match="the secret for X could not be read"):
        runner._secret_values(job(name, X=f"dashyard/{name}/api:field"))  # not JSON
