"""Two people (or two dashyards) changing the same thing at once: nobody's change is
silently lost. S3 itself checks each conditional write, so this holds between processes."""

import pytest
from conftest import DOMAIN, dashboard_yaml, register
from fastapi.testclient import TestClient

from dashyard.app import create_app
from dashyard.runner import RunState
from dashyard.storage import Conflict, Storage


def test_a_write_based_on_a_stale_read_is_refused_by_s3(storage):
    storage.put_dashboard("sales", "v1")
    text, version = storage.read_dashboard("sales")
    storage.put_dashboard("sales", "v2 by someone else")
    with pytest.raises(Conflict):
        storage.put_dashboard("sales", "v2 by me", version)
    assert storage.get_dashboard_text("sales") == "v2 by someone else"
    _, current = storage.read_dashboard("sales")
    storage.put_dashboard("sales", "v3", current)  # based on what is there: fine
    assert storage.get_dashboard_text("sales") == "v3"
    assert storage.read_dashboard("nothing") == (None, None)


def test_two_dashyards_starting_at_once_agree_on_the_signing_secret(settings, storage, monkeypatch):
    first, second = Storage(settings), Storage(settings)
    real_get = second._get
    answers = iter([None])  # the second looks before the first has written its secret...

    def racing_get(key):
        if key == "system/secret":
            try:
                return next(answers)
            except StopIteration:
                pass
        return real_get(key)

    monkeypatch.setattr(second, "_get", racing_get)
    mine = first.secret()
    assert second.secret() == mine  # ...and still ends up with the same one
    assert first.secret() == mine


def test_an_edit_in_the_admin_form_does_not_overwrite_a_change_made_meanwhile(admin, on):
    register(admin, dashboard_yaml("sales", image="sales:v1"))
    ui = on("admin", groups=["admins"])
    form = ui.get("/register?dashboard=sales").text
    version = form.split('name="version" value="')[1].split('"')[0].replace("&#34;", '"')
    assert 'name="editing" value="sales"' in form

    register(admin, dashboard_yaml("sales", image="sales:v2-from-ci"))  # a deploy lands meanwhile
    mine = {"yaml": dashboard_yaml("sales", image="sales:v1", cpu=512, memory=1024)}
    stale = ui.post("/register", data={**mine, "editing": "sales", "version": version})
    assert stale.status_code == 422
    assert "was changed by someone else while you were editing" in stale.text
    assert admin.get("/api/dashboards/sales").json()["image"] == "sales:v2-from-ci"  # not lost

    fresh = ui.get("/register?dashboard=sales").text
    version = fresh.split('name="version" value="')[1].split('"')[0].replace("&#34;", '"')
    mine = {"yaml": dashboard_yaml("sales", image="sales:v2-from-ci", cpu=512, memory=1024)}
    saved = ui.post("/register", data={**mine, "editing": "sales", "version": version})
    assert saved.status_code == 303
    assert admin.get("/api/dashboards/sales").json()["cpu"] == 512


def test_the_version_only_speaks_for_the_dashboard_that_was_opened(admin, on):
    register(admin, dashboard_yaml("sales"))
    ui = on("admin", groups=["admins"])
    form = ui.get("/register?dashboard=sales").text
    version = form.split('name="version" value="')[1].split('"')[0].replace("&#34;", '"')
    # Renaming in the form registers a new dashboard; sales' version does not apply to it.
    copy = ui.post(
        "/register",
        data={"yaml": dashboard_yaml("sales-copy"), "editing": "sales", "version": version},
    )
    assert copy.status_code == 303 and copy.headers["location"] == "/dashboards/sales-copy"
    # A deploy (the API, the CLI) carries no version: it means "make it this".
    assert register(admin, dashboard_yaml("sales", image="sales:v9")).status_code == 201


def test_two_administrators_saving_the_deployers_list_do_not_overwrite_each_other(admin, on):
    ui = on("admin", groups=["admins"])
    ui.post("/deployers", data={"yaml": "sales:\n  - repository: my-org/sales\n"})
    page = ui.get("/deployers").text
    version = page.split('name="version" value="')[1].split('"')[0].replace("&#34;", '"')
    admin.put("/api/deployers", content="ops:\n  - repository: my-org/ops\n")  # someone else
    stale = ui.post(
        "/deployers", data={"yaml": "sales:\n  - repository: my-org/other\n", "version": version}
    )
    assert stale.status_code == 422 and "changed by someone else" in stale.text
    assert list(admin.get("/api/deployers").json()) == ["ops"]


