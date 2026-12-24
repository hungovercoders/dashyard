"""Upgrades: a new dashyard reads what the one before it wrote, brings older state up to
date exactly once, and refuses state from a release newer than itself."""

import json

import pytest
from conftest import dashboard_yaml, register
from fastapi.testclient import TestClient

from dashyard import storage as storage_module
from dashyard.app import RELEASE, create_app
from dashyard.contract import Instance
from dashyard.storage import FORMAT_KEY, STATE_FORMAT, StateTooNew, Storage


def marker(storage: Storage) -> dict | None:
    text = storage._get(FORMAT_KEY)
    return json.loads(text) if text else None


def test_a_new_bucket_is_marked_with_the_format_and_the_release(app, storage):
    assert marker(storage) == {"format": STATE_FORMAT, "release": RELEASE}
    assert RELEASE != "unknown"


def test_state_from_before_there_was_a_marker_is_read_as_it_is(
    settings, storage, runner, admin, on, browser
):
    register(admin, dashboard_yaml("sales"))
    browser(email="bob@example.com").visit("sales")
    admin.get("/api/dashboards/sales/usage")  # (everything written)
    storage.s3.delete_object(Bucket=settings.bucket, Key=FORMAT_KEY)  # as an older release left it
    upgraded = create_app(settings, runner)
    api = TestClient(upgraded, base_url=admin.base_url, headers=dict(admin.headers))
    assert [d["name"] for d in api.get("/api/dashboards").json()] == ["sales"]
    assert api.get("/api/dashboards/sales").json()["status"] in ("starting", "running")
    assert api.get("/api/dashboards/sales/usage").json()["sessions"] == 1
    assert {"dashboard.registered", "container.started"} <= {
        e["event"] for e in api.get("/api/dashboards/sales/audit").json()
    }
    assert marker(storage)["format"] == STATE_FORMAT
    # And the people signed in before the upgrade still are: the signing secret is kept.
    assert on("sales").get("/x").status_code == 200


def test_state_from_a_newer_dashyard_is_refused_with_what_to_do(settings, storage, runner, app):
    storage._put(FORMAT_KEY, json.dumps({"format": STATE_FORMAT + 1}), "application/json")
    with pytest.raises(StateTooNew) as refused:
        create_app(settings, runner)
    said = str(refused.value)
    assert f"format {STATE_FORMAT + 1}" in said and "newer dashyard" in said
    assert "Deploy the newer release again" in said and settings.bucket in said


@pytest.fixture
def two_formats_on(monkeypatch):
    """Pretend this release is two formats ahead, with a migration for each step."""
    ran = []

    def to_two(storage: Storage) -> None:
        ran.append("1->2")
        for spec in storage.list_dashboards():  # e.g. give every instance record a new field
            inst = storage.get_instance(spec.name)
            if inst is not None:
                storage._put(
                    f"dashboards/{spec.name}/instance.json",
                    json.dumps({**json.loads(inst.model_dump_json()), "zone": "a"}),
                    "application/json",
                )

    def to_three(storage: Storage) -> None:
        ran.append("2->3")

    monkeypatch.setattr(storage_module, "STATE_FORMAT", 3)
    monkeypatch.setattr(storage_module, "MIGRATIONS", {1: to_two, 2: to_three})
    return ran


def test_older_state_is_migrated_one_step_at_a_time_and_only_once(
    settings, storage, runner, admin, on, two_formats_on
):
    register(admin, dashboard_yaml("sales"))
    on("sales").get("/")
    assert Storage(settings).check_format("9.9.9") == 1
    assert two_formats_on == ["1->2", "2->3"]
    assert marker(storage) == {"format": 3, "release": "9.9.9"}
    assert json.loads(storage._get("dashboards/sales/instance.json"))["zone"] == "a"
    assert Storage(settings).check_format("9.9.9") == 3  # the next start: nothing to do
    assert two_formats_on == ["1->2", "2->3"]


def test_a_migration_that_dies_half_way_is_run_again_at_the_next_start(
    settings, storage, app, two_formats_on, monkeypatch
):
    def dies(_):
        raise RuntimeError("the task was stopped")

    monkeypatch.setitem(storage_module.MIGRATIONS, 2, dies)
    with pytest.raises(RuntimeError, match="the task was stopped"):
        Storage(settings).check_format()
    assert marker(storage)["format"] == 2  # the finished step is recorded, the other is not
    monkeypatch.setitem(storage_module.MIGRATIONS, 2, lambda _: two_formats_on.append("2->3"))
    assert Storage(settings).check_format() == 2
    assert two_formats_on == ["1->2", "2->3"] and marker(storage)["format"] == 3


def test_two_dashyards_starting_at_once_both_come_up_on_the_new_format(
    settings, storage, app, two_formats_on
):
    one, two = Storage(settings), Storage(settings)
    real = one._read
    raced = []

    def read(key):
        found = real(key)
        if key == FORMAT_KEY and not raced:
            raced.append(True)
            two.check_format("other")  # the other gets all the way through first
        return found

    one._read = read
    one.check_format("this")
    assert marker(storage)["format"] == 3
    assert two_formats_on.count("1->2") <= 2  # may run twice (they are safe to), never fails


def test_an_older_dashyard_reads_records_with_fields_it_does_not_know(storage, app, admin, on):
    """During an upgrade the old task runs beside the new one for a few minutes."""
    register(admin, dashboard_yaml("sales"))
    on("sales").get("/")
    key = "dashboards/sales/instance.json"
    newer = {**json.loads(storage._get(key)), "added_by_a_later_release": {"x": 1}}
    storage._put(key, json.dumps(newer), "application/json")
    assert isinstance(storage.get_instance("sales"), Instance)
    assert admin.get("/api/dashboards/sales").status_code == 200
    usage = {**storage.get_usage("sales"), "added_later": True}
    storage._put("dashboards/sales/usage.json", json.dumps(usage), "application/json")
    assert admin.get("/api/dashboards/sales/usage").status_code == 200
    on("sales").get("/x")  # and it still serves it
    assert app.state.sweep() == []


def test_administrators_and_the_cli_can_see_which_release_this_is(admin, on, capsys):
    from dashyard.cli import main

    assert admin.get("/api/version").json() == {"version": RELEASE, "state_format": STATE_FORMAT}
    assert on("admin", groups=["analysts"]).get("/api/version").status_code == 403
    assert "version" not in admin.get("/healthz").json()  # that one is open to anyone
    with pytest.raises(SystemExit):
        main(["--version"])
    assert capsys.readouterr().out.strip() == f"dashyard {RELEASE}"
