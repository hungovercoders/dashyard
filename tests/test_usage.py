"""Usage: who opened a dashboard and how long it ran, counted when things happen, never
per request."""

import dataclasses
import time
from datetime import UTC, datetime

from conftest import HTML, dashboard_yaml, register
from fastapi.testclient import TestClient

from dashyard.app import create_app
from dashyard.contract import USAGE_DAYS, apply_usage, summarize_usage
from dashyard.storage import Storage

NOON = datetime(2026, 6, 10, 12, 0, tzinfo=UTC).timestamp()
HOUR, DAY = 3600, 86400


def test_running_time_is_counted_against_the_days_it_fell_on():
    usage = apply_usage({}, "container.started", "dashyard", NOON)
    usage = apply_usage(usage, "container.stopped", "dashyard", NOON + 90 * 60)
    assert usage["days"]["2026-06-10"]["seconds"] == 90 * 60 and usage["running_since"] is None
    # Over two midnights: each day gets its share.
    usage = apply_usage(usage, "container.started", "dashyard", NOON + 10 * HOUR)  # 22:00
    usage = apply_usage(usage, "container.stopped", "dashyard", NOON + 10 * HOUR + 27 * HOUR)
    assert usage["days"]["2026-06-10"]["seconds"] == 90 * 60 + 2 * HOUR
    assert usage["days"]["2026-06-11"]["seconds"] == 24 * HOUR
    assert usage["days"]["2026-06-12"]["seconds"] == 1 * HOUR
    # A stop with nothing running, and a start when a stop was missed, do not double count.
    usage = apply_usage(usage, "container.stopped", "dashyard", NOON + 5 * DAY)
    usage = apply_usage(usage, "container.started", "dashyard", NOON + 6 * DAY)
    usage = apply_usage(usage, "container.started", "dashyard", NOON + 6 * DAY + HOUR)
    usage = apply_usage(usage, "container.stopped", "dashyard", NOON + 6 * DAY + 2 * HOUR)
    assert usage["days"]["2026-06-16"]["seconds"] == 2 * HOUR


def test_viewers_are_counted_as_distinct_people_without_keeping_who_they_were():
    usage = {}
    for who, at in (
        ("ann@example.com", NOON),
        ("Ann@Example.com ", NOON + 60),
        ("bob@example.com", NOON + 120),
    ):
        usage = apply_usage(usage, "session.opened", who, at)
    usage = apply_usage(usage, "session.opened", "ann@example.com", NOON + DAY)
    assert (
        usage["days"]["2026-06-10"]["sessions"] == 3
        and len(usage["days"]["2026-06-10"]["viewers"]) == 2
    )
    assert "ann@example.com" not in str(usage) and "bob" not in str(usage)
    summary = summarize_usage(usage, NOON + DAY + 60, cpu=256, memory=512)
    assert (summary["viewers"], summary["sessions"]) == (2, 4)  # ann on both days is one person
    assert summary["last_opened"] == datetime.fromtimestamp(NOON + DAY, UTC)
    assert [d["day"] for d in summary["by_day"]] == ["2026-06-11", "2026-06-10"]


def test_the_summary_covers_thirty_days_includes_what_is_running_and_sizes_it_for_fargate():
    usage = apply_usage({}, "container.started", "x", NOON - 40 * DAY)
    usage = apply_usage(usage, "container.stopped", "x", NOON - 40 * DAY + 10 * HOUR)  # too old
    usage = apply_usage(usage, "container.started", "x", NOON - 2 * DAY)
    usage = apply_usage(usage, "container.stopped", "x", NOON - 2 * DAY + 3 * HOUR)
    usage = apply_usage(usage, "container.started", "x", NOON - HOUR)  # still running
    summary = summarize_usage(usage, NOON, cpu=512, memory=2048)
    assert summary["running_hours"] == 4.0  # three finished, one so far
    assert (summary["vcpu_hours"], summary["gb_hours"]) == (2.0, 8.0)
    assert "seconds" not in str(
        usage["days"].get("2026-06-10", {})
    )  # looking does not count it twice
    assert summarize_usage({}, NOON, 256, 512)["last_opened"] is None


def test_old_days_are_dropped():
    usage = apply_usage({}, "session.opened", "ann", NOON)
    usage = apply_usage(usage, "session.opened", "ann", NOON + (USAGE_DAYS + 5) * DAY)
    assert list(usage["days"]) == [
        datetime.fromtimestamp(NOON + (USAGE_DAYS + 5) * DAY, UTC).strftime("%Y-%m-%d")
    ]


