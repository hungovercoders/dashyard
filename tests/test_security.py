"""Sign-in, and what keeps one dashboard (and anyone outside its groups) away from another.

Sign-in goes through FakeProvider, a real OpenID Connect provider in miniature. Browser
walks the redirects as a browser would, with a separate cookie jar per host.
"""

import dataclasses
import time
from urllib.parse import parse_qs, urlparse

import jwt
import pytest
from conftest import HTML, SECRET, dashboard_yaml, register, websocket
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from dashyard.app import create_app
from dashyard.auth import Auth, Viewer
from dashyard.config import Settings


@pytest.fixture
def sales(admin, on, runner):
    """The 'sales' dashboard, running. Returns its container (a FakeApp)."""
    register(admin, dashboard_yaml("sales"))
    on("sales").get("/")
    assert on("sales").get("/").status_code == 200
    container = runner.app_for("sales")
    container.requests.clear()
    return container


def refused(connect) -> bool:
    """True if a WebSocket is refused before it is opened."""
    try:
        with connect():
            return False
    except WebSocketDisconnect:
        return True


# --- signing in ---------------------------------------------------------------------


def test_signing_in_to_a_dashboard(browser, sales, provider):
    ann = browser(groups=["analysts"])
    page = ann.visit("sales", "/reports?year=2026")
    assert page.status_code == 200
    assert page.json()["path"] == "/reports?year=2026"  # back where she was going

    hosts = [urlparse(url).netloc for url in ann.trail]
    assert hosts == [
        "sales.dash.test",  # no session: sent to sign in
        "login.dash.test",  # not signed in: sent to the provider
        urlparse(provider.issuer).netloc,
        "login.dash.test",  # back with a code; her groups allow 'sales'
        "sales.dash.test",  # /_dashyard/session: the ticket becomes this host's cookie
        "sales.dash.test",
    ]
    assert "/_dashyard/session?ticket=" in ann.trail[4]
    # One cookie per host, none of them for the parent domain.
    assert set(ann.on("sales").cookies.keys()) == {"dashyard"}
    assert set(ann.on("login").cookies.keys()) == {"dashyard-sso"}
    for jar in (ann.on("sales"), ann.on("login")):
        for cookie in jar.cookies.jar:
            assert not cookie.domain_specified and cookie.has_nonstandard_attr("HttpOnly")
    assert ann.on("sales").get("/").status_code == 200


def test_the_provider_is_only_visited_once(browser, admin, on, sales, provider):
    register(admin, dashboard_yaml("ops"))
    ann = browser()
    ann.visit("sales")
    before = provider.authorizations
    assert ann.visit("ops").status_code == 503  # signed in already; 'ops' is starting
    assert provider.authorizations == before
    assert ann.on("ops").cookies.get("dashyard") != ann.on("sales").cookies.get("dashyard")


def test_the_session_cookie_is_host_only_and_secure_over_https(settings, runner, provider):
    https = dataclasses.replace(settings, https=True, domain="dash.example.com")
    app = create_app(https, runner)
    token = provider.id_token(groups=["admins"])
    api = TestClient(app, base_url="https://admin.dash.example.com", follow_redirects=False)
    api.headers = {"Authorization": f"Bearer {token}"}
    register(api, dashboard_yaml("sales")).raise_for_status()

    sales = TestClient(app, base_url="https://sales.dash.example.com", follow_redirects=False)
    to_login = sales.get("/", headers=HTML)
    pending = to_login.headers["set-cookie"]
    assert pending.startswith("__Host-dashyard-pending=") and "Secure" in pending
    assert "domain" not in pending.lower()
    assert to_login.headers["location"].startswith("https://login.dash.example.com/login?")

    state = parse_qs(urlparse(to_login.headers["location"]).query)["state"][0]
    viewer = Viewer("ann", "ann@example.com", ("analysts",))
    ticket = Auth(https, SECRET).ticket(viewer, "sales", state)
    done = sales.get(f"/_dashyard/session?ticket={ticket}&next=/", headers=HTML)
    session = next(c for c in done.headers.get_list("set-cookie") if "pending" not in c)
    assert session.startswith("__Host-dashyard=")
    for attribute in ("HttpOnly", "Secure", "Path=/", "SameSite=lax"):
        assert attribute in session
    assert "domain" not in session.lower()


