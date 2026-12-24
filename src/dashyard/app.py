"""dashyard: the admin UI, the JSON API and the dashboard gateway, in one FastAPI app.

Which of them answers is decided by the Host header and nothing else:

  admin.<domain>    the admin UI, and the JSON API under /api
  login.<domain>    sign-in: the only host that talks to the OpenID Connect provider
  <name>.<domain>   the dashboard of that name: everything is forwarded to its container,
                    except paths under /_dashyard/, which dashyard answers itself

Every one of those hosts has its own session cookie, valid for that host only. A dashboard's
host hands one out when the browser arrives with a ticket from the sign-in host, which
issues it only after checking the person's groups against the dashboard's ``access.groups``.
"""

import asyncio
import importlib.metadata
import logging
import secrets
import threading
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path as FsPath
from typing import Annotated
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
from fastapi import APIRouter, Body, Depends, FastAPI, HTTPException, Path, Request, WebSocket
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from . import contract, proxy
from . import storage as storage_module
from .auth import VIEWER_HEADER, Auth, AuthError, Viewer
from .config import Settings
from .contract import ContractError, DashboardSpec, Instance
from .runner import TIMEOUT_EXIT_CODE, Job, Runner, make_runner
from .storage import Conflict, Storage

Name = Annotated[str, Path(pattern=contract.NAME)]

STARTER_YAML = """\
name: my-dashboard
image: my-dashboard:latest
port: 8501
data:
  - s3://my-bucket/my-data/
access:
  groups: [analysts]
cpu: 256
memory: 512
idle_timeout_seconds: 300
always_on: false
env: {}
"""

GATEWAY = "/_gateway"  # where the host router sends a dashboard host's requests
INTERNAL = "/_dashyard/"  # paths on a dashboard's host that dashyard answers itself
SWEEP_SECONDS = 15  # how often idle dashboards are looked for
ROUTE_CACHE_SECONDS = 15
SPEC_CACHE_SECONDS = 5
SPEC_CACHE_SIZE = 1024
# How long a dashboard may stay claimed by a process that has not launched its container
# yet, before the claim is taken to be abandoned.
CLAIM_SECONDS = 300
try:
    RELEASE = importlib.metadata.version("dashyard")
except importlib.metadata.PackageNotFoundError:  # run from a checkout that is not installed
    RELEASE = "unknown"
USAGE_EVENTS = ("session.opened", "container.started", "container.stopped")
ENDED_CACHE_SECONDS = 30  # how long "sign this person out everywhere" takes to bite
LOG_LINES = 200  # how much of a container's output the admin UI shows
LOG_BYTES = 64 * 1024  # and how much of it is kept when the container stops
RESTART_BACKOFF_SECONDS = 60  # before an always_on dashboard that failed is tried again
ALL_METHODS = ["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"]
# dashyard's cookies. Over HTTPS they carry the __Host- prefix, which browsers only accept
# for the exact host that set them: a dashboard cannot plant one for its neighbours.
COOKIES = {
    "session": "dashyard",  # on an app's host: may view this app
    "pending": "dashyard-pending",  # on an app's host: a sign-in is under way
    "sso": "dashyard-sso",  # on the sign-in host: has signed in
    "login": "dashyard-login",  # on the sign-in host: one trip to the provider and back
}
log = logging.getLogger("dashyard")


def classify(host: str, domain: str) -> tuple[str, str | None]:
    """Which part of dashyard a Host header addresses: (kind, dashboard name)."""
    host, domain = host.lower(), domain.lower()
    if host == domain:
        return "apex", None
    if not host.endswith(f".{domain}"):
        return "other", None
    label = host[: -len(domain) - 1]
    if label in ("admin", "login"):
        return label, None
    if contract.NAME_RE.fullmatch(label) and label not in contract.RESERVED_NAMES:
        return "dashboard", label
    return "other", None


def foreign(scope, headers: dict[bytes, bytes], own_origin: str) -> bool:
    """True for a request that a page on another origin is making on someone's behalf.

    Dashboards are neighbours under one domain, which browsers treat as one "site": a
    SameSite cookie does not stop a page on one dashboard from calling another with the
    viewer's cookie. So this is checked from the Origin and Sec-Fetch-* headers, which a
    page cannot forge. The one thing another origin may do is send the browser here as an
    ordinary top-level navigation (a link, a redirect).
    """

    def header(name: bytes) -> str | None:
        return headers[name].decode("latin-1") if name in headers else None

    origin, site = header(b"origin"), header(b"sec-fetch-site")
    if scope["type"] == "websocket":
        return origin != own_origin  # browsers always state the origin of a WebSocket
    elsewhere = (origin is not None and origin != own_origin) or (
        site is not None and site not in ("same-origin", "none")
    )
    navigation = (
        scope["method"] == "GET"
        and origin is None
        and header(b"sec-fetch-mode") in (None, "navigate")
        and header(b"sec-fetch-dest") in (None, "document")
    )
    return elsewhere and not navigation


class HostRouter:
    """Decides from the Host header who answers, before any route is matched.

    Requests to a dashboard's host are moved under GATEWAY/<name>, so they can only ever
    reach the gateway, whatever their path. The gateway in turn only answers requests that
    came this way. Requests made from another origin are refused here, for every host.
    """

    def __init__(self, app, domain: str, scheme: str):
        self.app, self.domain, self.scheme = app, domain, scheme

    async def __call__(self, scope, receive, send):
        if scope["type"] in ("http", "websocket"):
            headers = dict(scope["headers"])
            host = headers.get(b"host", b"").decode("latin-1")
            if foreign(scope, headers, f"{self.scheme}://{host}"):
                return await self.refuse(scope, receive, send)
            kind, name = classify(host, self.domain)
            scope = {**scope, "dashyard": {"kind": kind, "name": name, "path": scope["path"]}}
            if kind == "dashboard":
                scope["path"] = f"{GATEWAY}/{name}{scope['path']}"
        await self.app(scope, receive, send)

    @staticmethod
    async def refuse(scope, receive, send) -> None:
        if scope["type"] == "websocket":
            await receive()  # websocket.connect
            return await send({"type": "websocket.close", "code": 1008})
        body = b"refused: this request was made from another origin"
        headers = [(b"content-type", b"text/plain"), (b"content-length", str(len(body)).encode())]
        await send({"type": "http.response.start", "status": 403, "headers": headers})
        await send({"type": "http.response.body", "body": body})


def _answers(address: str, health_path: str | None = None) -> bool:
    """True if the container at the address is ready to be shown to people.

    With no health path: an HTTP server answers a request for "/", with any status. A plain
    TCP connect is not enough: Docker accepts connections on a published port even when
    nothing inside the container is listening on it yet.

    With a health path (from dashboard.yaml): that path answers 2xx or 3xx. Anything else,
    including no answer in time, means "not yet".
    """
    try:
        response = httpx.get(f"http://{address}{health_path or '/'}", timeout=2, trust_env=False)
        return health_path is None or response.status_code < 400
    except httpx.ReadTimeout:
        # Something took the connection and is thinking: a page that is slow to build is
        # still an answer. (A published port with nothing behind it fails at once instead.)
        # A health check that does not answer is not a pass, though.
        return health_path is None
    except httpx.HTTPError:
        return False


