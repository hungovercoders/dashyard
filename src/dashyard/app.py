"""dashyard: the admin UI, the JSON API and the dashboard gateway, in one FastAPI app.

Which of them answers is decided by the Host header and nothing else:

  admin.<domain>    the admin UI, and the JSON API under /api
  <name>.<domain>   the dashboard of that name: everything is forwarded to its container,
                    except paths under /_dashyard/, which dashyard answers itself
"""

import asyncio
import logging
import threading
import time
from collections import defaultdict
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path as FsPath
from typing import Annotated
from urllib.parse import parse_qs

import httpx
from fastapi import APIRouter, Body, Depends, FastAPI, HTTPException, Path, Request, WebSocket
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from . import contract, proxy
from .config import Settings
from .contract import ContractError, DashboardSpec, Instance
from .runner import TIMEOUT_EXIT_CODE, Job, Runner, make_runner
from .storage import Storage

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
RESTART_BACKOFF_SECONDS = 60  # before an always_on dashboard that failed is tried again
ALL_METHODS = ["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"]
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


class HostRouter:
    """Decides from the Host header who answers, before any route is matched.

    Requests to a dashboard's host are moved under GATEWAY/<name>, so they can only ever
    reach the gateway, whatever their path. The gateway in turn only answers requests that
    came this way.
    """

    def __init__(self, app, domain: str):
        self.app, self.domain = app, domain

    async def __call__(self, scope, receive, send):
        if scope["type"] in ("http", "websocket"):
            host = dict(scope["headers"]).get(b"host", b"").decode("latin-1")
            kind, name = classify(host, self.domain)
            scope = {**scope, "dashyard": {"kind": kind, "name": name, "path": scope["path"]}}
            if kind == "dashboard":
                scope["path"] = f"{GATEWAY}/{name}{scope['path']}"
        await self.app(scope, receive, send)


def _answers(address: str) -> bool:
    """True if an HTTP server answers at the address, with any status.

    A plain TCP connect is not enough: Docker accepts connections on a published port even
    when nothing inside the container is listening on it yet.
    """
    try:
        httpx.get(f"http://{address}/", timeout=1.5, trust_env=False)
        return True
    except httpx.HTTPError:
        return False