def test_next_cannot_send_the_browser_elsewhere(browser, sales, settings, on):
    viewer = Viewer("ann", "ann@example.com", ("analysts",))
    client = on("sales", signed_in=False)
    client.cookies.set("dashyard-pending", "s1")
    for target in ("//evil.example/x", "https://evil.example/", "/\\evil.example"):
        ticket = Auth(settings, SECRET).ticket(viewer, "sales", "s1")
        client.cookies.set("dashyard-pending", "s1")
        done = client.get("/_dashyard/session", params={"ticket": ticket, "next": target})
        assert (done.status_code, done.headers["location"]) == (303, "/")


def test_signing_out(browser, sales):
    ann = browser()
    ann.visit("sales")
    out = ann.visit("sales", "/_dashyard/logout")
    assert "Signed out" in out.text
    assert "dashyard" not in ann.on("sales").cookies
    assert "dashyard-sso" not in ann.on("login").cookies


def test_signing_out_also_signs_out_at_a_provider_that_offers_it(settings, runner, monkeypatch):
    """Otherwise "sign in again" lets the person straight back in without a password."""
    from dashyard import auth as auth_module

    published = {
        "issuer": settings.oidc_issuer,
        "jwks_uri": "x",
        "jwks_client": None,
        "trust": None,
    }
    monkeypatch.setattr(
        auth_module, "discover",
        lambda issuer, ca="": {**published, "end_session_endpoint": "https://id.example.com/logout"},
    )  # fmt: skip
    for cognito, parameter in ((False, "post_logout_redirect_uri"), (True, "logout_uri")):
        app = create_app(dataclasses.replace(settings, oidc_cognito=cognito), runner)
        login = TestClient(app, base_url="http://login.dash.test", follow_redirects=False)
        login.cookies.set("dashyard-sso", "anything")
        out = login.get("/logout", headers=HTML)
        assert out.status_code == 303 and 'dashyard-sso=""' in out.headers["set-cookie"]
        where = urlparse(out.headers["location"])
        assert f"{where.scheme}://{where.netloc}{where.path}" == "https://id.example.com/logout"
        assert parse_qs(where.query) == {
            "client_id": [settings.oidc_client_id],
            parameter: ["http://login.dash.test/signed-out"],
        }
        assert "Signed out" in login.get("/signed-out", headers=HTML).text


def test_the_dev_stub_is_gone_once_a_provider_is_configured(on):
    assert on("admin").post("/dev/token").status_code == 404


def test_aws_mode_refuses_to_start_without_a_provider():
    with pytest.raises(ValueError, match="needs a sign-in provider"):
        Settings(mode="aws")


def test_the_dev_stub_signs_everyone_in_locally(settings, runner, provider):
    local = dataclasses.replace(settings, oidc_issuer="", dev_groups="analysts")
    app = create_app(local, runner)
    token = TestClient(app, base_url="http://admin.dash.test").post("/dev/token").json()["token"]
    api = TestClient(app, base_url="http://admin.dash.test", follow_redirects=False)
    api.headers = {"Authorization": f"Bearer {token}"}
    assert api.get("/api/dashboards").status_code == 403  # the dev person is no admin here

    admins = dataclasses.replace(local, dev_groups="admins,analysts")
    app = create_app(admins, runner)
    token = TestClient(app, base_url="http://admin.dash.test").post("/dev/token").json()["token"]
    api = TestClient(app, base_url="http://admin.dash.test", follow_redirects=False)
    api.headers = {"Authorization": f"Bearer {token}"}
    register(api, dashboard_yaml("sales")).raise_for_status()
    from conftest import Browser

    assert Browser(app, provider).visit("sales").status_code == 503  # straight in, no provider


# --- an unauthenticated request never reaches a container ---------------------------


def test_an_unauthenticated_request_never_reaches_a_container(on, sales):
    anonymous = on("sales", signed_in=False)
    page = anonymous.get("/reports", headers=HTML)
    assert page.status_code == 303
    assert page.headers["location"].startswith("http://login.dash.test/login?app=sales&")
    assert anonymous.get("/reports").status_code == 401  # not a page: no redirect
    assert anonymous.post("/api/query", json={}).status_code == 401
    assert anonymous.delete("/thing").status_code == 401
    assert anonymous.post("/_dashyard/start").status_code == 401
    assert refused(lambda: websocket(anonymous, "/stream"))

    for forged in ("garbage", jwt.encode({"aud": "dashyard-session:sales"}, "x" * 32, "HS256")):
        anonymous.cookies.set("dashyard", forged)
        assert anonymous.get("/").status_code == 401
        assert refused(lambda: websocket(anonymous, "/stream"))
    anonymous.headers["Authorization"] = "Bearer anything"  # tokens are for the API only
    assert anonymous.get("/").status_code == 401
    assert sales.requests == []


