"""Things that only go wrong under awkward timing or hostile input."""

import dataclasses
import socket
import subprocess
import time
import uuid

import httpx
import pytest
from conftest import DOMAIN, HTML, Browser, dashboard_yaml, register, websocket
from fastapi.testclient import TestClient

from dashyard import runner as runner_module
from dashyard.app import SPEC_CACHE_SIZE, _answers, create_app
from dashyard.runner import DockerRunner, Job

# --- removing a dashboard someone has open ------------------------------------------


def test_a_request_racing_a_removal_does_not_start_an_orphan_container(admin, on, app, runner):
    register(admin, dashboard_yaml("sales"))
    sales = on("sales")
    sales.get("/")
    assert sales.get("/").status_code == 200
    stale = app.state.specs["sales"]  # what a request already on its way still holds

    assert admin.delete("/api/dashboards/sales").status_code == 204
    app.state.specs["sales"] = (time.time() + 60, stale[1])
    assert sales.get("/", headers=HTML).status_code == 404  # the viewer's tab reloading
    assert sales.post("/_dashyard/start").status_code == 404
    with pytest.raises(Exception):  # noqa: B017, PT011 - refused, one way or another
        with websocket(sales, "/stream"):
            pass
    assert len(runner.started) == 1 and not runner.apps  # nothing was started again
    assert app.state.storage.get_instance("sales") is None
    assert runner.forgotten == ["sales"]
    assert app.state.sweep(time.time() + 99999) == []


# --- names from the Host header ------------------------------------------------------


def count_s3_calls(app, monkeypatch) -> list[str]:
    """Record every call dashyard makes to its bucket from here on."""
    calls: list[str] = []
    s3 = app.state.storage.s3
    for operation in ("get_object", "put_object", "list_objects_v2", "get_paginator"):
        real = getattr(s3, operation)

        def spy(*args, _real=real, _operation=operation, **kwargs):
            calls.append(_operation)
            return _real(*args, **kwargs)

        monkeypatch.setattr(s3, operation, spy)
    return calls


def test_requests_for_unknown_hosts_cost_no_s3_calls_and_no_memory(app, admin, on, monkeypatch):
    register(admin, dashboard_yaml("sales"))
    calls = count_s3_calls(app, monkeypatch)
    client = on("x", signed_in=False)
    for i in range(SPEC_CACHE_SIZE + 300):
        host = f"h{i}-{uuid.uuid4().hex[:6]}.{DOMAIN}"
        assert client.get("/", headers={"Host": host}).status_code == 404
    assert (
        client.get(
            "/login?app=nothing-here&state=s", headers={"Host": f"login.{DOMAIN}"}
        ).status_code
        == 404
    )
    assert calls == []  # not one, however many names are tried
    assert len(app.state.specs) <= SPEC_CACHE_SIZE
    assert on("sales").get("/").status_code == 503  # a real one is still found (and starts)


def test_a_dashboard_is_reachable_the_moment_it_is_registered_and_gone_when_removed(admin, on):
    assert on("fresh").get("/").status_code == 404
    register(admin, dashboard_yaml("fresh"))
    assert on("fresh").get("/").status_code == 503  # starting
    admin.delete("/api/dashboards/fresh")
    assert on("fresh").get("/").status_code == 404


def test_a_dashboard_registered_by_another_dashyard_is_found_within_a_sweep_interval(
    settings, runner, admin, app, on, monkeypatch
):
    other = create_app(settings, runner)  # started before the dashboard exists
    register(admin, dashboard_yaml("sales"))
    client = TestClient(other, base_url=f"http://sales.{DOMAIN}", cookies=on("sales").cookies)
    assert client.get("/").status_code == 404  # it listed a moment ago and does not ask again yet
    calls = count_s3_calls(other, monkeypatch)
    later = time.time() + 16
    monkeypatch.setattr("dashyard.app.time.time", lambda: later)
    assert client.get("/").status_code == 503
    for i in range(50):  # and a flood of unknown names right after still lists at most once
        client.get("/", headers={"Host": f"nope{i}.{DOMAIN}"})
    assert calls.count("get_paginator") == 1


# --- two dashyards side by side, as during a deploy of dashyard itself -----------------


