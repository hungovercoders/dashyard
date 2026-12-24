"""The local loop: register a dashboard, open its address, and it is started and proxied."""

import time
from datetime import UTC, datetime, timedelta

from conftest import HTML, dashboard_yaml, register, websocket

from dashyard.runner import TIMEOUT_EXIT_CODE, RunState


def test_register_then_opening_the_address_starts_and_serves_it(admin, on, runner, example_yaml):
    created = register(admin, example_yaml)
    assert created.status_code == 201
    assert created.json()["status"] == "stopped"
    assert created.json()["url"] == "http://sales.dash.test/"
    assert not runner.started

    sales = on("sales")
    first = sales.get("/", headers=HTML)  # nobody had it open: this starts it
    assert first.status_code == 503 and first.headers["retry-after"] == "2"
    assert 'http-equiv="refresh"' in first.text and "starting" in first.text
    job, env = runner.started[0]["job"], runner.started[0]["env"]
    assert (job.name, job.image, job.port) == ("sales", "dashyard-example-sales:latest", 8501)
    assert (job.cpu, job.memory, job.data) == (256, 512, ("s3://dashyard-demo/sales/",))
    assert env["REGION_FILTER"] == "EMEA" and env["DATA_URI"] == "s3://dashyard-demo/sales/"

    answer = sales.get("/some/page?x=1&y=two%20words").json()  # the page reloads itself
    assert answer["app"] == "sales"
    assert answer["path"] == "/some/page?x=1&y=two%20words"  # served at /, path untouched
    assert answer["headers"]["host"] == "sales.dash.test"
    assert answer["headers"]["x-forwarded-host"] == "sales.dash.test"
    assert answer["headers"]["x-forwarded-proto"] == "http"
    assert len(runner.started) == 1
    assert admin.get("/api/dashboards/sales").json()["status"] == "running"


def test_a_request_that_is_not_a_page_gets_a_plain_503_while_starting(admin, on, runner):
    register(admin, dashboard_yaml())
    runner.app_ready = False
    response = on("sales").post("/api/query", json={})
    assert response.status_code == 503 and response.json() == {
        "detail": "the dashboard is starting"
    }
    assert on("sales").get("/").status_code == 503
    assert len(runner.started) == 1  # waiting does not start a second container
    runner.app_ready = True
    assert on("sales").get("/").status_code == 200


def test_post_bodies_and_methods_are_forwarded(admin, on, runner):
    register(admin, dashboard_yaml())
    sales = on("sales")
    sales.get("/")
    answer = sales.put("/thing", content=b"payload").json()
    assert (answer["method"], answer["path"], answer["body"]) == ("PUT", "/thing", "payload")
    assert sales.delete("/thing/1").json()["method"] == "DELETE"
    assert runner.app_for("sales").requests[-2]["headers"]["content-length"] == "7"


def test_websockets_are_proxied(admin, on):
    register(admin, dashboard_yaml())
    sales = on("sales")
    sales.get("/")
    with websocket(sales, "/_stcore/stream?a=b") as ws:
        ws.send_text("hello")
        assert ws.receive_text() == "sales heard hello"
        ws.send_text("again")
        assert ws.receive_text() == "sales heard again"


def test_each_dashboard_is_its_own_host(admin, on):
    register(admin, dashboard_yaml("sales"))
    register(admin, dashboard_yaml("ops"))
    assert on("sales").get("/").status_code == 503
    assert on("ops").get("/").status_code == 503
    assert on("sales").get("/").json()["app"] == "sales"
    assert on("ops").get("/").json()["app"] == "ops"
    assert on("nothing-here").get("/").status_code == 404


def test_scale_to_zero_after_the_idle_timeout_and_wake_on_open(admin, on, app, runner):
    register(admin, dashboard_yaml(idle_timeout_seconds=120))
    sales = on("sales")
    sales.get("/")
    assert sales.get("/").status_code == 200
    assert app.state.sweep(time.time() + 100) == []  # used 100 seconds ago: stays
    assert app.state.sweep(time.time() + 121) == ["sales"]
    assert not runner.apps
    assert admin.get("/api/dashboards/sales").json()["status"] == "stopped"

    assert sales.get("/", headers=HTML).status_code == 503  # opening it wakes it
    assert sales.get("/").status_code == 200
    assert len(runner.started) == 2


def test_an_open_websocket_counts_as_in_use(admin, on, app):
    register(admin, dashboard_yaml(idle_timeout_seconds=60))
    sales = on("sales")
    sales.get("/")
    with websocket(sales, "/stream") as ws:
        ws.send_text("x")
        ws.receive_text()
        assert app.state.sweep(time.time() + 3600) == []  # idle for an hour, but open
    assert app.state.sweep(time.time() + 30) == []  # closing it counts as use, just now
    assert app.state.sweep(time.time() + 61) == ["sales"]


