"""Deploying from a repository: the CLI, and GitHub Actions workflows that prove which
repository they are with GitHub's own token, checked against dashyard's allowlist."""

import dataclasses
import socket
import threading
import time

import httpx
import pytest
import uvicorn
from conftest import dashboard_yaml, register

from dashyard import cli
from dashyard.app import create_app
from dashyard.contract import ContractError, parse_deployers

AUDIENCE = "http://admin.dash.test"
ALLOWLIST = """\
sales:
  - repository: my-org/sales-dashboard
    ref: refs/heads/main
ops:
  - repository: my-org/ops
"""


@pytest.fixture
def allow(admin):
    response = admin.put("/api/deployers", content=ALLOWLIST)
    assert response.status_code == 200
    return response.json()


def workflow(on, github, repository="my-org/sales-dashboard", ref="refs/heads/main", **claims):
    """The API as a GitHub Actions workflow of that repository calls it. As on GitHub, the
    token also carries the repository's permanent id (here: one per name)."""
    client = on("admin", signed_in=False)
    claims.setdefault("repository_id", str(sum(repository.encode())))
    token = github.id_token(aud=AUDIENCE, repository=repository, ref=ref, **claims)
    client.headers["Authorization"] = f"Bearer {token}"
    return client


def test_an_allowed_repository_deploys_its_dashboard(on, github, allow, admin, runner):
    ci = workflow(on, github)
    deployed = register(ci, dashboard_yaml("sales", image="repo:sales-abc123"))
    assert deployed.status_code == 201 and deployed.json()["image"] == "repo:sales-abc123"
    assert admin.get("/api/dashboards/sales").json()["image"] == "repo:sales-abc123"
    assert register(ci, dashboard_yaml("sales", image="repo:sales-def456")).status_code == 201
    # Any ref of a repository listed without one.
    other = workflow(on, github, "my-org/ops", "refs/tags/v2")
    assert register(other, dashboard_yaml("ops")).status_code == 201


def test_a_repository_can_only_deploy_the_dashboards_it_is_listed_for(on, github, allow, admin):
    register(admin, dashboard_yaml("sales", image="repo:original"))
    refusals = [
        (workflow(on, github, "my-org/ops"), "sales"),  # listed, but for another dashboard
        (workflow(on, github, "evil/sales-dashboard"), "sales"),
        (workflow(on, github, ref="refs/heads/feature"), "sales"),  # the wrong branch
        (workflow(on, github, ref="refs/pull/7/merge"), "sales"),
        (workflow(on, github), "finance"),  # a dashboard nobody is listed for
        (workflow(on, github), "ops"),
    ]
    for ci, name in refusals:
        response = register(ci, dashboard_yaml(name, image="repo:hijacked"))
        assert response.status_code == 403, (name, response.text)
        assert "is not allowed to deploy" in response.json()["detail"]
    assert admin.get("/api/dashboards/sales").json()["image"] == "repo:original"
    assert admin.get("/api/dashboards/finance").status_code == 404


def test_deploying_is_all_a_workflow_can_do(on, github, allow, admin):
    register(admin, dashboard_yaml("sales"))
    ci = workflow(on, github)
    assert ci.get("/api/dashboards").status_code == 401
    assert ci.get("/api/dashboards/sales").status_code == 401
    assert ci.delete("/api/dashboards/sales").status_code == 401
    assert ci.post("/api/dashboards/sales/stop").status_code == 401
    assert ci.put("/api/deployers", content="sales: []").status_code == 401  # nor widen its reach
    assert ci.get("/api/deployers").status_code == 401
    assert ci.get("/", headers={"Accept": "text/html"}).status_code == 303  # to sign-in
    # It is still held to the contract.
    bad = register(ci, dashboard_yaml("sales", port=0))
    assert bad.status_code == 422 and "port" in bad.json()["errors"][0]
    assert register(ci, dashboard_yaml("login")).status_code == 422