def test_a_second_dashyard_that_sees_no_traffic_does_not_stop_a_dashboard_in_use(
    settings, storage, runner, provider, admin, app, on
):
    register(admin, dashboard_yaml("sales", idle_timeout_seconds=60))
    old = on("sales")
    old.get("/")
    assert old.get("/").status_code == 200  # the old dashyard has served it

    new_app = create_app(settings, runner)  # its replacement: same bucket, same containers
    new = TestClient(new_app, base_url=old.base_url, cookies=old.cookies, follow_redirects=False)
    # Traffic moves to the new one. The old one hears nothing more, for longer than the
    # idle timeout, while it drains.
    app.state.usage["sales"]["last"] -= 300
    assert new.get("/").status_code == 200
    new_app.state.sweep()  # the new one notes in the shared record that it is in use
    assert app.state.sweep() == []
    assert new.get("/").status_code == 200 and len(runner.started) == 1

    # Once nobody uses it through either, it is stopped as usual.
    assert new_app.state.sweep(time.time() + 61) == ["sales"]


def test_an_open_websocket_on_the_other_dashyard_counts_too(settings, runner, admin, app, on):
    register(admin, dashboard_yaml("sales", idle_timeout_seconds=60))
    old = on("sales")
    old.get("/")
    old.get("/")
    new_app = create_app(settings, runner)
    new = TestClient(new_app, base_url=old.base_url, cookies=old.cookies, follow_redirects=False)
    with websocket(new, "/stream") as ws:
        ws.send_text("x")
        ws.receive_text()
        app.state.usage["sales"]["last"] -= 300
        new_app.state.sweep()
        assert app.state.sweep() == []


# --- slow dashboards -------------------------------------------------------------------


def test_a_slow_first_page_counts_as_answering():
    listening = socket.socket()
    listening.bind(("127.0.0.1", 0))
    listening.listen()  # accepts connections, then says nothing for a long time
    assert _answers(f"127.0.0.1:{listening.getsockname()[1]}") is True
    closed = socket.socket()
    closed.bind(("127.0.0.1", 0))
    port = closed.getsockname()[1]
    closed.close()
    assert _answers(f"127.0.0.1:{port}") is False
    listening.close()


def test_a_slow_request_is_a_timeout_not_a_dashboard_that_is_starting(
    admin, on, runner, monkeypatch
):
    register(admin, dashboard_yaml("sales"))
    sales = on("sales")
    sales.get("/")
    assert sales.get("/").status_code == 200

    async def too_slow(self, request, **kwargs):
        raise httpx.ReadTimeout("slow", request=request)

    monkeypatch.setattr(httpx.AsyncClient, "send", too_slow)
    for response in (sales.post("/export"), sales.get("/", headers=HTML)):
        assert response.status_code == 504
        assert "retry-after" not in response.headers and "refresh" not in response.text
    monkeypatch.undo()
    assert sales.get("/").status_code == 200 and len(runner.started) == 1

    async def gone(self, request, **kwargs):
        raise httpx.ConnectError("refused", request=request)

    monkeypatch.setattr(httpx.AsyncClient, "send", gone)
    assert sales.get("/", headers=HTML).status_code == 503  # this one is "not up"


# --- the local runner ------------------------------------------------------------------


@pytest.fixture
def docker_calls(monkeypatch, settings, tmp_path):
    """A DockerRunner whose `docker` commands are recorded instead of run."""
    calls = []

    def fake_run(cmd, env=None, **kwargs):
        calls.append({"cmd": cmd, "env": env})
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(runner_module.subprocess, "run", fake_run)
    ca = tmp_path / "ca.pem"
    ca.write_text("certificate")
    return DockerRunner(dataclasses.replace(settings, s3_ca_bundle=str(ca))), calls, ca


def test_a_dashboards_env_cannot_reach_the_docker_command_itself(docker_calls):
    docker, calls, _ = docker_calls
    hostile = {"PATH": "/evil/bin", "DOCKER_HOST": "tcp://elsewhere:2375", "LD_PRELOAD": "/x.so"}
    docker.start(Job("sales", "sales:1", 8501, 256, 512), "i1", {**hostile, "REGION": "EMEA"})
    for call in calls:
        assert call["cmd"][0] == "docker"
        for name, value in hostile.items():
            assert (call["env"] or {}).get(name) != value  # docker runs with its own
        assert "LD_PRELOAD" not in (call["env"] or {})
    run = calls[1]["cmd"]  # the container still gets all of it, as its own environment
    for expected in ("PATH=/evil/bin", "DOCKER_HOST=tcp://elsewhere:2375", "REGION=EMEA"):
        assert run[run.index(expected) - 1] == "--env"