def test_always_on_is_started_without_a_visit_and_never_swept(admin, app, runner):
    register(admin, dashboard_yaml(always_on=True))
    app.state.sweep()
    assert runner.started[0]["job"].timeout_seconds is None  # no limit on one start
    assert admin.get("/api/dashboards/sales").json()["status"] == "running"
    assert app.state.sweep(time.time() + 86400) == []

    admin.post("/api/dashboards/sales/stop")  # an admin stopping it is respected
    app.state.sweep()
    assert admin.get("/api/dashboards/sales").json()["status"] == "stopped"
    admin.post("/api/dashboards/sales/start")
    assert len(runner.started) == 2


def test_always_on_is_restarted_after_a_crash_but_not_in_a_tight_loop(admin, app, runner):
    register(admin, dashboard_yaml(always_on=True))
    app.state.sweep()
    handle = runner.started[0]["instance_id"]
    runner.states[handle] = RunState(False, 1, "Traceback: boom")
    app.state.sweep()
    state = admin.get("/api/dashboards/sales").json()
    assert state["status"] == "stopped" and "boom" in state["error"]
    app.state.sweep(time.time() + 30)
    assert len(runner.started) == 1
    app.state.sweep(time.time() + 90)
    assert len(runner.started) == 2


def test_a_crashed_dashboard_shows_a_failure_page_and_can_be_retried(admin, on, runner):
    register(admin, dashboard_yaml())
    sales = on("sales")
    sales.get("/")
    runner.states[runner.started[0]["instance_id"]] = RunState(False, 3, "secret log line")
    page = sales.get("/", headers=HTML)
    assert page.status_code == 503 and "could not be started" in page.text
    assert "secret log line" not in page.text  # the log tail is for the admin page only
    assert "refresh" not in page.text and "retry-after" not in page.headers
    assert len(runner.started) == 1  # not restarted by simply reloading
    assert "secret log line" in admin.get("/api/dashboards/sales").json()["error"]

    assert sales.post("/_dashyard/start").status_code == 303
    assert sales.get("/").status_code == 200
    assert len(runner.started) == 2


def test_a_start_that_fails_is_reported(admin, on, runner):
    register(admin, dashboard_yaml())
    runner.fail_start = "docker run failed: no such image"
    assert on("sales").get("/").status_code == 503
    assert "no such image" in admin.get("/api/dashboards/sales").json()["error"]


def test_a_container_that_never_answers_is_stopped(admin, on, app, runner, settings):
    register(admin, dashboard_yaml())
    runner.app_ready = False
    sales = on("sales")
    sales.get("/")
    instance = app.state.storage.get_instance("sales")
    instance.started_at = instance.started_at.replace(year=2020)
    app.state.storage.put_instance(instance)
    state = admin.get("/api/dashboards/sales").json()
    assert state["status"] == "stopped" and "nothing answered HTTP on port 8501" in state["error"]
    assert not runner.apps


def test_with_a_health_path_only_a_success_from_it_counts_as_ready(admin, on, runner):
    register(admin, dashboard_yaml(health_path="/healthz"))
    sales = on("sales")
    sales.get("/")  # starts it
    container = runner.app_for("sales")
    container.statuses["/healthz"] = 503  # up, answering, but not ready yet
    assert sales.get("/", headers=HTML).status_code == 503
    assert admin.get("/api/dashboards/sales").json()["status"] == "starting"
    assert [r["path"] for r in container.requests] == ["/healthz", "/healthz"]  # nothing else
    container.statuses["/healthz"] = 200
    assert sales.get("/page").json()["path"] == "/page"
    assert admin.get("/api/dashboards/sales").json()["status"] == "running"


def test_a_health_path_that_never_passes_fails_with_a_message_naming_it(admin, on, app, runner):
    register(admin, dashboard_yaml(health_path="/healthz", start_timeout_seconds=30))
    on("sales").get("/")
    runner.app_for("sales").statuses["/healthz"] = 500
    instance = app.state.storage.get_instance("sales")
    assert (instance.health_path, instance.start_timeout_seconds) == ("/healthz", 30)
    instance.started_at = instance.started_at - timedelta(seconds=25)
    app.state.storage.put_instance(instance)
    assert admin.get("/api/dashboards/sales").json()["status"] == "starting"  # 25s: still inside
    instance.started_at = instance.started_at - timedelta(seconds=10)
    app.state.storage.put_instance(instance)
    state = admin.get("/api/dashboards/sales").json()
    assert state["status"] == "stopped"
    assert "/healthz on port 8501 did not answer with a success within 30 seconds" in state["error"]


def test_without_a_health_path_any_answer_counts_as_before(admin, on, runner):
    register(admin, dashboard_yaml())
    sales = on("sales")
    sales.get("/")
    runner.app_for("sales").statuses["/"] = 500  # an error page is still "something answers"
    assert sales.get("/").status_code == 500
    assert admin.get("/api/dashboards/sales").json()["status"] == "running"