def test_an_unauthenticated_visit_does_not_start_a_container(admin, on, runner):
    register(admin, dashboard_yaml("sales"))
    assert on("sales", signed_in=False).get("/", headers=HTML).status_code == 303
    assert refused(lambda: websocket(on("sales", signed_in=False), "/stream"))
    assert runner.started == []


def test_an_expired_session_is_not_accepted(on, sales):
    client = on("sales")
    assert client.get("/").status_code == 200
    claims = jwt.decode(
        client.cookies["dashyard"], SECRET, ["HS256"], audience="dashyard-session:sales"
    )
    expired = jwt.encode({**claims, "exp": int(time.time()) - 60}, SECRET, "HS256")
    client.cookies.set("dashyard", expired)
    assert client.get("/").status_code == 401
    sales.requests.clear()
    no_expiry = {k: v for k, v in claims.items() if k != "exp"}
    client.cookies.set("dashyard", jwt.encode(no_expiry, SECRET, "HS256"))
    assert client.get("/").status_code == 401
    assert sales.requests == []


def test_the_admin_ui_and_api_need_an_administrator(on, provider, sales):
    anonymous = on("admin", signed_in=False)
    assert anonymous.get("/", headers=HTML).status_code == 303
    assert anonymous.get("/api/dashboards").status_code == 401
    assert anonymous.post("/api/dashboards", content=dashboard_yaml("x")).status_code == 401
    assert anonymous.post("/dashboards/sales/stop").status_code == 401

    analyst = on("admin", groups=["analysts"])  # signed in, but not an administrator
    assert analyst.get("/", headers=HTML).status_code == 403
    assert analyst.get("/api/dashboards").status_code == 403
    assert analyst.post("/dashboards/sales/delete").status_code == 403

    def api(token: str):
        return anonymous.get("/api/dashboards", headers={"Authorization": f"Bearer {token}"})

    assert api(provider.id_token(groups=["admins"])).status_code == 200
    assert api(provider.id_token(groups=["analysts"])).status_code == 403
    assert api(provider.id_token(groups=["admins"], exp=int(time.time()) - 10)).status_code == 401
    assert api(provider.id_token(groups=["admins"], aud="another-client")).status_code == 401
    # A token signed with a shared secret (here: the provider's public key) is not an ID token.
    forged = provider.id_token(key="k" * 32, algorithm="HS256", groups=["admins"])
    assert api(forged).status_code == 401
    # Nor is one of dashyard's own session tokens.
    assert api(on("admin", groups=["admins"]).cookies["dashyard"]).status_code == 401
    assert sales.requests == []


# --- a session for one dashboard is useless on another ------------------------------


def test_a_session_for_one_dashboard_is_useless_on_another(browser, admin, on, sales, runner):
    register(admin, dashboard_yaml("ops"))
    on("ops").get("/")
    on("ops").get("/")
    ops = runner.app_for("ops")
    ops.requests.clear()

    ann = browser()
    ann.visit("sales")
    stolen = ann.on("sales").cookies["dashyard"]  # say the 'sales' container got hold of it

    thief = on("ops", signed_in=False)
    thief.cookies.set("dashyard", stolen)
    assert thief.get("/").status_code == 401
    assert thief.get("/", headers=HTML).status_code == 303  # treated as not signed in
    assert thief.post("/api", json={}).status_code == 401
    assert refused(lambda: websocket(thief, "/stream"))
    assert ops.requests == []

    on_admin = on("admin", signed_in=False)
    on_admin.cookies.set("dashyard", stolen)
    assert on_admin.get("/api/dashboards").status_code == 401
    on_login = on("login", signed_in=False)  # nor does it pass as "signed in" centrally
    on_login.cookies.set("dashyard-sso", stolen)
    to_provider = on_login.get("/login?app=ops&state=s1&next=/", headers=HTML)
    assert "/authorize?" in to_provider.headers["location"]