def test_a_failed_start_takes_the_companion_container_down_again(docker_calls):
    docker, calls, ca = docker_calls
    ca.unlink()  # the emulator has not written its certificate yet
    with pytest.raises(FileNotFoundError):
        docker.start(Job("sales", "sales:1", 8501, 256, 512), "i1", {})
    assert calls[0]["cmd"][:2] == ["docker", "run"] and "dashyard-sales-i1-net" in calls[0]["cmd"]
    assert calls[-1]["cmd"] == [
        "docker",
        "rm",
        "--force",
        "dashyard-sales-i1",
        "dashyard-sales-i1-net",
    ]


# --- sign-in --------------------------------------------------------------------------


def test_two_tabs_signing_in_at_once_both_get_in(app, provider, admin):
    register(admin, dashboard_yaml("sales"))
    register(admin, dashboard_yaml("ops"))
    browser = Browser(app, provider)
    login = browser.on("login")
    # Both tabs are sent to the provider before either comes back.
    first = login.get("/login?app=sales&state=s1&next=/", headers=HTML).headers["location"]
    second = login.get("/login?app=ops&state=s2&next=/", headers=HTML).headers["location"]
    for url, app_name in ((first, "sales"), (second, "ops")):
        code, request = provider.authorize(url, browser.person)
        done = login.get(f"/auth/callback?code={code}&state={request['state']}", headers=HTML)
        assert done.status_code == 303, done.text
        assert done.headers["location"].startswith(f"http://{app_name}.{DOMAIN}/_dashyard/session?")
    assert not [name for name in login.cookies if "login" in name]  # both attempts tidied up


# --- forms ----------------------------------------------------------------------------