def test_two_first_deploys_at_the_same_moment_cannot_both_pin_a_repository(
    admin, on, app, github, monkeypatch
):
    """Two different repositories with the same name (one of them an impostor) deploy for
    the first time at once. Each reads "nobody is pinned yet"; only one may win."""
    admin.put("/api/deployers", content="sales:\n  - repository: my-org/sales\n")
    storage = app.state.storage
    real_read = storage._read
    rival_done = []

    def read_then_rival_writes(key):
        found = real_read(key)
        if key == "system/deployer-pins.json" and not rival_done:
            rival_done.append(True)  # between this read and our write, the rival pins itself
            Storage(storage.settings).update_deployer_pins(
                lambda pins: {**pins, "sales/my-org/sales": "2002"}
            )
        return found

    monkeypatch.setattr(storage, "_read", read_then_rival_writes)
    ci = on("admin", signed_in=False)
    token = github.id_token(
        aud=f"http://admin.{DOMAIN}",
        repository="my-org/sales",
        ref="refs/heads/main",
        repository_id="1001",
    )
    ci.headers["Authorization"] = f"Bearer {token}"
    assert register(ci, dashboard_yaml("sales")).status_code == 403  # the rival got there first
    assert storage.get_deployer_pins() == {"sales/my-org/sales": "2002"}  # and its pin stands
    assert admin.get("/api/dashboards/sales").status_code == 404


def test_pins_survive_a_concurrent_change_to_another_entry(settings, storage):
    one, two = Storage(settings), Storage(settings)
    one.update_deployer_pins(lambda pins: {**pins, "a/x/y": "1"})
    real_read = two._read
    calls = []

    def read(key):
        found = real_read(key)
        if not calls:
            calls.append(True)
            one.update_deployer_pins(lambda pins: {**pins, "b/x/y": "2"})
        return found

    two._read = read
    two.update_deployer_pins(lambda pins: {**pins, "c/x/y": "3"})
    assert storage.get_deployer_pins() == {"a/x/y": "1", "b/x/y": "2", "c/x/y": "3"}


def test_a_second_dashyard_sees_what_the_first_saved(settings, runner, admin, provider):
    register(admin, dashboard_yaml("sales"))
    other = TestClient(create_app(settings, runner), base_url=f"http://admin.{DOMAIN}")
    other.headers["Authorization"] = admin.headers["Authorization"]
    assert other.get("/api/dashboards/sales").status_code == 200


# --- two dashyards looking after the same dashboards ------------------------------------


@pytest.fixture
def second(settings, runner, app):
    """Another dashyard process on the same bucket and the same containers."""
    other = create_app(settings, runner)
    yield other
    other.state.audit_flush()


def as_viewer(app, on, host: str = "sales") -> TestClient:
    return TestClient(
        app, base_url=f"http://{host}.{DOMAIN}", cookies=on(host).cookies, follow_redirects=False
    )


def between_read_and_write(storage: Storage, key_suffix: str, read_number: int, do) -> None:
    """Run ``do`` just after this process has read a record for the nth time: the moment
    another process's write would otherwise be overwritten."""
    real, seen = storage._read, []

    def read(key):
        found = real(key)
        if key.endswith(key_suffix):
            seen.append(key)
            if len(seen) == read_number:
                do()
        return found

    storage._read = read


def test_two_first_visits_through_different_dashyards_start_one_container(
    admin, on, app, second, runner
):
    register(admin, dashboard_yaml("sales"))
    second.state.sweep()  # the other dashyard has learned of the new dashboard (it lists every 15s)
    first_visitor, second_visitor = as_viewer(app, on), as_viewer(second, on)
    # The first dashyard looks twice and finds it stopped (reads 1 and 2), then goes to
    # claim it (read 3). In that gap the other dashyard takes a visit too, and gets all the
    # way to starting it.
    between_read_and_write(
        app.state.storage,
        "instance.json",
        3,
        lambda: second_visitor.get("/", headers={"Accept": "text/html"}),
    )
    assert first_visitor.get("/", headers={"Accept": "text/html"}).status_code == 503
    assert len(runner.started) == 1  # not two
    record = app.state.storage.get_instance("sales")
    assert record.instance_id == runner.started[0]["instance_id"] and record.handle
    # Both then serve the same container.
    for visitor in (first_visitor, second_visitor):
        answer = visitor.get("/x")
        assert answer.status_code == 200, answer.text
        assert answer.json()["app"] == "sales"
    assert len(runner.started) == 1
    started = [
        e
        for e in admin.get("/api/dashboards/sales/audit").json()
        if e["event"] == "container.started"
    ]
    assert len(started) == 1


