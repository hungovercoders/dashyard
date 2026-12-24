"""Two people (or two dashyards) changing the same thing at once: nobody's change is
silently lost. S3 itself checks each conditional write, so this holds between processes."""

import pytest
from conftest import DOMAIN, dashboard_yaml, register
from fastapi.testclient import TestClient

from dashyard.app import create_app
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