def test_reaching_the_backstop_lifetime_is_not_an_error(admin, on, runner, settings):
    register(admin, dashboard_yaml())
    sales = on("sales")
    sales.get("/")
    assert runner.started[0]["job"].timeout_seconds == settings.max_run_seconds
    runner.states[runner.started[0]["instance_id"]] = RunState(
        False, TIMEOUT_EXIT_CODE, "timed out"
    )
    assert admin.get("/api/dashboards/sales").json()["error"] is None
    sales.get("/")
    assert len(runner.started) == 2  # simply started again by the next visit


def test_saving_a_changed_definition_stops_the_old_container(admin, on, runner):
    register(admin, dashboard_yaml())
    sales = on("sales")
    sales.get("/")
    assert register(admin, dashboard_yaml()).json()["status"] == "running"  # unchanged: untouched
    assert register(admin, dashboard_yaml(image="sales:v2")).json()["status"] == "stopped"
    sales.get("/")
    assert runner.started[-1]["job"].image == "sales:v2"


def test_deleting_stops_and_forgets(admin, on, runner):
    register(admin, dashboard_yaml())
    on("sales").get("/")
    assert admin.delete("/api/dashboards/sales").status_code == 204
    assert not runner.apps
    assert admin.get("/api/dashboards/sales").status_code == 404
    assert on("sales").get("/").status_code == 404
    assert admin.delete("/api/dashboards/sales").status_code == 404


def test_admin_ui_pages(on, example_yaml):
    admin = on("admin", groups=["admins"])
    home = admin.get("/")
    assert "No dashboards yet" in home.text
    # The page's buttons need its script, and it comes from dashyard itself, not a CDN.
    assert "https://" not in home.text.split("<style>")[0]
    script = admin.get("/_dashyard/htmx.js")
    assert script.status_code == 200 and "htmx" in script.text and len(script.content) > 10000
    assert "my-dashboard" in admin.get("/register").text

    bad = admin.post("/register", data={"yaml": "name: login\nimage: x\nport: 1"})
    assert bad.status_code == 422 and "reserved" in bad.text and "access" in bad.text
    saved = admin.post("/register", data={"yaml": example_yaml})
    assert (saved.status_code, saved.headers["location"]) == (303, "/dashboards/sales")

    assert "http://sales.dash.test/" in admin.get("/").text
    detail = admin.get("/dashboards/sales").text
    assert "REGION_FILTER: EMEA" in detail and "stopped" in detail
    assert "REGION_FILTER: EMEA" in admin.get("/register?dashboard=sales").text

    assert "starting" in admin.post("/dashboards/sales/start").text
    assert "running" in admin.get("/dashboards/sales/state").text
    assert on("sales").get("/").status_code == 200
    assert "stopped" in admin.post("/dashboards/sales/stop").text
    assert admin.post("/dashboards/sales/delete").headers["location"] == "/"
    assert admin.get("/dashboards/sales").status_code == 404


def test_the_admin_ui_and_api_exist_only_on_the_admin_host(admin, on, app):
    register(admin, dashboard_yaml())
    assert on("").get("/").headers["location"] == "http://admin.dash.test/"
    assert on("login").get("/").headers["location"] == "http://admin.dash.test/"
    for host in ("", "login", "www", "not-a-dashboard"):
        assert on(host).get("/api/dashboards").status_code == 404
        assert on(host).get("/register").status_code == 404
    # On a dashboard's host every path belongs to the dashboard.
    assert on("sales").get("/api/dashboards").status_code == 503
    assert on("sales").get("/api/dashboards").json()["path"] == "/api/dashboards"
    # And the gateway cannot be addressed by path from another host.
    assert admin.get("/_gateway/sales/").status_code == 404
    assert on("").get("/_gateway/sales/").status_code == 404
    assert on("evil.example").get("/").status_code == 404
    assert on("").get("/healthz").json() == {"ok": True}


def test_the_admin_sees_a_containers_output_while_it_runs_and_after_it_stops(admin, on, runner):
    register(admin, dashboard_yaml())
    assert admin.get("/api/dashboards/sales/logs").json()["text"] == ""  # never ran
    sales = on("sales")
    sales.get("/")
    handle = runner.started[0]["instance_id"]
    runner.output[handle] = [f"line {i}" for i in range(300)]
    running = admin.get("/api/dashboards/sales/logs").json()
    assert running["of"] == "the running container"
    assert running["text"].splitlines()[0] == "line 100" and running["text"].endswith("line 299")

    runner.output[handle].append("Traceback: it all went wrong")
    runner.states[handle] = RunState(False, 1, "boom")
    sales.get("/")  # notices it has died, and stops it (which is when Docker forgets its output)
    assert handle not in runner.output
    after = admin.get("/api/dashboards/sales/logs").json()
    assert after["of"] == "the last container that stopped"
    assert after["text"].endswith("Traceback: it all went wrong")

    admin.delete("/api/dashboards/sales")
    register(admin, dashboard_yaml())
    assert admin.get("/api/dashboards/sales/logs").json()["text"] == ""  # not the old one's