def test_a_ticket_only_works_for_its_dashboard_and_its_browser(browser, admin, on, sales, settings):
    register(admin, dashboard_yaml("ops"))
    auth = Auth(settings, SECRET)
    viewer = Viewer("ann", "ann@example.com", ("analysts",))

    def redeem(host: str, ticket: str, pending: str | None):
        client = on(host, signed_in=False)
        if pending:
            client.cookies.set("dashyard-pending", pending)
        response = client.get(f"/_dashyard/session?ticket={ticket}&next=/", headers=HTML)
        return response.status_code, "dashyard" in client.cookies

    ticket = auth.ticket(viewer, "sales", "state-1")
    assert redeem("sales", ticket, "state-1") == (303, True)
    assert redeem("ops", ticket, "state-1") == (400, False)  # issued for another dashboard
    assert redeem("admin", ticket, "state-1") == (400, False)
    assert redeem("sales", ticket, "state-2") == (400, False)  # started in another browser
    assert redeem("sales", ticket, None) == (400, False)
    assert redeem("sales", "garbage", "state-1") == (400, False)
    # A session token is not a ticket, and a ticket is not a session.
    assert redeem("sales", auth.session(viewer, "sales"), "state-1") == (400, False)
    client = on("sales", signed_in=False)
    client.cookies.set("dashyard", ticket)
    assert client.get("/").status_code == 401
    assert sales.requests == []


# --- a person outside access.groups is refused --------------------------------------


def test_a_person_outside_the_groups_is_refused(browser, sales):
    bob = browser(groups=["marketing"], email="bob@example.com")
    page = bob.visit("sales")
    assert page.status_code == 403
    assert "bob@example.com" in page.text and "not shared with any group" in page.text
    assert urlparse(bob.trail[-1]).netloc == "login.dash.test"  # never sent back with a ticket
    assert not any("ticket=" in url for url in bob.trail)
    assert "dashyard" not in bob.on("sales").cookies
    assert bob.on("sales").get("/").status_code == 401
    assert sales.requests == []

    nobody = browser(groups=[], email="eve@example.com")
    assert nobody.visit("sales").status_code == 403
    assert sales.requests == []


def test_changing_the_groups_shuts_out_people_already_signed_in(browser, admin, on, runner):
    register(admin, dashboard_yaml("sales"))
    ann = browser(groups=["analysts"])
    ann.visit("sales")
    assert ann.visit("sales").status_code == 200

    register(admin, dashboard_yaml("sales", access={"groups": ["finance"]}))
    page = ann.on("sales").get("/", headers=HTML)
    assert page.status_code == 403 and "no longer shared" in page.text
    assert refused(lambda: websocket(ann.on("sales"), "/stream"))
    assert len(runner.started) == 1  # and her visit does not start the new container


def test_the_admin_ui_is_entered_the_same_way(browser, sales):
    ann = browser(groups=["analysts"])
    assert ann.visit("admin").status_code == 403
    root = browser(groups=["admins"], email="root@example.com")
    page = root.visit("admin")
    assert page.status_code == 200 and "root@example.com" in page.text and "sales" in page.text
    # An administrator is not automatically a viewer of every dashboard.
    assert root.visit("sales").status_code == 403


# --- what the container receives ----------------------------------------------------


def test_the_container_never_receives_the_session_or_an_authorization_header(on, sales, runner):
    client = on("sales")
    session = client.cookies["dashyard"]
    headers = {
        "Cookie": f"theme=dark; dashyard={session}; dashyard-pending=x; __Host-dashyard=y; lang=en",
        "Authorization": "Bearer some-token",
        "X-Dashyard-Viewer": "forged",
        "X-Dashyard-Anything": "forged",
        "X-Custom": "kept",
    }
    plain = on("sales", signed_in=False)
    seen = plain.get("/", headers=headers).json()["headers"]
    assert seen["cookie"] == "theme=dark; lang=en"  # the container's own cookies only
    assert "authorization" not in seen and "x-dashyard-anything" not in seen
    assert seen["x-custom"] == "kept"
    assert session not in str(seen)

    only_ours = plain.get("/", headers={"Cookie": f"dashyard={session}"}).json()["headers"]
    assert "cookie" not in only_ours

    with client.websocket_connect(
        "ws://sales.dash.test/stream",
        headers={**headers, "Origin": "http://sales.dash.test"},
    ) as ws:
        ws.send_text("headers")
        handshake = ws.receive_json()
    assert handshake["cookie"] == "theme=dark; lang=en"
    assert handshake["host"] == "sales.dash.test"  # as on its other requests
    assert "authorization" not in handshake and session not in str(handshake)
    assert handshake["x-dashyard-viewer"] != "forged"