def test_only_a_token_github_issued_for_this_dashyard_counts(on, github, provider, allow, admin):
    client = on("admin", signed_in=False)
    who = {"repository": "my-org/sales-dashboard", "ref": "refs/heads/main", "repository_id": "7"}

    def deploy(token: str) -> int:
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/yaml"}
        return client.post(
            "/api/dashboards", content=dashboard_yaml("sales"), headers=headers
        ).status_code

    assert deploy(github.id_token(aud=AUDIENCE, **who)) == 201
    assert deploy(github.id_token(aud="https://admin.another-dashyard.example", **who)) == 401
    assert deploy(github.id_token(aud=AUDIENCE, exp=int(time.time()) - 5, **who)) == 401
    # Signed by someone else's key but claiming to be from GitHub.
    assert deploy(provider.id_token(iss=github.issuer, aud=AUDIENCE, **who)) == 401
    assert deploy(github.id_token(key="k" * 32, algorithm="HS256", aud=AUDIENCE, **who)) == 401
    # The sign-in provider vouching for a "repository" means nothing: it is not GitHub, and
    # this person is no administrator.
    assert deploy(provider.id_token(groups=["analysts"], **who)) == 403
    assert deploy("garbage") == 401


def test_the_allowlist_is_validated_and_kept_by_administrators(admin, on):
    bad = admin.put("/api/deployers", content="Sales:\n  - repository: not-a-repo\nops: nope\n")
    assert bad.status_code == 422 and len(bad.json()["errors"]) >= 2
    with pytest.raises(ContractError):
        parse_deployers("sales:\n  - repository: a/b\n    ref: main\n")  # a full ref, please
    assert parse_deployers("") == {}
    assert (
        on("admin", groups=["analysts"]).put("/api/deployers", content=ALLOWLIST).status_code == 403
    )

    ui = on("admin", groups=["admins"])
    assert "my-org/sales-dashboard" in ui.get("/deployers").text  # the placeholder
    saved = ui.post("/deployers", data={"yaml": ALLOWLIST})
    assert "Saved." in saved.text
    assert admin.get("/api/deployers").json()["ops"] == [
        {"repository": "my-org/ops", "ref": None, "repository_id": None}
    ]
    assert ui.post("/deployers", data={"yaml": "sales: 7"}).status_code == 422


def test_a_repository_name_that_changes_hands_cannot_deploy(on, github, allow, admin):
    """The allowlist goes by name; GitHub's token also carries the repository's permanent
    id. The first deploy pins it, so a different repository that later takes the name
    (the original was renamed or deleted) is refused."""
    original = workflow(on, github, repository_id="1001")
    assert register(original, dashboard_yaml("sales", image="repo:original")).status_code == 201
    assert register(original, dashboard_yaml("sales", image="repo:original-2")).status_code == 201

    impostor = workflow(on, github, repository_id="2002")  # same name, another repository
    refused = register(impostor, dashboard_yaml("sales", image="repo:hijacked"))
    assert refused.status_code == 403 and "not the same repository" in refused.json()["detail"]
    assert admin.get("/api/dashboards/sales").json()["image"] == "repo:original-2"
    # A token with no id at all proves nothing either.
    token = github.id_token(
        aud=AUDIENCE, repository="my-org/sales-dashboard", ref="refs/heads/main"
    )
    nameless = on("admin", signed_in=False)
    nameless.headers["Authorization"] = f"Bearer {token}"
    assert register(nameless, dashboard_yaml("sales", image="repo:hijacked")).status_code == 403

    # Saving the list again does not forget the pin; taking the entry out does, which is
    # how an administrator says "yes, the new repository is the right one".
    admin.put("/api/deployers", content=ALLOWLIST)
    assert register(impostor, dashboard_yaml("sales", image="repo:hijacked")).status_code == 403
    admin.put("/api/deployers", content="ops:\n  - repository: my-org/ops\n")
    admin.put("/api/deployers", content=ALLOWLIST)
    assert register(impostor, dashboard_yaml("sales", image="repo:moved")).status_code == 201
    assert register(original, dashboard_yaml("sales", image="repo:original-3")).status_code == 403


def test_the_allowlist_can_state_the_repository_id(on, github, admin):
    listed = "sales:\n  - repository: my-org/sales-dashboard\n    repository_id: 1001\n"
    assert admin.put("/api/deployers", content=listed).status_code == 200
    assert (
        register(workflow(on, github, repository_id="2002"), dashboard_yaml("sales")).status_code
        == 403
    )
    assert (
        register(workflow(on, github, repository_id="1001"), dashboard_yaml("sales")).status_code
        == 201
    )
    assert admin.put("/api/deployers", content=listed.replace("1001", "abc")).status_code == 422