def test_a_stop_recorded_by_one_dashyard_is_not_overwritten_by_the_other(
    admin, on, app, second, runner
):
    register(admin, dashboard_yaml("sales"))
    runner.app_ready = False
    as_viewer(app, on).get("/")  # starting, not yet answering
    handle = runner.started[0]["instance_id"]
    api_two = TestClient(second, base_url=admin.base_url, headers=dict(admin.headers))

    def the_other_sees_it_die():
        runner.states[handle] = RunState(False, 1, "Traceback: boom")
        assert "boom" in api_two.get("/api/dashboards/sales").json()["error"]
        runner.states[handle] = RunState(True)  # (so this process still thinks it is fine)

    # This dashyard reads the record as "starting" (read 1), finds the container ready and
    # goes to write "running" (read 2); the other one has recorded the failure in between.
    runner.app_ready = True
    between_read_and_write(app.state.storage, "instance.json", 2, the_other_sees_it_die)
    state = admin.get("/api/dashboards/sales").json()
    assert state["status"] == "stopped" and "boom" in state["error"]  # the failure stands


def test_both_dashyards_noticing_a_death_record_it_once(admin, on, app, second, runner):
    register(admin, dashboard_yaml("sales"))
    as_viewer(app, on).get("/")
    as_viewer(app, on).get("/")
    runner.states[runner.started[0]["instance_id"]] = RunState(False, 3, "gone wrong")
    api_two = TestClient(second, base_url=admin.base_url, headers=dict(admin.headers))
    # The second dashyard reads the record as running (read 1), finds the container dead,
    # and goes to record that (read 2). The first has recorded it in between.
    between_read_and_write(
        second.state.storage,
        "instance.json",
        2,
        lambda: admin.get("/api/dashboards/sales").json()["status"] == "stopped" or 1 / 0,
    )
    assert api_two.get("/api/dashboards/sales").json()["status"] == "stopped"
    second.state.audit_flush()
    stops = [
        e
        for e in admin.get("/api/dashboards/sales/audit").json()
        if e["event"] == "container.stopped"
    ]
    assert len(stops) == 1  # so its running time is counted once, too


def test_a_start_abandoned_half_way_is_given_up_and_can_be_started_again(admin, on, app, runner):
    register(admin, dashboard_yaml("sales"))
    # A dashyard claimed it and then died before launching anything.
    from datetime import UTC, datetime, timedelta

    from dashyard.contract import Instance

    claim = Instance(
        name="sales", status="starting", instance_id="lost", port=8501, started_at=datetime.now(UTC)
    )
    app.state.storage.put_instance(claim)
    assert (
        as_viewer(app, on).get("/").status_code == 503 and runner.started == []
    )  # recent: wait for it
    claim.started_at = datetime.now(UTC) - timedelta(seconds=301)
    app.state.storage.put_instance(claim)
    assert as_viewer(app, on).get("/").status_code == 503
    assert len(runner.started) == 1  # given up on, and started properly
    assert app.state.storage.get_instance("sales").instance_id != "lost"


def test_stopping_a_dashboard_while_it_is_being_launched_leaves_no_container(
    admin, on, app, second, runner
):
    register(admin, dashboard_yaml("sales"))
    api_two = TestClient(second, base_url=admin.base_url, headers=dict(admin.headers))
    launch = runner.start

    def slow_launch(job, instance_id, env):
        api_two.post("/api/dashboards/sales/stop")  # an administrator, on the other dashyard
        return launch(job, instance_id, env)

    runner.start = slow_launch
    as_viewer(app, on).get("/")
    assert len(runner.started) == 1 and not runner.apps  # launched, then stopped again: no orphan
    assert admin.get("/api/dashboards/sales").json()["status"] == "stopped"


def test_a_dashboard_used_through_one_dashyard_is_not_idle_to_the_other(admin, on, app, second):
    register(admin, dashboard_yaml("sales", idle_timeout_seconds=60))
    as_viewer(app, on).get("/")
    as_viewer(app, on).get("/")
    second.state.sweep()  # the second has now seen it too
    import time

    for _ in range(3):  # all the traffic goes through the first, for longer than the timeout
        second.state.usage["sales"]["last"] -= 100
        as_viewer(app, on).get("/x")
        app.state.sweep()
        assert second.state.sweep() == []
    app.state.usage["sales"]["last"] -= 100  # then nobody uses it through either
    stored = app.state.storage.get_instance("sales")
    stored.last_used = time.time() - 100
    app.state.storage.put_instance(stored)
    second.state.usage["sales"]["last"] -= 100
    assert second.state.sweep() == ["sales"]
