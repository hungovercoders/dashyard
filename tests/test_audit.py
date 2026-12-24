"""The audit log: who viewed, registered, changed, deployed, started and stopped what."""

import json
import time

from conftest import DOMAIN, HTML, dashboard_yaml, register


def events(admin, name: str = "sales") -> list[dict]:
    """A dashboard's events, oldest first."""
    return list(reversed(admin.get(f"/api/dashboards/{name}/audit").json()))


def kinds(admin, name: str = "sales") -> list[str]:
    return [e["event"] for e in events(admin, name)]


def test_registering_changing_and_removing_are_recorded_with_who_did_it(admin, on):
    register(admin, dashboard_yaml("sales", env={"REGION": "EMEA"}))
    register(admin, dashboard_yaml("sales", env={"REGION": "EMEA"}))  # unchanged: not an event
    register(admin, dashboard_yaml("sales", image="sales:v2"))
    ui = on("admin", groups=["admins"])
    ui.post("/dashboards/sales/delete")

    log = events(admin)
    assert [e["event"] for e in log] == [
        "dashboard.registered",
        "dashboard.changed",
        "dashboard.removed",
    ]
    assert [e["who"] for e in log] == ["root@example.com", "root@example.com", "ann@example.com"]
    assert log[1]["image"] == "sales:v2" and log[1]["groups"] == ["analysts"]
    assert all(e["dashboard"] == "sales" and e["at"].endswith("Z") for e in log)
    assert "EMEA" not in json.dumps(log)  # env values are never recorded
    # Its history outlives it.
    assert admin.get("/api/dashboards/sales").status_code == 404
    assert len(admin.get("/api/dashboards/sales/audit").json()) == 3


def test_views_and_refusals_are_recorded_once_per_session_not_per_request(
    browser, admin, sales_ready
):
    ann = browser(groups=["analysts"], email="ann@example.com")
    ann.visit("sales")
    for _ in range(5):
        ann.on("sales").get("/data")
    bob = browser(groups=["marketing"], email="bob@example.com")
    assert bob.visit("sales").status_code == 403

    log = [e for e in events(admin) if e["event"] in ("session.opened", "sign-in.refused")]
    assert [(e["event"], e["who"]) for e in log] == [
        ("session.opened", "ann@example.com"),
        ("sign-in.refused", "bob@example.com"),
    ]
    assert log[1]["groups"] == ["marketing"]
    dump = json.dumps(events(admin))
    assert "ticket" not in dump and ann.on("sales").cookies["dashyard"] not in dump


def test_container_starts_and_stops_say_why(admin, on, app, runner):
    register(admin, dashboard_yaml("sales", idle_timeout_seconds=60))
    sales = on("sales")
    sales.get("/")
    sales.get("/")
    app.state.sweep(time.time() + 61)
    admin.post("/api/dashboards/sales/start")
    admin.post("/api/dashboards/sales/stop")
    runner.fail_start = "no such image"
    sales.get("/")

    log = [e for e in events(admin) if e["event"].startswith("container.")]
    assert [(e["event"], e.get("who"), e.get("why")) for e in log] == [
        ("container.started", "a visit by ann@example.com", None),
        ("container.stopped", "dashyard", "nobody had used it for its idle timeout"),
        ("container.started", "root@example.com", None),
        ("container.stopped", "dashyard", "stopped by root@example.com"),
        ("container.failed-to-start", "a visit by ann@example.com", None),
    ]
    assert "no such image" in log[-1]["error"]
    assert log[0]["instance"] == log[1]["instance"] != log[2]["instance"]


def test_deploys_from_github_and_changes_to_the_deployers_list_are_recorded(admin, on, github):
    admin.put("/api/deployers", content="sales:\n  - repository: my-org/sales\n")
    token = {"aud": f"http://admin.{DOMAIN}", "ref": "refs/heads/main", "repository_id": "1"}

    def deploy(repository: str, image: str) -> int:
        ci = on("admin", signed_in=False)
        ci.headers["Authorization"] = f"Bearer {github.id_token(repository=repository, **token)}"
        return register(ci, dashboard_yaml("sales", image=image)).status_code

    assert deploy("my-org/sales", "sales:1") == 201
    assert deploy("evil/sales", "sales:hijacked") == 403

    log = events(admin)
    assert [(e["event"], e["who"]) for e in log] == [
        ("dashboard.registered", "my-org/sales at refs/heads/main"),
        ("deploy.refused", "evil/sales at refs/heads/main"),
    ]
    assert "not allowed to deploy" in log[1]["reason"]
    system = admin.get("/api/audit").json()
    assert system[0]["event"] == "deployers.changed" and system[0]["who"] == "root@example.com"
    assert system[0]["allowed"] == {"sales": ["my-org/sales"]}


def test_the_admin_page_shows_recent_activity_to_administrators_only(admin, on):
    register(admin, dashboard_yaml("sales"))
    ui = on("admin", groups=["admins"])
    assert 'hx-get="/dashboards/sales/activity"' in ui.get("/dashboards/sales").text
    activity = ui.get("/dashboards/sales/activity").text
    assert "dashboard.registered" in activity and "root@example.com" in activity
    for client in (on("admin", groups=["analysts"]), on("admin", signed_in=False)):
        assert client.get("/api/dashboards/sales/audit").status_code in (401, 403)
        assert client.get("/dashboards/sales/activity").status_code in (401, 403)
        assert client.get("/api/audit").status_code in (401, 403)


def test_a_failing_audit_write_does_not_fail_the_request(admin, on, app, monkeypatch):
    def broken(record):
        raise RuntimeError("S3 is having a day")

    monkeypatch.setattr(app.state.storage, "put_audit", broken)
    assert register(admin, dashboard_yaml("sales")).status_code == 201
    assert on("sales").get("/", headers=HTML).status_code == 503  # starting, as usual
    app.state.audit_flush()
    assert admin.get("/api/dashboards/sales").json()["status"] in ("starting", "running")