def test_the_container_is_told_who_is_looking_in_a_header_it_can_verify(browser, sales, runner):
    ann = browser(groups=["analysts", "emea"], email="ann@example.com")
    seen = ann.visit("sales").json()["headers"]
    public_key = runner.started[0]["env"]["DASHYARD_VIEWER_PUBLIC_KEY"]
    assert public_key.startswith("-----BEGIN PUBLIC KEY-----")
    claims = jwt.decode(
        seen["x-dashyard-viewer"], public_key, algorithms=["ES256"], audience="sales",
        issuer="dashyard",
    )  # fmt: skip
    assert (claims["email"], claims["groups"]) == ("ann@example.com", ["analysts", "emea"])
    assert claims["exp"] - claims["iat"] <= 300
    with pytest.raises(jwt.InvalidAudienceError):  # a header for 'sales' is no use to 'ops'
        jwt.decode(seen["x-dashyard-viewer"], public_key, algorithms=["ES256"], audience="ops")


# --- one dashboard cannot act on another through the viewer's browser ---------------


def test_requests_from_another_origin_are_refused(on, sales):
    client = on("sales")
    for origin in ("http://ops.dash.test", "http://dash.test", "https://sales.dash.test", "null"):
        attack = {"Origin": origin}
        assert client.post("/api/delete-everything", headers=attack).status_code == 403
        assert client.put("/thing", headers=attack).status_code == 403
        assert client.delete("/thing", headers=attack).status_code == 403
        assert client.get("/data.json", headers=attack).status_code == 403  # a cross-origin read
        assert refused(lambda origin=origin: websocket(client, "/stream", origin=origin))
    # Browsers that send Sec-Fetch-Site say so even where there is no Origin header.
    for site in ("same-site", "cross-site"):
        img = {"Sec-Fetch-Site": site, "Sec-Fetch-Mode": "no-cors", "Sec-Fetch-Dest": "image"}
        assert client.get("/chart.png", headers=img).status_code == 403
        frame = {"Sec-Fetch-Site": site, "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "iframe"}
        assert client.get("/", headers=frame).status_code == 403  # no framing by neighbours
        form = {"Sec-Fetch-Site": site, "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document"}
        assert client.post("/form", headers=form).status_code == 403
    assert refused(lambda: client.websocket_connect("ws://sales.dash.test/stream"))  # no Origin
    assert sales.requests == []

    # The dashboard's own pages, and a link from somewhere else, are fine.
    own = {"Origin": "http://sales.dash.test", "Sec-Fetch-Site": "same-origin"}
    assert client.post("/api/query", headers=own).status_code == 200
    link = {
        "Sec-Fetch-Site": "cross-site",
        "Sec-Fetch-Mode": "navigate",
        "Sec-Fetch-Dest": "document",
    }
    assert client.get("/", headers=link).status_code == 200
    with websocket(client, "/stream") as ws:
        ws.send_text("hi")
        assert ws.receive_text() == "sales heard hi"


def test_a_dashboard_cannot_drive_the_admin_ui_or_api(on, sales):
    root = on("admin", groups=["admins"])
    attack = {"Origin": "http://sales.dash.test"}
    assert root.post("/dashboards/sales/stop", headers=attack).status_code == 403
    assert root.post("/dashboards/sales/delete", headers=attack).status_code == 403
    assert (
        root.post("/register", data={"yaml": dashboard_yaml("x")}, headers=attack).status_code
        == 403
    )
    assert (
        root.post("/api/dashboards", content=dashboard_yaml("x"), headers=attack).status_code == 403
    )
    assert root.get("/api/dashboards", headers=attack).status_code == 403
    assert root.get("/api/dashboards").json()[0]["status"] == "running"  # nothing happened
    own = {"Origin": "http://admin.dash.test"}
    assert root.post("/dashboards/sales/stop", headers=own).status_code == 200


def test_cookies_set_for_a_parent_domain_are_stripped(on, sales):
    sales.set_cookies = [
        "own=1; Path=/; HttpOnly",
        "parent=2; Domain=dash.test; Path=/",
        "dotted=3; Domain=.dash.test",
        "shouting=4; DOMAIN=DASH.TEST",
        "sibling=5; Path=/; domain=ops.dash.test",
        "exact=6; Domain=sales.dash.test; Path=/",
        "dashyard=fixed-session; Path=/",
        "__Host-dashyard=fixed-session; Path=/; Secure",
        "dashyard-pending=known-state; Path=/",
    ]
    response = on("sales").get("/")
    assert response.headers.get_list("set-cookie") == [
        "own=1; Path=/; HttpOnly",
        "exact=6; Domain=sales.dash.test; Path=/",
    ]