# --- the CLI, against dashyard really listening on a port ------------------------------


@pytest.fixture
def served(settings, storage, runner, monkeypatch):
    """dashyard really listening on a local port, as http://admin.localhost:<port> (the CLI,
    like a browser, takes *.localhost to mean this machine). Returns that URL."""
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    app = create_app(dataclasses.replace(settings, domain=f"localhost:{port}"), runner)
    server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
    thread = threading.Thread(target=server.run, args=([sock],), daemon=True)
    thread.start()
    while not server.started:
        time.sleep(0.02)
    for name in (
        "DASHYARD_TOKEN",
        "ACTIONS_ID_TOKEN_REQUEST_URL",
        "ACTIONS_ID_TOKEN_REQUEST_TOKEN",
        "GITHUB_ACTIONS",
    ):
        monkeypatch.delenv(name, raising=False)
    yield f"http://admin.localhost:{port}"
    server.should_exit = True
    thread.join(5)


def api(served: str, provider) -> httpx.Client:
    """The served app's API, as an administrator."""
    port = served.rsplit(":", 1)[1]
    token = provider.id_token(groups=["admins"])
    headers = {"Host": f"admin.localhost:{port}", "Authorization": f"Bearer {token}"}
    return httpx.Client(base_url=f"http://127.0.0.1:{port}", headers=headers, trust_env=False)


def test_cli_deploys_from_a_workflow_with_githubs_token(
    served, github, provider, monkeypatch, tmp_path, capsys
):
    admin = api(served, provider)
    assert admin.put("/api/deployers", content=ALLOWLIST).status_code == 200
    file = tmp_path / "dashboard.yaml"
    file.write_text(dashboard_yaml("sales"))
    github.workflow = {
        "repository": "my-org/sales-dashboard",
        "ref": "refs/heads/main",
        "repository_id": "7",
    }
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv(
        "ACTIONS_ID_TOKEN_REQUEST_URL", f"{github.issuer}/actions-token?api-version=2"
    )
    monkeypatch.setenv("ACTIONS_ID_TOKEN_REQUEST_TOKEN", "runner-token")

    cli.main(["deploy", str(file), "--url", served, "--image", "repo:sales-abc123"])
    assert (
        "deployed 'sales' (repo:sales-abc123) using the workflow's GitHub token"
        in capsys.readouterr().out
    )
    assert admin.get("/api/dashboards/sales").json()["image"] == "repo:sales-abc123"

    github.workflow = {"repository": "someone/else", "ref": "refs/heads/main", "repository_id": "8"}
    with pytest.raises(SystemExit) as stopped:
        cli.main(["deploy", str(file), "--url", served, "--image", "repo:hijacked"])
    assert stopped.value.code == 1
    assert (
        "someone/else (at refs/heads/main) is not allowed to deploy 'sales'"
        in capsys.readouterr().err
    )
    assert admin.get("/api/dashboards/sales").json()["image"] == "repo:sales-abc123"


def test_cli_reports_every_problem_and_fails(served, provider, monkeypatch, tmp_path, capsys):
    file = tmp_path / "dashboard.yaml"
    file.write_text("name: login\nimage: x\nport: 0\n")
    monkeypatch.setenv("DASHYARD_TOKEN", provider.id_token(groups=["admins"]))
    with pytest.raises(SystemExit) as stopped:
        cli.main(["deploy", str(file), "--url", served])
    assert stopped.value.code == 1
    err = capsys.readouterr().err
    assert "reserved" in err and "port" in err and "access" in err


def test_cli_without_any_identity_says_what_to_do(served, monkeypatch, tmp_path):
    file = tmp_path / "dashboard.yaml"
    file.write_text(dashboard_yaml("sales"))
    with pytest.raises(SystemExit, match="set DASHYARD_TOKEN"):  # a provider is configured
        cli.main(["deploy", str(file), "--url", served])
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    with pytest.raises(SystemExit, match="id-token: write"):
        cli.main(["deploy", str(file), "--url", served])


def test_with_image_replaces_only_the_top_level_image():
    text = "name: a\nimage: old:1   # comment\nenv:\n  image: keep\n"
    assert cli.with_image(text, "new:2") == "name: a\nimage: new:2\nenv:\n  image: keep\n"
    assert cli.with_image("name: a\n", "new:2") == "image: new:2\nname: a\n"