def test_logs_are_for_administrators_and_never_on_the_viewers_page(admin, on, runner):
    register(admin, dashboard_yaml())
    sales = on("sales")
    sales.get("/")
    runner.output[runner.started[0]["instance_id"]] = ["customer 4411 owes 9000"]
    ui = on("admin", groups=["admins"])
    assert 'hx-get="/dashboards/sales/logs"' in ui.get("/dashboards/sales").text
    assert "customer 4411 owes 9000" in ui.get("/dashboards/sales/logs").text
    assert "<script" not in ui.get("/dashboards/sales/logs").text  # a fragment, escaped
    for client in (on("admin", groups=["analysts"]), on("admin", signed_in=False)):
        assert client.get("/api/dashboards/sales/logs").status_code in (401, 403)
        assert client.get("/dashboards/sales/logs").status_code in (401, 403)
    assert sales.get("/_dashyard/logs").status_code == 404  # no such thing on a dashboard's host
    assert (
        "customer 4411" not in sales.get("/dashboards/sales/logs").text
    )  # that is the container's path


def test_logs_that_cannot_be_read_are_reported_not_fatal(admin, on, runner):
    register(admin, dashboard_yaml())
    on("sales").get("/")
    runner.fail_logs = "the log stream has expired"
    assert "expired" in admin.get("/api/dashboards/sales/logs").json()["problem"]
    ui = on("admin", groups=["admins"])
    assert "could not read the logs" in ui.get("/dashboards/sales/logs").text
    assert admin.post("/api/dashboards/sales/stop").json()["status"] == "stopped"  # still stops
    assert not runner.apps


WORKDAY = [{"days": ["mon"], "from": "08:30", "to": "18:00"}]


def next_monday(hour: int) -> float:
    """That hour (UTC) on the first Monday after today: always in the future, whenever the
    tests run, so "idle since then" never depends on the calendar."""
    today = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    monday = today + timedelta(days=7 - today.weekday())
    return (monday + timedelta(hours=hour)).timestamp()


MONDAY_9AM, MONDAY_7PM = next_monday(9), next_monday(19)


def test_inside_a_keep_warm_window_it_is_started_and_kept_without_a_visitor(admin, app, runner):
    register(admin, dashboard_yaml(keep_warm=WORKDAY, idle_timeout_seconds=60))
    assert app.state.sweep(MONDAY_7PM) == [] and not runner.started  # outside: left alone
    assert app.state.sweep(MONDAY_9AM) == []
    assert len(runner.started) == 1  # inside: started with nobody asking
    assert runner.started[0]["job"].timeout_seconds is not None  # unlike always_on, still bounded
    assert app.state.sweep(MONDAY_9AM + 3600) == []  # an hour idle, still inside: kept
    assert admin.get("/api/dashboards/sales").json()["status"] == "running"
    started = [
        e
        for e in admin.get("/api/dashboards/sales/audit").json()
        if e["event"] == "container.started"
    ]
    assert started[0]["who"] == "dashyard, because it is inside a keep_warm window"


def test_outside_its_windows_a_keep_warm_dashboard_scales_to_zero_as_usual(
    admin, on, app, runner, monkeypatch
):
    register(admin, dashboard_yaml(keep_warm=WORKDAY, idle_timeout_seconds=60))
    app.state.sweep(MONDAY_9AM)
    app.state.usage["sales"]["last"] = MONDAY_9AM  # last used at nine that morning
    assert app.state.sweep(MONDAY_7PM) == ["sales"]  # the window has closed and nobody is using it
    assert not runner.apps
    assert app.state.sweep(MONDAY_7PM + 30) == [] and len(runner.started) == 1  # and it stays down
    on("sales").get("/")  # a visit outside the window still wakes it
    assert len(runner.started) == 2


def test_a_keep_warm_dashboard_that_crashes_is_restarted_inside_its_window_only(admin, app, runner):
    register(admin, dashboard_yaml(keep_warm=WORKDAY))
    app.state.sweep(MONDAY_9AM)
    runner.states[runner.started[0]["instance_id"]] = RunState(False, 1, "boom")
    app.state.sweep(MONDAY_7PM)  # noticed outside the window: nothing restarts it
    assert "boom" in admin.get("/api/dashboards/sales").json()["error"]
    assert len(runner.started) == 1
    app.state.sweep(MONDAY_9AM + 7 * 86400)  # the next window opens: it is brought back
    assert len(runner.started) == 2