def test_opening_and_running_a_dashboard_shows_up_in_its_usage(browser, admin, on, app, runner):
    register(admin, dashboard_yaml("sales", idle_timeout_seconds=60, cpu=512, memory=1024))
    fresh = admin.get("/api/dashboards/sales/usage").json()
    assert (fresh["viewers"], fresh["sessions"], fresh["running_hours"], fresh["last_opened"]) == (
        0,
        0,
        0,
        None,
    )

    ann, bob = browser(email="ann@example.com"), browser(email="bob@example.com")
    ann.visit("sales")
    for _ in range(20):
        ann.on("sales").get("/data")  # requests are not sessions
    bob.visit("sales")
    ann.visit("sales")  # the same session again
    usage = admin.get("/api/dashboards/sales/usage").json()
    assert (usage["viewers"], usage["sessions"]) == (2, 2)
    assert usage["last_opened"].startswith(datetime.now(UTC).strftime("%Y-%m-%d"))
    assert usage["estimated_cost"] is None  # no prices configured: none invented

    # Running time: from the container's start to its stop, as the shared record has it.
    stored = app.state.storage.get_usage("sales")
    assert stored["running_since"] is not None
    stored["running_since"] -= 2 * HOUR  # as if it had started two hours ago
    app.state.storage._put(
        "dashboards/sales/usage.json", __import__("json").dumps(stored), "application/json"
    )
    assert (
        1.99 <= admin.get("/api/dashboards/sales/usage").json()["running_hours"] <= 2.01
    )  # while running
    app.state.sweep(time.time() + 61)  # idle: stopped
    after = admin.get("/api/dashboards/sales/usage").json()
    assert 1.99 <= after["running_hours"] <= 2.01 and after["vcpu_hours"] == round(
        after["running_hours"] / 2, 2
    )
    assert app.state.storage.get_usage("sales")["running_since"] is None


def test_running_time_survives_a_restart_of_dashyard(settings, storage, runner, admin, on):
    register(admin, dashboard_yaml("sales"))
    on("sales").get("/")  # started by this dashyard...
    admin.get("/api/dashboards/sales/usage")  # (lets the count be written)
    restarted = create_app(settings, runner)  # ...and stopped by its replacement
    api = TestClient(restarted, base_url=admin.base_url, headers=dict(admin.headers))
    stored = storage.get_usage("sales")
    stored["running_since"] -= 30 * 60
    storage._put(
        "dashboards/sales/usage.json", __import__("json").dumps(stored), "application/json"
    )
    api.post("/api/dashboards/sales/stop")
    assert 0.49 <= api.get("/api/dashboards/sales/usage").json()["running_hours"] <= 0.51


def test_counting_does_not_lose_events_counted_by_another_process(settings, storage):
    one, two = Storage(settings), Storage(settings)
    real_read, raced = two._read, []

    def read(key):
        found = real_read(key)
        if key.endswith("usage.json") and not raced:
            raced.append(True)
            one.record_usage("sales", "session.opened", "ann@example.com", NOON)
        return found

    two._read = read
    two.record_usage("sales", "session.opened", "bob@example.com", NOON)
    day = storage.get_usage("sales")["days"]["2026-06-10"]
    assert day["sessions"] == 2 and len(day["viewers"]) == 2


def test_an_estimated_cost_appears_only_when_prices_are_configured(
    settings, runner, admin, provider
):
    register(admin, dashboard_yaml("sales", cpu=1024, memory=2048))
    priced = create_app(
        dataclasses.replace(settings, vcpu_hour_price=0.04, gb_hour_price=0.004), runner
    )
    api = TestClient(priced, base_url=admin.base_url, headers=dict(admin.headers))
    stored = {"days": {datetime.now(UTC).strftime("%Y-%m-%d"): {"seconds": 10 * HOUR}}}
    priced.state.storage._put(
        "dashboards/sales/usage.json", __import__("json").dumps(stored), "application/json"
    )
    usage = api.get("/api/dashboards/sales/usage").json()
    assert (usage["vcpu_hours"], usage["gb_hours"]) == (10.0, 20.0)
    assert usage["estimated_cost"] == round(10 * 0.04 + 20 * 0.004, 2)


def test_the_admin_ui_shows_usage_in_the_list_and_on_the_dashboards_page(browser, admin, on):
    register(admin, dashboard_yaml("sales"))
    register(admin, dashboard_yaml("unused"))
    browser(email="bob@example.com").visit("sales")
    ui = on("admin", groups=["admins"])
    front = ui.get("/", headers=HTML).text
    assert "Last opened" in front and "Viewers, 30 days" in front and "never" in front  # 'unused'
    assert 'hx-get="/dashboards/sales/usage"' in ui.get("/dashboards/sales").text
    panel = ui.get("/dashboards/sales/usage").text
    assert "vCPU-hours" in panel and "Estimated cost" not in panel
    for client in (on("admin", groups=["analysts"]), on("admin", signed_in=False)):
        assert client.get("/api/dashboards/sales/usage").status_code in (401, 403)