def create_app(settings: Settings | None = None, runner: Runner | None = None) -> FastAPI:
    settings = settings or Settings()
    runner = runner or make_runner(settings)
    storage = Storage(settings)
    templates = Jinja2Templates(directory=FsPath(__file__).parent / "templates")
    if not settings.is_aws:
        storage.ensure_bucket()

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
    app.add_middleware(HostRouter, domain=settings.domain)
    app.state.storage = storage
    # For the gateway. trust_env=False: containers are on private addresses, so never send
    # their traffic through an outbound proxy from the environment.
    http = httpx.AsyncClient(
        follow_redirects=False,
        trust_env=False,
        timeout=httpx.Timeout(60, connect=5),
        limits=httpx.Limits(max_keepalive_connections=0),  # no pooled state between requests
    )

    def host_kind(connection: Request | WebSocket) -> str:
        return connection.scope["dashyard"]["kind"]

    def admin_host(request: Request) -> None:
        if host_kind(request) != "admin":
            raise HTTPException(404, "not found")

    admin = APIRouter(dependencies=[Depends(admin_host)])

    @app.exception_handler(HTTPException)
    def on_http_error(request: Request, exc: HTTPException):
        if host_kind(request) != "admin" or request.url.path.startswith("/api/"):
            return JSONResponse({"detail": exc.detail}, status_code=exc.status_code)
        context = {"status": exc.status_code, "detail": exc.detail}
        return templates.TemplateResponse(
            request, "error.html", context, status_code=exc.status_code
        )

    @app.get("/healthz")
    def healthz():
        return {"ok": True}

    # --- dashboards: definitions ------------------------------------------------------

    specs: dict[str, tuple[float, DashboardSpec | None]] = {}  # briefly cached, for the gateway

    def cached_spec(name: str) -> DashboardSpec | None:
        cached = specs.get(name)
        if cached and cached[0] > time.time():
            return cached[1]
        spec = storage.get_dashboard(name)
        specs[name] = (time.time() + SPEC_CACHE_SECONDS, spec)
        return spec

    def get_spec(name: str) -> DashboardSpec:
        spec = storage.get_dashboard(name)
        if spec is None:
            raise HTTPException(404, f"dashboard '{name}' not found")
        return spec

    def register(text: str) -> DashboardSpec:
        """Save a dashboard.yaml. A running container is stopped so the next start uses it."""
        spec = contract.parse_dashboard(text, state_bucket=settings.bucket)
        if storage.get_dashboard_text(spec.name) != text:
            storage.put_dashboard(spec.name, text)
            specs.pop(spec.name, None)
            stop(spec.name, held=False)
        return spec

    def delete(name: str) -> None:
        stop(name)
        storage.delete_dashboard(name)
        specs.pop(name, None)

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

    def stopped(inst: Instance, error: str | None = None, held: bool = False) -> Instance:
        inst.status, inst.error, inst.held = "stopped", error, held
        inst.stopped_at = datetime.now(UTC)
        storage.put_instance(inst)
        routes.pop(inst.name, None)
        usage.pop(inst.name, None)
        if inst.handle:
            runner.stop(inst.handle)
        return inst

    def refresh(inst: Instance | None) -> Instance | None:
        """Bring an instance record up to date with what its container is doing."""
        if inst is None or inst.status == "stopped" or inst.handle is None:
            return inst
        state = runner.poll(inst.handle)
        if not state.running:
            if state.gone or state.exit_code == TIMEOUT_EXIT_CODE:
                return stopped(inst)  # nothing wrong with it: the next visit starts it again
            error = f"the container exited (code {state.exit_code})"
            return stopped(inst, f"{error}\n{state.detail}".strip())
        if inst.name not in usage:
            touch(inst.name)  # this process has not seen it before (it restarted)
        if inst.status == "starting":
            address = inst.address or runner.address(inst.handle, inst.port)
            if address and _answers(address):
                inst.status = "running"
            elif (datetime.now(UTC) - inst.started_at).total_seconds() > (
                settings.start_timeout_seconds
            ):
                return stopped(
                    inst,
                    f"nothing answered HTTP on port {inst.port} within "
                    f"{settings.start_timeout_seconds} seconds of starting; check that 'port' "
                    "in dashboard.yaml is the port the container listens on",
                )
            if address != inst.address or inst.status == "running":
                inst.address = address
                storage.put_instance(inst)
        return inst

    def instance(name: str) -> Instance | None:
        with locks[name]:
            return refresh(storage.get_instance(name))

    def start(spec: DashboardSpec) -> Instance:
        with locks[spec.name]:
            current = refresh(storage.get_instance(spec.name))
            if current is not None and current.status != "stopped":
                return current
            inst = Instance(
                name=spec.name,
                status="starting",
                instance_id=contract.new_instance_id(),
                port=spec.port,
                started_at=datetime.now(UTC),
            )
            job = Job(
                name=spec.name,
                image=spec.image,
                port=spec.port,
                cpu=spec.cpu,
                memory=spec.memory,
                timeout_seconds=None if spec.always_on else settings.max_run_seconds,
                data=tuple(spec.data),
            )
            env = {
                **spec.env,
                "AWS_REGION": settings.region,
                "AWS_DEFAULT_REGION": settings.region,
                "DASHYARD_NAME": spec.name,
            }
            try:
                inst.handle = runner.start(job, inst.instance_id, env)
            except Exception as e:  # noqa: BLE001 - any start failure is shown to the admin
                inst.status, inst.error = "stopped", f"could not start: {e}"
                inst.stopped_at = datetime.now(UTC)
            storage.put_instance(inst)
            if inst.status != "stopped":
                touch(spec.name)
            return inst

    def stop(name: str, held: bool = True) -> Instance | None:
        with locks[name]:
            inst = storage.get_instance(name)
            if inst is not None and inst.status != "stopped":
                stopped(inst, held=held)
            return inst

    def visit(spec: DashboardSpec) -> Instance:
        """Someone opened the dashboard: start it unless it is up, or stopped with an error."""
        with locks[spec.name]:
            inst = refresh(storage.get_instance(spec.name))
            if inst is None or (inst.status == "stopped" and not inst.error):
                inst = start(spec)
            if inst.status != "stopped":
                touch(spec.name)
            return inst

    def sweep(now: float | None = None) -> list[str]:
        """Stop dashboards nobody has used for their idle timeout, and keep the always_on
        ones up. Returns the names it stopped."""
        now = now or time.time()
        idle = []
        for spec in storage.list_dashboards():
            with locks[spec.name]:
                inst = refresh(storage.get_instance(spec.name))
                live = inst is not None and inst.status != "stopped"
                used = usage.get(spec.name)
                if spec.always_on:
                    retry = inst is None or not (
                        inst.held
                        or (
                            inst.error
                            and inst.stopped_at
                            and now - inst.stopped_at.timestamp() < RESTART_BACKOFF_SECONDS
                        )
                    )
                    if not live and retry:
                        start(spec)
                elif live and used and not used["sockets"]:
                    if now - used["last"] > spec.idle_timeout_seconds:
                        stopped(inst)
                        idle.append(spec.name)
        return idle

    app.state.sweep = sweep

    def view(spec: DashboardSpec, inst: Instance | None) -> dict:
        """What the API returns and the templates render for one dashboard."""
        live = inst is not None and inst.status != "stopped"
        return {
            **spec.model_dump(),
            "url": settings.url(spec.name),
            "status": inst.status if inst else "stopped",
            "started_at": inst.started_at if live else None,
            "error": inst.error if inst else None,
        }

    # --- the gateway: a dashboard's own host ------------------------------------------

    def dashboard_name(connection: Request | WebSocket) -> str:
        """The dashboard this request is for. Only ever taken from the Host header."""
        route = connection.scope["dashyard"]
        if route["kind"] != "dashboard":
            raise HTTPException(404, "not found")
        return route["name"]

    def forwarded(connection: Request | WebSocket) -> dict[str, str]:
        """Headers dashyard adds for the container."""
        return {
            "x-forwarded-host": connection.headers.get("host", ""),
            "x-forwarded-proto": settings.scheme,
        }

    def waiting(request: Request, spec: DashboardSpec, inst: Instance | None):
        """What a visitor gets while there is no container to forward to."""
        failed = inst is not None and inst.status == "stopped"
        headers = {} if failed else {"Retry-After": "2"}
        if request.method == "GET" and "text/html" in request.headers.get("accept", ""):
            context = {"name": spec.name, "failed": failed}
            return templates.TemplateResponse(
                request, "waiting.html", context, status_code=503, headers=headers
            )
        detail = "the dashboard failed to start" if failed else "the dashboard is starting"
        return JSONResponse({"detail": detail}, status_code=503, headers=headers)

    async def target(spec: DashboardSpec) -> tuple[str | None, Instance | None]:
        """Where to forward to (starting the container if need be), or the instance to wait on."""
        cached = routes.get(spec.name)
        if cached and cached[0] > time.time():
            return cached[1], None
        inst = await run_in_threadpool(visit, spec)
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
        if path.startswith(INTERNAL):
            if path == f"{INTERNAL}start" and request.method == "POST":
                await run_in_threadpool(start, spec)  # "try again" on the failure page
                return RedirectResponse("/", status_code=303)
            raise HTTPException(404, "not found")
        address, inst = await target(spec)
        if address is None:
            return waiting(request, spec, inst)
        touch(name)  # in use
        try:
            return await proxy.forward_http(http, request, address, forwarded(request))
        except HTTPException:
            routes.pop(name, None)  # look it up afresh next time
            return waiting(request, spec, None)

    @app.websocket(GATEWAY + "/{name}/{path:path}")
    async def gateway_websocket(websocket: WebSocket):
        try:
            name = dashboard_name(websocket)
            spec = await run_in_threadpool(cached_spec, name)
            address, _ = await target(spec) if spec else (None, None)
            if address is None:
                raise HTTPException(503, "not running")
        except HTTPException:
            await websocket.close(code=1013)  # try again later
            return
        entry = touch(name)
        entry["sockets"] += 1  # an open socket means someone has the dashboard open
        try:
            await proxy.forward_websocket(websocket, address, forwarded(websocket))
        finally:
            entry["sockets"] -= 1
            entry["last"] = time.time()

    # --- API --------------------------------------------------------------------------

    @admin.post("/api/dashboards", status_code=201)
    def api_register(body: Annotated[bytes, Body(media_type="application/yaml")]):
        try:
            spec = register(body.decode())
        except (ContractError, UnicodeDecodeError) as e:
            errors = e.errors if isinstance(e, ContractError) else ["the body is not UTF-8 text"]
            return JSONResponse({"detail": "invalid dashboard.yaml", "errors": errors}, 422)
        return view(spec, instance(spec.name))

    @admin.get("/api/dashboards")
    def api_dashboards():
        return [view(s, instance(s.name)) for s in storage.list_dashboards()]

    @admin.get("/api/dashboards/{name}")
    def api_dashboard(name: Name):
        return view(get_spec(name), instance(name))

    @admin.delete("/api/dashboards/{name}", status_code=204)
    def api_delete(name: Name):
        get_spec(name)
        delete(name)

    @admin.post("/api/dashboards/{name}/start")
    def api_start(name: Name):
        spec = get_spec(name)
        return view(spec, start(spec))

    @admin.post("/api/dashboards/{name}/stop")
    def api_stop(name: Name):
        spec = get_spec(name)
        return view(spec, stop(name))

    # --- admin UI ---------------------------------------------------------------------

    def page(request: Request, template: str, status_code: int = 200, **context):
        return templates.TemplateResponse(request, template, context, status_code=status_code)

    @app.get("/")
    def home(request: Request):
        if host_kind(request) == "apex":
            return RedirectResponse(settings.url("admin"), status_code=307)
        admin_host(request)
        dashboards = [view(s, instance(s.name)) for s in storage.list_dashboards()]
        return page(request, "dashboards.html", dashboards=dashboards)

    @admin.get("/register", response_class=HTMLResponse)
    def ui_register_form(request: Request, dashboard: str | None = None):
        text = storage.get_dashboard_text(dashboard) if dashboard else None
        return page(
            request,
            "register.html",
            yaml_text=text or STARTER_YAML,
            editing=dashboard if text else None,
        )

    @admin.post("/register", response_class=HTMLResponse)
    def ui_register(request: Request, body: Annotated[bytes, Body()]):
        text = parse_qs(body.decode()).get("yaml", [""])[0].replace("\r\n", "\n")
        try:
            spec = register(text)
        except ContractError as e:
            return page(request, "register.html", 422, yaml_text=text, errors=e.errors)
        return RedirectResponse(f"/dashboards/{spec.name}", status_code=303)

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

    @admin.post("/dashboards/{name}/start", response_class=HTMLResponse)
    def ui_start(request: Request, name: Name):
        return detail(request, name, start(get_spec(name)), "_state.html")

    @admin.post("/dashboards/{name}/stop", response_class=HTMLResponse)
    def ui_stop(request: Request, name: Name):
        get_spec(name)
        return detail(request, name, stop(name), "_state.html")

    @admin.post("/dashboards/{name}/delete")
    def ui_delete(name: Name):
        get_spec(name)
        delete(name)
        return RedirectResponse("/", status_code=303)

    app.include_router(admin)
    return app