def test_a_form_that_is_not_text_is_a_validation_error_not_a_crash(on):
    ui = on("admin", groups=["admins"])
    for path in ("/register", "/deployers"):
        response = ui.post(
            path,
            content=b"yaml=\xff\xfe: [",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        assert response.status_code == 422 and "Not saved" in response.text


# --- what a deployment allows any dashboard --------------------------------------------


@pytest.fixture
def restricted(settings, storage, runner, provider, github):
    """An app that only runs images from one registry and only reads one bucket, with its
    admin API client and a way to act as a GitHub workflow."""
    limits = dataclasses.replace(
        settings, data_buckets="sales-data", image_registries="registry.test/team"
    )
    app = create_app(limits, runner)
    api = TestClient(app, base_url=f"http://admin.{DOMAIN}", follow_redirects=False)
    api.headers["Authorization"] = f"Bearer {provider.id_token(groups=['admins'])}"
    return app, api


GOOD = {"image": "registry.test/team/sales:1", "data": ["s3://sales-data/2026/"]}


def test_nobody_can_register_outside_the_allowlists(restricted, github, runner):
    app, api = restricted
    assert register(api, dashboard_yaml("sales", **GOOD)).status_code == 201

    for change in ({"image": "docker.io/evil/miner:1"}, {"data": ["s3://payroll/"]}):
        refused = register(api, dashboard_yaml("sales", **{**GOOD, **change}))  # even an admin
        assert refused.status_code == 422, refused.text
        assert "Allowed:" in refused.json()["errors"][0]
    both = register(api, dashboard_yaml("other", image="evil:1", data=["s3://payroll/"]))
    assert len(both.json()["errors"]) == 2

    # Nor a repository that is allowed to deploy this very dashboard.
    api.put("/api/deployers", content="sales:\n  - repository: my-org/sales\n")
    token = github.id_token(
        aud=f"http://admin.{DOMAIN}",
        repository="my-org/sales",
        ref="refs/heads/main",
        repository_id="1",
    )
    ci = TestClient(
        app, base_url=f"http://admin.{DOMAIN}", headers={"Authorization": f"Bearer {token}"}
    )
    assert (
        register(ci, dashboard_yaml("sales", **{**GOOD, "data": ["s3://payroll/"]})).status_code
        == 422
    )
    assert register(ci, dashboard_yaml("sales", **{**GOOD, "image": "evil:2"})).status_code == 422
    assert (
        register(
            ci, dashboard_yaml("sales", **{**GOOD, "image": "registry.test/team/sales:2"})
        ).status_code
        == 201
    )

    stored = api.get("/api/dashboards/sales").json()
    assert (stored["image"], stored["data"]) == (
        "registry.test/team/sales:2",
        ["s3://sales-data/2026/"],
    )
    assert all(
        job.data == ("s3://sales-data/2026/",) for job in runner.prepared
    )  # no role for more

    ui = TestClient(app, base_url=f"http://admin.{DOMAIN}", headers=dict(api.headers))
    form = ui.get("/register").text
    assert "registry.test/team" in form and "sales-data" in form


def test_a_dashboard_registered_before_the_allowlists_narrowed_does_not_start(
    settings, storage, runner, provider, admin, on
):
    register(admin, dashboard_yaml("sales", image="old.example/sales:1", data=["s3://anything/"]))
    limits = dataclasses.replace(
        settings, data_buckets="sales-data", image_registries="registry.test/team"
    )
    stricter = create_app(limits, runner)  # dashyard redeployed with allowlists
    sales = TestClient(
        stricter,
        base_url=f"http://sales.{DOMAIN}",
        cookies=on("sales").cookies,
        follow_redirects=False,
    )
    assert sales.get("/", headers=HTML).status_code == 503
    assert stricter.state.sweep() == [] and runner.started == []
    api = TestClient(stricter, base_url=f"http://admin.{DOMAIN}", headers=dict(admin.headers))
    error = api.get("/api/dashboards/sales").json()["error"]
    assert "no longer allowed here" in error and "'anything'" in error and "old.example" in error


def test_where_digests_are_required_a_tag_is_refused_and_the_digest_is_what_runs(
    settings, storage, runner, provider, github
):
    app = create_app(dataclasses.replace(settings, require_digests=True), runner)
    api = TestClient(app, base_url=f"http://admin.{DOMAIN}", follow_redirects=False)
    api.headers["Authorization"] = f"Bearer {provider.id_token(groups=['admins'])}"
    digest = "sha256:" + "ab" * 32

    by_tag = register(api, dashboard_yaml("sales", image="repo/sales:latest"))  # even an admin
    assert by_tag.status_code == 422 and "named by digest" in by_tag.json()["errors"][0]
    api.put("/api/deployers", content="sales:\n  - repository: my-org/sales\n")
    token = github.id_token(
        aud=f"http://admin.{DOMAIN}",
        repository="my-org/sales",
        ref="refs/heads/main",
        repository_id="1",
    )
    ci = TestClient(
        app, base_url=f"http://admin.{DOMAIN}", headers={"Authorization": f"Bearer {token}"}
    )
    assert register(ci, dashboard_yaml("sales", image="repo/sales:abc123")).status_code == 422
    assert register(ci, dashboard_yaml("sales", image=f"repo/sales@{digest}")).status_code == 201

    api.post("/api/dashboards/sales/start")
    assert runner.started[0]["job"].image == f"repo/sales@{digest}"  # passed on exactly
    ui = TestClient(app, base_url=f"http://admin.{DOMAIN}", headers=dict(api.headers))
    assert "named by digest" in ui.get("/register").text


def test_a_dashboard_registered_by_tag_stops_starting_once_digests_are_required(
    settings, storage, runner, admin, on
):
    register(admin, dashboard_yaml("sales", image="repo/sales:latest"))
    strict = create_app(dataclasses.replace(settings, require_digests=True), runner)
    sales = TestClient(
        strict,
        base_url=f"http://sales.{DOMAIN}",
        cookies=on("sales").cookies,
        follow_redirects=False,
    )
    assert sales.get("/", headers=HTML).status_code == 503 and runner.started == []
    api = TestClient(strict, base_url=f"http://admin.{DOMAIN}", headers=dict(admin.headers))
    assert "named by tag" in api.get("/api/dashboards/sales").json()["error"]