def create_app(settings: Settings | None = None, runner: Runner | None = None) -> FastAPI:
    settings = settings or Settings()
    runner = runner or make_runner(settings)
    storage = Storage(settings)
    templates = Jinja2Templates(directory=FsPath(__file__).parent / "templates")
    if not settings.is_aws:
        storage.ensure_bucket()
    storage.check_format(RELEASE)  # refuses to start on state from a newer dashyard
    auth = Auth(settings, settings.session_secret or storage.secret())
    policy = contract.Policy(
        state_bucket=settings.bucket,
        data_buckets=contract.Policy.allowlist(settings.data_buckets),
        image_registries=contract.Policy.allowlist(settings.image_registries),
        require_digest=settings.require_digests,
        secrets_prefix=settings.secrets_prefix or None,
    )
    admin_groups = [g.strip() for g in settings.admin_groups.split(",") if g.strip()]

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        async def sweeper() -> None:
            while True:
                await asyncio.sleep(SWEEP_SECONDS)
                try:
                    await run_in_threadpool(sweep)
                except Exception:  # noqa: BLE001 - keep sweeping whatever one pass hits
                    log.exception("sweep failed")

        task = asyncio.create_task(sweeper())
        yield
        task.cancel()
        await http.aclose()

    app = FastAPI(
        title="dashyard", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan
    )
    app.add_middleware(HostRouter, domain=settings.domain, scheme=settings.scheme)
    app.state.storage = storage
    # For the gateway. trust_env=False: containers are on private addresses, so never send
    # their traffic through an outbound proxy from the environment.
    http = httpx.AsyncClient(
        follow_redirects=False,
        trust_env=False,
        # A dashboard may take minutes over one request (an export, a stream that goes
        # quiet). Wait as long as the load balancer in front of dashyard would.
        timeout=httpx.Timeout(600, connect=5),
        limits=httpx.Limits(max_keepalive_connections=0),  # no pooled state between requests
    )

    def host_kind(connection: Request | WebSocket) -> str:
        return connection.scope["dashyard"]["kind"]

    def wants_page(request: Request) -> bool:
        return request.method == "GET" and "text/html" in request.headers.get("accept", "")

    def message(request: Request, status: int, title: str, detail: str, link=None):
        """A small page (or, for anything but a browser asking for a page, JSON)."""
        if not wants_page(request):
            return JSONResponse({"detail": detail}, status_code=status)
        context = {"title": title, "detail": detail, "link": link}
        return templates.TemplateResponse(request, "message.html", context, status_code=status)

    @app.exception_handler(HTTPException)
    def on_http_error(request: Request, exc: HTTPException):
        if exc.status_code == 401 and host_kind(request) == "admin" and wants_page(request):
            return sign_in(request, "admin")
        if request.scope["dashyard"]["path"].startswith("/api/"):
            return JSONResponse({"detail": exc.detail}, status_code=exc.status_code)
        return message(request, exc.status_code, str(exc.status_code), exc.detail)

    @app.get("/healthz")
    def healthz():
        return {"ok": True}  # open to anyone, so it does not say which release this is

    # --- the audit log -------------------------------------------------------------------
    # Who did what, as one small object per event in dashyard's bucket. Written from a
    # single background thread, so recording an event never slows or fails the request
    # that caused it. Never holds tokens, cookies or env values.

    scribe = ThreadPoolExecutor(max_workers=1, thread_name_prefix="audit")

    def audit(event: str, dashboard: str | None, who: str, **detail) -> None:
        record = {
            "at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
            "event": event,
            "dashboard": dashboard,
            "who": who,
            **detail,
        }

        at = time.time()

        def write() -> None:
            try:
                storage.put_audit(record)
                if dashboard and event in USAGE_EVENTS:  # counted here, never per request
                    storage.record_usage(dashboard, event, who, at)
            except Exception:  # noqa: BLE001 - losing a record must not break anything else
                log.exception("could not write audit record %s", record)

        scribe.submit(write)

    def audit_flush() -> None:
        scribe.submit(lambda: None).result()

    app.state.audit_flush = audit_flush

    def name_of(viewer: Viewer) -> str:
        return viewer.email or viewer.sub

    # --- sessions: one per host ---------------------------------------------------------
    # "app" below is the name of a dashboard, or "admin" for the admin UI. Both are entered
    # the same way; they differ only in which groups may come in.

    def cookie(kind: str) -> str:
        return ("__Host-" if settings.https else "") + COOKIES[kind]

    def set_cookie(response, kind: str, value: str, max_age: int) -> None:
        # No Domain attribute, ever: the cookie belongs to the one host that set it.
        response.set_cookie(
            cookie(kind), value, max_age=max_age, path="/", httponly=True, samesite="lax",
            secure=settings.https,
        )  # fmt: skip

    def drop_cookie(response, kind: str) -> None:
        response.delete_cookie(
            cookie(kind), path="/", httponly=True, samesite="lax", secure=settings.https
        )

    def safe_next(next_path: str) -> str:
        """Only ever redirect to a path on the same host."""
        ok = next_path.startswith("/") and not next_path.startswith("//") and "\\" not in next_path
        return next_path if ok else "/"

    def access_groups(app_name: str) -> list[str] | None:
        """The groups that may enter an app, or None if there is no such app."""
        if app_name == "admin":
            return admin_groups
        if not contract.NAME_RE.fullmatch(app_name):
            return None
        spec = cached_spec(app_name)
        return spec.access.groups if spec else None

    # "Sign this person out everywhere": the moment before which their sessions no longer
    # count, kept in the bucket and remembered here for a short while, so that checking it
    # on every request costs nothing and ending sessions takes effect within that while.
    ended: dict[str, tuple[float, float]] = {}

    def ended_before(person: str) -> float:
        now = time.time()
        known_ = ended.get(person)
        if known_ and known_[0] > now:
            return known_[1]
        if len(ended) >= SPEC_CACHE_SIZE:
            ended.clear()
        moment = storage.get_ended(person)
        ended[person] = (now + ENDED_CACHE_SECONDS, moment)
        return moment

    def end_sessions(person: str, by: str) -> None:
        """Every session this person has, on every host, stops counting."""
        moment = time.time()
        storage.put_ended(person, moment)
        ended[person] = (moment + ENDED_CACHE_SECONDS, moment)
        audit("sessions.ended", None, by, person=person)

    def still_counts(viewer: Viewer) -> bool:
        return viewer.since >= ended_before(viewer.key)

    def session_viewer(connection: Request | WebSocket, app_name: str) -> Viewer | None:
        """Who holds a session for this app on this connection, if anyone."""
        token = connection.cookies.get(cookie("session"))
        if not token:
            return None
        try:
            viewer = auth.viewer_from_session(token, app_name)
        except AuthError:
            return None  # expired, tampered with, or issued for another app
        return viewer if still_counts(viewer) else None  # or ended since

    def sign_in(request: Request, app_name: str):
        """Send a browser without a session to the sign-in host, to come back with a ticket."""
        if not wants_page(request):
            return JSONResponse({"detail": "sign in first"}, status_code=401)
        # The ticket will only be accepted from the browser that holds this value.
        state = request.cookies.get(cookie("pending")) or secrets.token_urlsafe(16)
        query = request.scope["query_string"].decode("latin-1")
        target = request.scope["dashyard"]["path"] + (f"?{query}" if query else "")
        params = urlencode({"app": app_name, "state": state, "next": target})
        response = RedirectResponse(settings.url("login", f"/login?{params}"), status_code=303)
        set_cookie(response, "pending", state, 600)
        return response

    def open_session(request: Request, app_name: str):
        """/_dashyard/session: swap a ticket from the sign-in host for this host's cookie."""
        next_path = safe_next(request.query_params.get("next", "/"))
        try:
            viewer = auth.redeem(
                request.query_params.get("ticket", ""),
                app_name,
                request.cookies.get(cookie("pending")),
            )
        except AuthError as e:
            if session_viewer(request, app_name):  # e.g. a second tab: already signed in
                return RedirectResponse(next_path, status_code=303)
            return message(request, 400, "Sign-in did not complete", str(e), ("/", "Try again"))
        audit("session.opened", app_name, name_of(viewer))
        response = RedirectResponse(next_path, status_code=303)
        remaining = max(1, int(auth.expires(viewer) - time.time()))
        set_cookie(response, "session", auth.session(viewer, app_name), remaining)
        drop_cookie(response, "pending")
        return response

    def close_session():
        """/_dashyard/logout: forget this host's session, then sign out centrally too."""
        response = RedirectResponse(settings.url("login", "/logout"), status_code=303)
        drop_cookie(response, "session")
        return response

    # --- the sign-in host ---------------------------------------------------------------

    def login_host(request: Request) -> None:
        if host_kind(request) != "login":
            raise HTTPException(404, "not found")

    login = APIRouter(dependencies=[Depends(login_host)])
    callback_url = settings.url("login", "/auth/callback")

    def attempt_cookie(provider_state: str) -> str:
        """The cookie holding one trip to the provider and back, by that trip's state."""
        tag = "".join(c for c in provider_state[:16] if c.isalnum() or c in "-_")
        return f"{cookie('login')}-{tag}"

    def grant(request: Request, viewer: Viewer, app_name: str, state: str, next_path: str):
        """Let a signed-in person into an app, if their groups allow it."""
        groups = access_groups(app_name)
        if groups is None:
            raise HTTPException(404, f"there is no dashboard called '{app_name}'")
        if not viewer.may_view(groups):
            who = name_of(viewer)
            audit("sign-in.refused", app_name, who, groups=list(viewer.groups))
            return message(
                request, 403, "Not for you, sorry",
                f"You are signed in as {who}, and '{app_name}' is not shared with any group "
                "you are in. Whoever looks after it can change that.",
                ("/logout", "Sign out"),
            )  # fmt: skip
        params = urlencode(
            {"ticket": auth.ticket(viewer, app_name, state), "next": safe_next(next_path)}
        )
        return RedirectResponse(
            settings.url(app_name, f"/_dashyard/session?{params}"), status_code=303
        )

    @login.get("/login")
    def login_page(request: Request, app: str = "", state: str = "", next: str = "/"):
        if access_groups(app) is None or not state:
            raise HTTPException(404, "there is nothing to sign in to at this address")
        try:
            known_viewer = auth.viewer_from_sso(request.cookies.get(cookie("sso")))
            # Past half its life, or ended: ask the provider again rather than vouch from
            # memory. While the person is signed in there, they do not see it happen.
            if not auth.stale(known_viewer) and still_counts(known_viewer):
                return grant(request, known_viewer, app, state, next)
        except AuthError:
            pass  # not signed in yet
        if auth.kind == "dev":  # the local stub: everyone is the dev person
            viewer = auth.dev_viewer()
            response = grant(request, viewer, app, state, next)
            set_cookie(response, "sso", auth.sso(viewer), auth.session_seconds)
            return response
        try:  # OpenID Connect: hand the browser to the provider
            url, attempt = auth.begin_login(callback_url, app=app, state=state, next=next)
        except AuthError as e:
            return message(request, 502, "Sign-in is not working", str(e))
        response = RedirectResponse(url, status_code=303)
        # One cookie per attempt, named after its state: two tabs signing in at once each
        # keep their own, instead of the second overwriting the first.
        provider_state = parse_qs(urlsplit(url).query)["state"][0]
        response.set_cookie(
            attempt_cookie(provider_state), attempt, max_age=600, path="/", httponly=True,
            samesite="lax", secure=settings.https,
        )  # fmt: skip
        return response

    @login.get("/auth/callback")
    def login_callback(
        request: Request, code: str = "", state: str = "", error: str = "",
        error_description: str = "",
    ):  # fmt: skip
        """Where the OpenID Connect provider sends the browser back to."""
        if auth.kind != "oidc":
            raise HTTPException(404, "not found")
        try:
            if error or not code:
                reason = error_description or error or "no code was returned"
                raise AuthError(f"the sign-in provider reported: {reason}")
            viewer, carry = auth.finish_login(
                request.cookies.get(attempt_cookie(state)), state, code, callback_url
            )
        except AuthError as e:
            response = message(request, 401, "Sign-in failed", str(e))
        else:
            response = grant(request, viewer, carry["app"], carry["state"], carry["next"])
            set_cookie(response, "sso", auth.sso(viewer), auth.session_seconds)
        if state:
            response.delete_cookie(
                attempt_cookie(state), path="/", httponly=True, samesite="lax",
                secure=settings.https,
            )  # fmt: skip
        return response

    @login.get("/logout")
    def logout(request: Request):
        """Forget the central sign-in, here and (where it offers a way) at the provider, and
        end the person's sessions on every dashboard."""
        try:
            leaving = auth.viewer_from_sso(request.cookies.get(cookie("sso")))
            end_sessions(leaving.key, name_of(leaving))
        except AuthError:
            pass  # nobody was signed in here
        elsewhere = auth.sign_out_url(settings.url("login", "/signed-out"))
        response = RedirectResponse(elsewhere or "/signed-out", status_code=303)
        drop_cookie(response, "sso")
        return response

    @login.get("/signed-out")
    def signed_out(request: Request):
        response = message(
            request, 200, "Signed out",
            "You are signed out, here and on every dashboard you had open.",
            (settings.url("admin"), "Sign in again"),
        )  # fmt: skip
        drop_cookie(response, "sso")
        return response

    # --- the admin host -----------------------------------------------------------------

    def admin_host(request: Request) -> None:
        if host_kind(request) != "admin":
            raise HTTPException(404, "not found")

    def admin_viewer(request: Request) -> Viewer:
        """The administrator making this request: by API token, or by the admin session."""
        admin_host(request)
        header = request.headers.get("authorization", "")
        if header.lower().startswith("bearer "):
            try:
                viewer = auth.viewer_from_bearer(header[7:])
            except AuthError as e:
                raise HTTPException(401, str(e)) from e
        else:
            viewer = session_viewer(request, "admin")
            # Opening a page with a sign-in past half its life goes round by the provider.
            if viewer is None or (wants_page(request) and auth.stale(viewer)):
                raise HTTPException(401, "sign in first")
        if not viewer.may_view(admin_groups):
            raise HTTPException(403, "you are signed in, but not as an administrator of dashyard")
        request.state.viewer = viewer
        return viewer

    admin = APIRouter(dependencies=[Depends(admin_viewer)])

    @app.get(f"{INTERNAL}session", dependencies=[Depends(admin_host)])
    def admin_session(request: Request):
        return open_session(request, "admin")

    @app.get(f"{INTERNAL}logout", dependencies=[Depends(admin_host)])
    def admin_logout():
        return close_session()

    @app.get(f"{INTERNAL}htmx.js", dependencies=[Depends(admin_host)])
    def htmx():
        """htmx 2.0.4 (0BSD licence), shipped with dashyard: the admin UI's buttons must
        not depend on reaching a CDN."""
        return FileResponse(
            FsPath(__file__).parent / "static" / "htmx.min.js",
            media_type="text/javascript",
            headers={"Cache-Control": "public, max-age=86400"},
        )

    @app.post("/dev/token", dependencies=[Depends(admin_host)])
    def dev_token():
        """Local stub: an API token for the dev person. Gone once a provider is configured."""
        if auth.kind != "dev":
            raise HTTPException(404, "not found")
        return {"token": auth.dev_token()}

    # --- dashboards: definitions ------------------------------------------------------

    specs: dict[str, tuple[float, DashboardSpec | None]] = {}  # briefly cached, for the gateway

    # The names that exist, so that a request for any other name (they come from the Host
    # header of anyone at all, signed in or not) is answered without asking S3. Kept up to
    # date by register and delete here, and re-listed at most once per sweep interval for
    # what another dashyard process may have registered.
    known = {"names": set(storage.list_names()), "listed": time.time()}

    def is_registered(name: str) -> bool:
        if name in known["names"]:
            return True
        if time.time() - known["listed"] > SWEEP_SECONDS:
            known["listed"] = time.time()  # first, so a burst of requests lists once
            known["names"] = set(storage.list_names())
        return name in known["names"]

    def cached_spec(name: str) -> DashboardSpec | None:
        now = time.time()
        cached = specs.get(name)
        if cached and cached[0] > now:
            return cached[1]
        if not is_registered(name):
            return None
        spec = storage.get_dashboard(name)
        # Names come from the Host header of anyone at all, so the cache must stay small
        # whatever is thrown at it: forget what has expired, and if that is not enough,
        # everything.
        if len(specs) >= SPEC_CACHE_SIZE:
            for stale in [k for k, v in specs.items() if v[0] <= now]:
                del specs[stale]
            if len(specs) >= SPEC_CACHE_SIZE:
                specs.clear()
        specs[name] = (now + SPEC_CACHE_SECONDS, spec)
        return spec

    app.state.specs = specs

    def get_spec(name: str) -> DashboardSpec:
        spec = storage.get_dashboard(name)
        if spec is None:
            raise HTTPException(404, f"dashboard '{name}' not found")
        return spec

    def register(text: str, by: str, version: str | None = None) -> DashboardSpec:
        """Save a dashboard.yaml. A running container is stopped so the next start uses it.

        ``version`` is given by someone who edited an existing definition (the admin form):
        the save is refused with a ContractError if the definition was changed by anyone
        else since they loaded it. A deploy gives none: it means "make it this"."""
        spec = contract.parse_dashboard(text, policy)
        if storage.get_dashboard_text(spec.name) != text:
            try:
                # In AWS: its role, limited to its data locations. And its secrets are
                # looked up by name, so that one that is not there is reported now.
                runner.prepare(job_for(spec))
            except ValueError as e:
                raise ContractError([str(e)]) from None
            existed = spec.name in known["names"]
            try:
                storage.put_dashboard(spec.name, text, version)
            except Conflict:
                raise ContractError(
                    [
                        f"'{spec.name}' was changed by someone else while you were editing "
                        "it, so your version was not saved. Theirs is on its page; open "
                        "Edit YAML again and make your change to that."
                    ]
                ) from None
            known["names"].add(spec.name)
            specs.pop(spec.name, None)
            audit(
                "dashboard.changed" if existed else "dashboard.registered", spec.name, by,
                image=spec.image, data=spec.data, groups=spec.access.groups,
                secrets=sorted(spec.secrets.values()),  # their names; dashyard has no values
            )  # fmt: skip
            stop(spec.name, held=False, why="its definition changed")
        return spec

    def delete(name: str, by: str) -> None:
        # The definition goes first, and all of it under the dashboard's lock: a visitor's
        # request that arrives meanwhile finds no dashboard, rather than starting a
        # container nothing would ever stop (see start()).
        with locks[name]:
            storage.delete_definition(name)
            known["names"].discard(name)
            specs.pop(name, None)
            audit("dashboard.removed", name, by)
            stop(name, why="the dashboard was removed")
            storage.delete_instance(name)
            runner.forget(name)

    def job_for(spec: DashboardSpec) -> Job:
        return Job(
            name=spec.name,
            image=spec.image,
            port=spec.port,
            cpu=spec.cpu,
            memory=spec.memory,
            timeout_seconds=None if spec.always_on else settings.max_run_seconds,
            data=tuple(spec.data),
            secrets=tuple(spec.secrets.items()),
        )

    # --- dashboards: the one container each -------------------------------------------
    # One instance per dashboard at a time: started when someone opens its address, reached
    # through the gateway below, stopped when unused.

    locks: dict[str, threading.RLock] = defaultdict(threading.RLock)
    routes: dict[str, tuple[float, str]] = {}  # gateway targets, briefly cached
    # Scale to zero: when each live dashboard was last used. In memory, so after a restart a
    # dashboard counts as just used.
    usage: dict[str, dict] = {}
    app.state.usage = usage

    def touch(name: str) -> dict:
        entry = usage.setdefault(name, {"sockets": 0})
        entry["last"] = time.time()
        return entry

    # More than one dashyard process may be looking after the same dashboards (two tasks
    # behind the load balancer, or the old and new one during a deploy). The lock above
    # only orders threads in this process, so every change to an instance record goes
    # through storage.change_instance: S3 refuses a write based on a stale read, and the
    # change is made again on what is really there. Each change below says what it expects
    # to find and leaves the record alone otherwise.

    def stopped(
        inst: Instance, error: str | None = None, held: bool = False, why: str = ""
    ) -> Instance:
        """Record that this container has stopped, and stop it. If another process already
        recorded that, its record (and its reason) stands."""
        marked = []

        def mark(current: Instance | None) -> Instance | None:
            marked.clear()
            if current is None or current.instance_id != inst.instance_id:
                return None  # replaced by a newer one: nothing of ours to record
            if current.status == "stopped":
                return None  # already recorded
            current.status, current.error, current.held = "stopped", error, held
            current.stopped_at = datetime.now(UTC)
            marked.append(True)
            return current

        stored = storage.change_instance(inst.name, mark)
        routes.pop(inst.name, None)
        usage.pop(inst.name, None)
        if marked:  # said once, by whoever recorded it
            audit(
                "container.stopped", inst.name, "dashyard",
                why=why or ("it failed" if error else "stopped"),
                instance=inst.instance_id,
            )  # fmt: skip
        if inst.handle:
            if marked:
                try:  # keep what it last said: locally its output goes with the container
                    storage.put_log(inst.name, runner.logs(inst.handle, LOG_LINES)[-LOG_BYTES:])
                except Exception:  # noqa: BLE001 - logs are a convenience; stopping is not
                    log.exception("could not keep the logs of %s", inst.name)
            runner.stop(inst.handle)  # harmless if someone else already has
        return stored if stored is not None else inst

    def logs_of(name: str) -> dict:
        """The recent output of a dashboard's container: the running one, or else the last
        one that stopped. For administrators only: it can contain data."""
        inst = storage.get_instance(name)
        try:
            if inst is not None and inst.status != "stopped" and inst.handle:
                return {"of": "the running container", "text": runner.logs(inst.handle, LOG_LINES)}
            return {"of": "the last container that stopped", "text": storage.get_log(name)}
        except Exception as e:  # noqa: BLE001 - say so on the page rather than fail it
            return {"of": "the container", "text": "", "problem": f"could not read the logs: {e}"}

    def refresh(inst: Instance | None) -> Instance | None:
        """Bring an instance record up to date with what its container is doing."""
        if inst is None or inst.status == "stopped":
            return inst
        if inst.handle is None:
            # Claimed by a process that has not launched it yet (see start). If that was
            # long ago the process died half-way: give the claim up so it can be started.
            age = (datetime.now(UTC) - inst.started_at).total_seconds()
            if age > CLAIM_SECONDS:
                return stopped(inst, why="its start was never finished")
            return inst
        state = runner.poll(inst.handle)
        if not state.running:
            if state.gone or state.exit_code == TIMEOUT_EXIT_CODE:
                # Nothing wrong with it: the next visit starts it again.
                gone = "its container was no longer there"
                return stopped(inst, why=gone if state.gone else "its time limit was reached")
            if state.exit_code is None:  # e.g. its image could not be pulled
                error = "the container never ran"
            else:
                error = f"the container exited (code {state.exit_code})"
            return stopped(inst, f"{error}\n{state.detail}".strip())
        if inst.name not in usage:
            touch(inst.name)  # this process has not seen it before (it restarted)
        if inst.status == "starting":
            address = inst.address or runner.address(inst.handle, inst.port)
            limit = inst.start_timeout_seconds or settings.start_timeout_seconds
            ready = bool(address and _answers(address, inst.health_path))
            if not ready and (datetime.now(UTC) - inst.started_at).total_seconds() > limit:
                if inst.health_path:
                    reason = (
                        f"{inst.health_path} on port {inst.port} did not answer with a "
                        f"success within {limit} seconds of starting; check 'health_path' "
                        "and 'port' in dashboard.yaml"
                    )
                else:
                    reason = (
                        f"nothing answered HTTP on port {inst.port} within {limit} seconds "
                        "of starting; check that 'port' in dashboard.yaml is the port the "
                        "container listens on"
                    )
                return stopped(inst, reason)
            if address != inst.address or ready:

                def advance(current: Instance | None) -> Instance | None:
                    if current is None or current.instance_id != inst.instance_id:
                        return None
                    if current.status == "stopped":
                        return None  # stopped meanwhile: that stands
                    current.address = address
                    if ready:
                        current.status = "running"
                    return current

                inst = storage.change_instance(inst.name, advance) or inst
        return inst

    def instance(name: str) -> Instance | None:
        with locks[name]:
            return refresh(storage.get_instance(name))

    def start(spec: DashboardSpec, by: str) -> Instance:
        with locks[spec.name]:
            current = refresh(storage.get_instance(spec.name))
            if current is not None and current.status != "stopped":
                return current
            if storage.get_dashboard_text(spec.name) is None:
                # Removed while this request was on its way here with the old definition.
                raise HTTPException(404, f"there is no dashboard called '{spec.name}'")
            claim = Instance(
                name=spec.name,
                status="starting",
                instance_id=contract.new_instance_id(),
                port=spec.port,
                health_path=spec.health_path,
                start_timeout_seconds=spec.start_timeout_seconds,
                started_at=datetime.now(UTC),
            )

            # First claim the dashboard in the shared record, and only then launch: of two
            # processes that both find it stopped, one's claim is refused, and it waits for
            # the other's container instead of starting a second.
            def take(found: Instance | None) -> Instance | None:
                return claim if found is None or found.status == "stopped" else None

            inst = storage.change_instance(spec.name, take)
            if inst.instance_id != claim.instance_id:
                return inst  # another process got there first: theirs is the one
            env = {
                **spec.env,
                "AWS_REGION": settings.region,
                "AWS_DEFAULT_REGION": settings.region,
                "DASHYARD_NAME": spec.name,
                # To check the X-Dashyard-Viewer header with (see docs/sign-in.md).
                "DASHYARD_VIEWER_PUBLIC_KEY": auth.viewer_public_key,
            }
            handle, failure = None, None
            try:
                # The allowlists may have been narrowed since this was registered.
                problems = contract.policy_problems(spec, policy)
                if problems:
                    raise RuntimeError("no longer allowed here. " + "; ".join(problems))
                handle = runner.start(job_for(spec), claim.instance_id, env)
            except Exception as e:  # noqa: BLE001 - any start failure is shown to the admin
                failure = f"could not start: {e}"

            def launched(found: Instance | None) -> Instance | None:
                if found is None or found.instance_id != claim.instance_id:
                    return None
                if found.status == "stopped":
                    return None  # stopped while it was being launched: that stands
                if failure:
                    found.status, found.error = "stopped", failure
                    found.stopped_at = datetime.now(UTC)
                else:
                    found.handle = handle
                return found

            inst = storage.change_instance(spec.name, launched) or claim
            ours = inst.instance_id == claim.instance_id
            if handle and not (ours and inst.handle == handle):
                runner.stop(handle)  # nobody is waiting for it any more: do not leave it running
            if failure:
                audit("container.failed-to-start", spec.name, by, error=failure)
            elif ours and inst.status != "stopped":
                touch(spec.name)
                audit("container.started", spec.name, by, instance=claim.instance_id)
            return inst

    def stop(name: str, held: bool = True, why: str = "") -> Instance | None:
        with locks[name]:
            inst = storage.get_instance(name)
            if inst is not None and inst.status != "stopped":
                inst = stopped(inst, held=held, why=why)
            return inst

    def visit(spec: DashboardSpec, by: str) -> Instance:
        """Someone opened the dashboard: start it unless it is up, or stopped with an error."""
        with locks[spec.name]:
            inst = refresh(storage.get_instance(spec.name))
            if inst is None or (inst.status == "stopped" and not inst.error):
                inst = start(spec, f"a visit by {by}")
            if inst.status != "stopped":
                touch(spec.name)
            return inst

    def sweep(now: float | None = None) -> list[str]:
        """Stop dashboards nobody has used for their idle timeout, and keep up the ones
        that are always_on or inside a keep_warm window. Returns the names it stopped."""
        now = now or time.time()
        idle = []
        listed = storage.list_dashboards()
        known["names"], known["listed"] = {s.name for s in listed}, time.time()
        for spec in listed:
            with locks[spec.name]:
                if storage.get_dashboard_text(spec.name) is None:
                    continue  # removed since it was listed
                inst = refresh(storage.get_instance(spec.name))
                live = inst is not None and inst.status != "stopped"
                used = usage.get(spec.name)
                if live and used:
                    # Note in the shared record that it is in use here. While dashyard is
                    # being replaced, two processes run side by side and only one of them
                    # sees the traffic; the other must not conclude the dashboard is idle.
                    seen = time.time() if used["sockets"] else used["last"]
                    if seen > (inst.last_used or 0) + 1:
                        current_id = inst.instance_id

                        def note(found: Instance | None, seen=seen, current_id=current_id):
                            if found is None or found.instance_id != current_id:
                                return None
                            if found.status == "stopped":
                                return None
                            found.last_used = max(found.last_used or 0, seen)
                            return found

                        inst = storage.change_instance(spec.name, note) or inst
                        live = inst.status != "stopped"
                if spec.kept_up(datetime.fromtimestamp(now, UTC)):
                    retry = inst is None or not (
                        inst.held
                        or (
                            inst.error
                            and inst.stopped_at
                            and now - inst.stopped_at.timestamp() < RESTART_BACKOFF_SECONDS
                        )
                    )
                    if not live and retry:
                        reason = "always_on" if spec.always_on else "inside a keep_warm window"
                        start(spec, f"dashyard, because it is {reason}")
                elif live and used and not used["sockets"]:
                    last = max(used["last"], inst.last_used or 0)
                    if now - last > spec.idle_timeout_seconds:
                        stopped(inst, why="nobody had used it for its idle timeout")
                        idle.append(spec.name)
        return idle

    app.state.sweep = sweep

    def view(spec: DashboardSpec, inst: Instance | None) -> dict:
        """What the API returns and the templates render for one dashboard."""
        live = inst is not None and inst.status != "stopped"
        return {
            **spec.model_dump(by_alias=True),
            "url": settings.url(spec.name),
            "kept_up": spec.kept_up(datetime.now(UTC)),
            "status": inst.status if inst else "stopped",
            "started_at": inst.started_at if live else None,
            "error": inst.error if inst else None,
        }

    def usage_of(spec: DashboardSpec) -> dict:
        """Who opened a dashboard and how long it ran, over the last 30 days."""
        audit_flush()  # what just happened is counted too
        found = contract.summarize_usage(
            storage.get_usage(spec.name), time.time(), spec.cpu, spec.memory
        )
        priced = settings.vcpu_hour_price or settings.gb_hour_price
        found["estimated_cost"] = (
            round(
                found["vcpu_hours"] * settings.vcpu_hour_price
                + found["gb_hours"] * settings.gb_hour_price,
                2,
            )
            if priced
            else None
        )
        return found

    # --- the gateway: a dashboard's own host ------------------------------------------

    def dashboard_name(connection: Request | WebSocket) -> str:
        """The dashboard this request is for. Only ever taken from the Host header."""
        route = connection.scope["dashyard"]
        if route["kind"] != "dashboard":
            raise HTTPException(404, "not found")
        return route["name"]

    def forwarded(connection: Request | WebSocket, viewer: Viewer, name: str) -> dict[str, str]:
        """Headers dashyard adds for the container, including who is looking."""
        return {
            "x-forwarded-host": connection.headers.get("host", ""),
            "x-forwarded-proto": settings.scheme,
            VIEWER_HEADER: auth.viewer_header(viewer, name),
        }

    def waiting(request: Request, spec: DashboardSpec, inst: Instance | None):
        """What a visitor gets while there is no container to forward to."""
        failed = inst is not None and inst.status == "stopped"
        headers = {} if failed else {"Retry-After": "2"}
        if wants_page(request):
            context = {"name": spec.name, "failed": failed}
            return templates.TemplateResponse(
                request, "waiting.html", context, status_code=503, headers=headers
            )
        detail = "the dashboard failed to start" if failed else "the dashboard is starting"
        return JSONResponse({"detail": detail}, status_code=503, headers=headers)

    async def target(spec: DashboardSpec, by: str) -> tuple[str | None, Instance | None]:
        """Where to forward to (starting the container if need be), or the instance to wait on."""
        cached = routes.get(spec.name)
        if cached and cached[0] > time.time():
            return cached[1], None
        inst = await run_in_threadpool(visit, spec, by)
        if inst.status != "running" or not inst.address:
            return None, inst
        routes[spec.name] = (time.time() + ROUTE_CACHE_SECONDS, inst.address)
        return inst.address, inst

    @app.api_route(GATEWAY + "/{name}/{path:path}", methods=ALL_METHODS)
    async def gateway(request: Request):
        name = dashboard_name(request)
        spec = await run_in_threadpool(cached_spec, name)
        if spec is None:
            raise HTTPException(404, f"there is no dashboard called '{name}'")
        path = request.scope["dashyard"]["path"]
        if path == f"{INTERNAL}session":
            return open_session(request, name)
        if path == f"{INTERNAL}logout":
            return close_session()
        # Nothing below this line happens without a session for this very dashboard, held
        # by someone who is (still) in one of its groups.
        viewer = session_viewer(request, name)
        # No session; or one past half its life on a page load, when going round by the
        # provider for a fresh one costs the viewer nothing. Requests a page makes itself
        # keep working until the session really ends.
        if viewer is None or (wants_page(request) and auth.stale(viewer)):
            return sign_in(request, name)
        if not viewer.may_view(spec.access.groups):
            return message(
                request, 403, "Not for you, sorry",
                f"'{name}' is no longer shared with any group you are in.",
                (f"{INTERNAL}logout", "Sign out"),
            )  # fmt: skip
        if path.startswith(INTERNAL):
            if path == f"{INTERNAL}start" and request.method == "POST":
                # "Try again" on the failure page.
                await run_in_threadpool(start, spec, f"a retry by {name_of(viewer)}")
                return RedirectResponse("/", status_code=303)
            raise HTTPException(404, "not found")
        address, inst = await target(spec, name_of(viewer))
        if address is None:
            return waiting(request, spec, inst)
        touch(name)  # in use
        try:
            return await proxy.forward_http(
                http, request, address, forwarded(request, viewer, name)
            )
        except HTTPException as e:
            if e.status_code == 504:
                raise  # it is up, just slow: say so, rather than "starting"
            routes.pop(name, None)  # look it up afresh next time
            return waiting(request, spec, None)

    @app.websocket(GATEWAY + "/{name}/{path:path}")
    async def gateway_websocket(websocket: WebSocket):
        try:
            name = dashboard_name(websocket)
            spec = await run_in_threadpool(cached_spec, name)
            viewer = session_viewer(websocket, name) if spec else None
            if viewer is None or not viewer.may_view(spec.access.groups):
                raise HTTPException(403, "no session for this dashboard")
        except HTTPException:
            await websocket.close(code=1008)  # policy violation: refused before it is opened
            return
        try:
            address, _ = await target(spec, name_of(viewer))
        except HTTPException:
            address = None  # the dashboard was removed a moment ago
        if address is None:
            await websocket.close(code=1013)  # try again later
            return
        entry = touch(name)
        entry["sockets"] += 1  # an open socket means someone has the dashboard open
        try:
            await proxy.forward_websocket(websocket, address, forwarded(websocket, viewer, name))
        finally:
            entry["sockets"] -= 1
            entry["last"] = time.time()

    # --- API --------------------------------------------------------------------------

    def invalid(what: str, e: Exception):
        errors = e.errors if isinstance(e, ContractError) else ["the body is not UTF-8 text"]
        return JSONResponse({"detail": f"invalid {what}", "errors": errors}, 422)

    def deploying_repository(request: Request) -> dict | None:
        """If the caller is a GitHub Actions workflow: its verified claims. Its token must
        have been issued for this dashyard (audience: the admin address)."""
        header = request.headers.get("authorization", "")
        if not header.lower().startswith("bearer "):
            return None
        try:
            return auth.github_claims(header[7:], settings.url("admin", ""))
        except AuthError as e:
            raise HTTPException(401, str(e)) from e

    @app.post("/api/dashboards", status_code=201, dependencies=[Depends(admin_host)])
    def api_register(request: Request, body: Annotated[bytes, Body(media_type="application/yaml")]):
        """Register or replace a dashboard. For administrators, and for a GitHub repository
        deploying a dashboard the allowlist says it may: that is all such a caller can do."""
        workflow = deploying_repository(request)
        if workflow is None:
            admin_viewer(request)
        try:
            text = body.decode()
            spec = contract.parse_dashboard(text, policy)
            if workflow is not None:
                by = f"{workflow.get('repository')} at {workflow.get('ref')}"
                try:
                    may_deploy(workflow, spec.name)
                except HTTPException as e:
                    audit("deploy.refused", spec.name, by, reason=str(e.detail))
                    raise
            else:
                by = name_of(request.state.viewer)
            spec = register(text, by)
        except (ContractError, UnicodeDecodeError) as e:
            return invalid("dashboard.yaml", e)
        return view(spec, instance(spec.name))

    def may_deploy(workflow: dict, name: str) -> None:
        """Refuse (403) unless the allowlist lets this workflow's repository deploy ``name``.

        The allowlist names repositories, and a name can change hands: a repository is
        renamed or deleted and someone else takes the name. GitHub's token also carries the
        repository's permanent id, so the first deploy from a listed repository pins that
        id (unless the entry states one), and from then on the name alone is not enough.
        """
        repository = str(workflow.get("repository", ""))
        repository_id = str(workflow.get("repository_id", ""))
        allowed = contract.parse_deployers(storage.get_deployers_text()).get(name, [])
        entry = next((d for d in allowed if d.matches(workflow)), None)
        if entry is None:
            raise HTTPException(
                403,
                f"the repository {repository} (at {workflow.get('ref')}) is not allowed to "
                f"deploy '{name}'. An administrator can allow it under Deployers in dashyard.",
            )
        if entry.repository_id is not None:
            return  # matches() has already compared it
        key = f"{name}/{entry.repository.lower()}"

        def pin(pins: dict) -> dict | None:
            # Runs again from the current pins if another deploy wrote them meanwhile, so
            # two first deploys at the same moment cannot both win.
            return {**pins, key: repository_id} if key not in pins and repository_id else None

        pinned = storage.update_deployer_pins(pin).get(key)
        if pinned != repository_id or not repository_id:
            raise HTTPException(
                403,
                f"a repository called {repository} deployed '{name}' before, but this is "
                "not the same repository (its GitHub id differs). If that is intended, "
                "an administrator can remove it under Deployers, save, and add it again.",
            )

    def save_deployers(text: str, by: str, version: str | None = None) -> dict:
        """Validate and save the allowlist. Pinned ids of entries no longer listed are
        forgotten, which is also how an administrator resets one. With ``version`` (the
        admin form) the save is refused if someone else saved the list in the meantime."""
        parsed = contract.parse_deployers(text)
        listed = {
            f"{name}/{d.repository.lower()}" for name, entries in parsed.items() for d in entries
        }
        try:
            storage.put_deployers(text, version)
        except Conflict:
            raise ContractError(
                [
                    "the list was changed by someone else while you were editing it, so "
                    "your version was not saved. Reload this page and make your change again."
                ]
            ) from None
        audit(
            "deployers.changed",
            None,
            by,
            allowed={n: [d.repository for d in e] for n, e in parsed.items()},
        )
        storage.update_deployer_pins(
            lambda pins: (
                {k: v for k, v in pins.items() if k in listed}
                if any(k not in listed for k in pins)
                else None
            )
        )
        return parsed

    @admin.post("/api/people/sign-out")
    def api_sign_out(request: Request, body: Annotated[dict, Body()]):
        """End every session of one person, on every dashboard. They can sign in again if
        the provider still lets them; this is for a lost laptop, not for removing access
        (take them out of the group at the provider for that)."""
        person = str(body.get("email", "")).strip().lower()
        if not person:
            raise HTTPException(422, 'say whose sessions to end: {"email": "..."}')
        end_sessions(person, name_of(request.state.viewer))
        return {"signed_out": person}

    @admin.get("/api/deployers")
    def api_deployers():
        return contract.parse_deployers(storage.get_deployers_text())

    @admin.put("/api/deployers")
    def api_put_deployers(
        request: Request, body: Annotated[bytes, Body(media_type="application/yaml")]
    ):
        try:
            return save_deployers(body.decode(), name_of(request.state.viewer))
        except (ContractError, UnicodeDecodeError) as e:
            return invalid("allowlist", e)

    @admin.get("/api/version")
    def api_version():
        return {"version": RELEASE, "state_format": storage_module.STATE_FORMAT}

    @admin.get("/api/dashboards")
    def api_dashboards():
        return [view(s, instance(s.name)) for s in storage.list_dashboards()]

    @admin.get("/api/dashboards/{name}")
    def api_dashboard(name: Name):
        return view(get_spec(name), instance(name))

    @admin.delete("/api/dashboards/{name}", status_code=204)
    def api_delete(request: Request, name: Name):
        get_spec(name)
        delete(name, name_of(request.state.viewer))

    @admin.get("/api/dashboards/{name}/audit")
    def api_audit(name: Name):
        """Recent events of a dashboard, newest first. Also answers for one that has been
        removed: its history outlives it."""
        audit_flush()
        return storage.list_audit(name)

    @admin.get("/api/audit")
    def api_system_audit():
        """Recent events that belong to no one dashboard (the Deployers list)."""
        audit_flush()
        return storage.list_audit("_system")

    @admin.get("/api/dashboards/{name}/usage")
    def api_usage(name: Name):
        return usage_of(get_spec(name))

    @admin.get("/api/dashboards/{name}/logs")
    def api_logs(name: Name):
        get_spec(name)
        return logs_of(name)

    @admin.post("/api/dashboards/{name}/start")
    def api_start(request: Request, name: Name):
        spec = get_spec(name)
        return view(spec, start(spec, name_of(request.state.viewer)))

    @admin.post("/api/dashboards/{name}/stop")
    def api_stop(request: Request, name: Name):
        spec = get_spec(name)
        return view(spec, stop(name, why=f"stopped by {name_of(request.state.viewer)}"))

    # --- admin UI ---------------------------------------------------------------------

    def form_field(body: bytes, name: str) -> str:
        """A field of a posted form. Bytes that are not text are shown as such, and then
        fail validation like any other mistake, rather than failing the request."""
        form = parse_qs(body.decode(errors="replace"), errors="replace")
        return form.get(name, [""])[0].replace("\r\n", "\n")

    def page(request: Request, template: str, status_code: int = 200, **context):
        context["viewer"] = request.state.viewer
        return templates.TemplateResponse(request, template, context, status_code=status_code)

    @app.get("/")
    def home(request: Request):
        if host_kind(request) in ("apex", "login"):
            return RedirectResponse(settings.url("admin"), status_code=307)
        admin_viewer(request)
        dashboards = [
            {**view(s, instance(s.name)), "usage": usage_of(s)} for s in storage.list_dashboards()
        ]
        return page(
            request, "dashboards.html", dashboards=dashboards,
            signed_out=request.query_params.get("signed_out"),
        )  # fmt: skip

    @admin.post("/people/sign-out")
    def ui_sign_out(request: Request, body: Annotated[bytes, Body()]):
        person = form_field(body, "email").strip().lower()
        if person:
            end_sessions(person, name_of(request.state.viewer))
        return RedirectResponse(f"/?{urlencode({'signed_out': person})}", status_code=303)

    @admin.get("/register", response_class=HTMLResponse)
    def ui_register_form(request: Request, dashboard: str | None = None):
        text, version = storage.read_dashboard(dashboard) if dashboard else (None, None)
        return page(
            request,
            "register.html",
            yaml_text=text or STARTER_YAML,
            editing=dashboard if text else None,
            version=version,
            policy=policy,
        )

    @admin.post("/register", response_class=HTMLResponse)
    def ui_register(request: Request, body: Annotated[bytes, Body()]):
        text, editing = form_field(body, "yaml"), form_field(body, "editing") or None
        version = form_field(body, "version") or None
        try:
            # The version only speaks for the dashboard that was opened for editing.
            named = contract.parse_dashboard(text, policy).name
            spec = register(
                text, name_of(request.state.viewer), version if named == editing else None
            )
        except ContractError as e:
            return page(
                request, "register.html", 422, yaml_text=text, errors=e.errors, policy=policy,
                editing=editing, version=version,
            )  # fmt: skip
        return RedirectResponse(f"/dashboards/{spec.name}", status_code=303)

    @admin.get("/deployers", response_class=HTMLResponse)
    def ui_deployers(request: Request):
        text, version = storage.read_deployers()
        return page(request, "deployers.html", yaml_text=text, version=version)

    @admin.post("/deployers", response_class=HTMLResponse)
    def ui_save_deployers(request: Request, body: Annotated[bytes, Body()]):
        text, version = form_field(body, "yaml"), form_field(body, "version") or None
        try:
            save_deployers(text, name_of(request.state.viewer), version)
        except ContractError as e:
            return page(
                request, "deployers.html", 422, yaml_text=text, errors=e.errors, version=version
            )
        return page(
            request, "deployers.html", yaml_text=text, saved=True,
            version=storage.read_deployers()[1],
        )  # fmt: skip

    def detail(request: Request, name: str, inst: Instance | None, template: str):
        spec = get_spec(name)
        text = storage.get_dashboard_text(name)
        return page(request, template, d=view(spec, inst), yaml_text=text)

    @admin.get("/dashboards/{name}", response_class=HTMLResponse)
    def ui_dashboard(request: Request, name: Name):
        return detail(request, name, instance(name), "dashboard.html")

    @admin.get("/dashboards/{name}/state", response_class=HTMLResponse)
    def ui_state(request: Request, name: Name):
        return detail(request, name, instance(name), "_state.html")

    @admin.get("/dashboards/{name}/activity", response_class=HTMLResponse)
    def ui_activity(request: Request, name: Name):
        audit_flush()
        return page(request, "_activity.html", name=name, events=storage.list_audit(name))

    @admin.get("/dashboards/{name}/usage", response_class=HTMLResponse)
    def ui_usage(request: Request, name: Name):
        return page(request, "_usage.html", name=name, usage=usage_of(get_spec(name)))

    @admin.get("/dashboards/{name}/logs", response_class=HTMLResponse)
    def ui_logs(request: Request, name: Name):
        get_spec(name)
        return page(request, "_logs.html", name=name, logs=logs_of(name))

    @admin.post("/dashboards/{name}/start", response_class=HTMLResponse)
    def ui_start(request: Request, name: Name):
        by = name_of(request.state.viewer)
        return detail(request, name, start(get_spec(name), by), "_state.html")

    @admin.post("/dashboards/{name}/stop", response_class=HTMLResponse)
    def ui_stop(request: Request, name: Name):
        get_spec(name)
        why = f"stopped by {name_of(request.state.viewer)}"
        return detail(request, name, stop(name, why=why), "_state.html")

    @admin.post("/dashboards/{name}/delete")
    def ui_delete(request: Request, name: Name):
        get_spec(name)
        delete(name, name_of(request.state.viewer))
        return RedirectResponse("/", status_code=303)

    app.include_router(admin)
    app.include_router(login)
    return app
