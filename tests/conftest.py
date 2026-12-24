"""Tests run the real app against the AWS Emulator (`task test` starts it), with a fake runner."""

import base64
import hashlib
import json
import secrets
import socket
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import jwt
import pytest
import uvicorn
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

from dashyard.app import create_app
from dashyard.auth import Auth, Viewer
from dashyard.config import Settings
from dashyard.runner import RunState
from dashyard.storage import Storage

EXAMPLE = Path(__file__).parent.parent / "examples/sales/dashboard.yaml"
DOMAIN = "dash.test"
CLIENT_ID = "dashyard-web"
SECRET = "a-secret-for-tests-that-is-long-enough"
HTML = {"Accept": "text/html"}  # what makes a request "a browser asking for a page"


class FakeApp:
    """A stand-in for a dashboard container: a real HTTP server on a free local port. It
    answers every request with what it received (and sets the cookies in ``set_cookies``),
    echoes WebSocket messages, and on the message "headers" replies with the headers of the
    WebSocket handshake."""

    def __init__(self, env: dict[str, str]):
        self.env = env
        self.requests: list[dict] = []
        self.set_cookies: list[str] = []
        self.statuses: dict[str, int] = {}  # path -> the status to answer it with
        name = env["DASHYARD_NAME"]

        async def app(scope, receive, send):
            headers = {k.decode(): v.decode() for k, v in scope.get("headers", [])}
            if scope["type"] == "websocket":
                await receive()  # websocket.connect
                await send({"type": "websocket.accept"})
                while (message := await receive())["type"] == "websocket.receive":
                    text = message["text"]
                    reply = json.dumps(headers) if text == "headers" else f"{name} heard {text}"
                    await send({"type": "websocket.send", "text": reply})
            elif scope["type"] == "http":
                body = b""
                while True:
                    message = await receive()
                    body += message.get("body", b"")
                    if not message.get("more_body"):
                        break
                query = scope["query_string"].decode()
                path = scope["raw_path"].decode() + (f"?{query}" if query else "")
                seen = {
                    "method": scope["method"], "path": path, "headers": headers,
                    "body": body.decode(),
                }  # fmt: skip
                self.requests.append(seen)
                out = [(b"content-type", b"application/json")]
                out += [(b"set-cookie", c.encode()) for c in self.set_cookies]
                status = self.statuses.get(scope["path"], 200)
                await send({"type": "http.response.start", "status": status, "headers": out})
                payload = json.dumps({"app": name, **seen}).encode()
                await send({"type": "http.response.body", "body": payload})

        self.socket = socket.socket()
        self.socket.bind(("127.0.0.1", 0))
        self.socket.listen()  # from this moment: a request made before the server is up waits
        self.port = self.socket.getsockname()[1]
        config = uvicorn.Config(app, log_level="error", lifespan="off")
        self.server = uvicorn.Server(config)
        threading.Thread(target=self.server.run, args=([self.socket],), daemon=True).start()

    def close(self):
        self.server.should_exit = True


class FakeRunner:
    """Stands in for Docker: each started dashboard is a FakeApp in this process."""

    def __init__(self):
        self.started: list[dict] = []
        self.prepared: list = []
        self.forgotten: list[str] = []
        self.states: dict[str, RunState] = {}
        self.apps: dict[str, FakeApp] = {}
        self.app_ready = True
        self.fail_start: str | None = None
        self.output: dict[str, list[str]] = {}  # handle -> the lines its container wrote
        self.fail_logs: str | None = None
        self.missing_secrets: set[str] = set()

    def prepare(self, job):
        for variable, ref in job.secrets:
            if ref.split(":")[0] in self.missing_secrets:
                raise ValueError(f"secrets.{variable}: the secret '{ref}' does not exist")
        self.prepared.append(job)

    def forget(self, name):
        self.forgotten.append(name)

    def start(self, job, instance_id, env):
        if self.fail_start:
            raise RuntimeError(self.fail_start)
        self.started.append({"job": job, "instance_id": instance_id, "env": env})
        self.apps[instance_id] = FakeApp(env)
        self.states[instance_id] = RunState(True)
        return instance_id

    def poll(self, handle):
        return self.states.get(handle) or RunState(False, None, "container no longer exists", True)

    def address(self, handle, port):
        app = self.apps.get(handle)
        return f"127.0.0.1:{app.port}" if app and self.app_ready else None

    def logs(self, handle, lines=200):
        if self.fail_logs:
            raise RuntimeError(self.fail_logs)
        return "\n".join(self.output.get(handle, [])[-lines:])

    def stop(self, handle):
        self.output.pop(handle, None)  # as with Docker: its output goes when it does
        app = self.apps.pop(handle, None)
        if app:
            app.close()
        self.states.pop(handle, None)

    def app_for(self, name: str) -> FakeApp:
        """The running FakeApp of a dashboard."""
        return next(a for a in self.apps.values() if a.env["DASHYARD_NAME"] == name)


class FakeProvider:
    """A small but honest OpenID Connect provider: it publishes discovery and keys over
    HTTP, checks the PKCE verifier, and signs real RS256 ID tokens."""

    def __init__(self):
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.codes: dict[str, dict] = {}
        self.authorizations = 0  # how many times a browser was sent here
        self.workflow: dict = {}  # as GitHub: the claims of the workflow asking for a token
        provider = self

        class Handler(BaseHTTPRequestHandler):
            def _json(self, body, status=200):
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):  # noqa: N802
                if self.path == "/.well-known/openid-configuration":
                    self._json(
                        {
                            "issuer": provider.issuer,
                            "authorization_endpoint": provider.issuer + "/authorize",
                            "token_endpoint": provider.issuer + "/token",
                            "jwks_uri": provider.issuer + "/jwks",
                            "id_token_signing_alg_values_supported": ["RS256"],
                        }
                    )
                elif self.path.startswith("/actions-token"):
                    # What GitHub Actions offers a workflow: a token for the audience asked.
                    query = parse_qs(urlparse(self.path).query)
                    if self.headers.get("Authorization") != "Bearer runner-token":
                        return self._json({}, 401)
                    token = provider.id_token(aud=query["audience"][0], **provider.workflow)
                    self._json({"value": token})
                elif self.path == "/jwks":
                    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(provider.key.public_key()))
                    self._json({"keys": [{**jwk, "kid": "k1", "use": "sig", "alg": "RS256"}]})
                else:
                    self._json({}, 404)

            def do_POST(self):  # noqa: N802
                body = self.rfile.read(int(self.headers["Content-Length"])).decode()
                form = {k: v[0] for k, v in parse_qs(body).items()}
                grant = provider.codes.pop(form.get("code", ""), None)  # a code works once
                digest = hashlib.sha256(form.get("code_verifier", "").encode()).digest()
                challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
                if (
                    grant is None
                    or grant["code_challenge"] != challenge  # PKCE
                    or grant["redirect_uri"] != form.get("redirect_uri")
                    or form.get("client_id") != CLIENT_ID
                ):
                    return self._json({"error": "invalid_grant"}, 400)
                token = provider.id_token(nonce=grant["nonce"], **grant["person"])
                self._json({"id_token": token, "token_type": "Bearer"})

            def log_message(self, *args):
                pass

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.issuer = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def id_token(self, key=None, algorithm="RS256", **claims) -> str:
        now = int(time.time())
        body = {"iss": self.issuer, "aud": CLIENT_ID, "sub": "user-1", "iat": now, "exp": now + 300}
        return jwt.encode(
            body | claims, key or self.key, algorithm=algorithm, headers={"kid": "k1"}
        )

    def authorize(self, url: str, person: dict) -> tuple[str, dict]:
        """What the provider does when a browser arrives and ``person`` signs in: returns
        (code, the request it was sent)."""
        query = {k: v[0] for k, v in parse_qs(urlparse(url).query).items()}
        code = secrets.token_urlsafe(8)
        self.codes[code] = {**query, "person": person}
        self.authorizations += 1
        return code, query


class Browser:
    """One person's browser: a separate cookie jar for every host, as browsers keep for
    cookies without a Domain. ``visit`` follows redirects between dashyard's hosts and
    through the provider, where the person signs in."""

    def __init__(self, app, provider: FakeProvider, groups=("analysts",), email="ann@example.com"):
        self.app, self.provider = app, provider
        self.person = {"sub": email, "email": email, "groups": list(groups)}
        self.jars: dict[str, TestClient] = {}
        self.trail: list[str] = []  # every URL the browser was sent to

    def on(self, host: str) -> TestClient:
        if host not in self.jars:
            base = f"http://{host}.{DOMAIN}"
            self.jars[host] = TestClient(self.app, base_url=base, follow_redirects=False)
        return self.jars[host]

    def visit(self, host: str, path: str = "/"):
        url = f"http://{host}.{DOMAIN}{path}"
        for _ in range(10):
            self.trail.append(url)
            if url.startswith(self.provider.issuer):  # the provider's sign-in page
                code, request = self.provider.authorize(url, self.person)
                assert request["redirect_uri"] == f"http://login.{DOMAIN}/auth/callback"
                url = f"{request['redirect_uri']}?code={code}&state={request['state']}"
                continue
            parsed = urlparse(url)
            host = parsed.netloc.removesuffix(f".{DOMAIN}")
            target = parsed.path + (f"?{parsed.query}" if parsed.query else "")
            response = self.on(host).get(target, headers=HTML)
            if response.status_code not in (303, 307):
                return response
            location = response.headers["location"]
            url = location if "://" in location else f"http://{parsed.netloc}{location}"
        raise AssertionError(f"redirect loop: {self.trail}")


@pytest.fixture(scope="session")
def provider():
    provider = FakeProvider()
    yield provider
    provider.server.shutdown()


@pytest.fixture(scope="session")
def github():
    """Stands in for GitHub's token service (token.actions.githubusercontent.com)."""
    provider = FakeProvider()
    yield provider
    provider.server.shutdown()


@pytest.fixture
def settings(provider, github) -> Settings:
    # A bucket per test, so tests never see each other's dashboards.
    return Settings(
        mode="local",
        bucket=f"dashyard-test-{uuid.uuid4().hex[:10]}",
        domain=DOMAIN,
        oidc_issuer=provider.issuer,
        oidc_client_id=CLIENT_ID,
        session_secret=SECRET,
        github_issuer=github.issuer,
    )


@pytest.fixture
def storage(settings) -> Storage:
    storage = Storage(settings)
    try:
        storage.ensure_bucket()
    except Exception as e:  # noqa: BLE001
        pytest.exit(
            f"AWS emulator not reachable at {settings.s3_endpoint_url} ({e}). Run `task emulator`."
        )
    yield storage
    # Audit records are written in the background, so one can land while this empties the
    # bucket: empty it until it stays empty.
    for _ in range(20):
        for obj in storage.s3.list_objects_v2(Bucket=storage.bucket).get("Contents", []):
            storage.s3.delete_object(Bucket=storage.bucket, Key=obj["Key"])
        try:
            storage.s3.delete_bucket(Bucket=storage.bucket)
            break
        except storage.s3.exceptions.ClientError:
            time.sleep(0.1)


@pytest.fixture
def runner() -> FakeRunner:
    runner = FakeRunner()
    yield runner
    for app in runner.apps.values():
        app.close()


@pytest.fixture
def app(settings, storage, runner):
    app = create_app(settings, runner)
    yield app
    app.state.audit_flush()


@pytest.fixture
def on(app, settings):
    """on("sales") -> a TestClient on sales.<domain> that already holds a session there, as
    if ``groups`` had signed in (the sign-in itself is tested in test_security.py)."""

    def make(host: str, groups=("analysts",), signed_in: bool = True) -> TestClient:
        base = f"http://{host}.{DOMAIN}" if host else f"http://{DOMAIN}"
        client = TestClient(app, base_url=base, follow_redirects=False)
        if signed_in:
            viewer = Viewer("ann@example.com", "ann@example.com", tuple(groups))
            client.cookies.set("dashyard", Auth(settings, SECRET).session(viewer, host))
        return client

    return make


@pytest.fixture
def admin(on, provider) -> TestClient:
    """The API as an administrator calls it: with an ID token from the provider."""
    client = on("admin", signed_in=False)
    token = provider.id_token(sub="root", email="root@example.com", groups=["admins"])
    client.headers["Authorization"] = f"Bearer {token}"
    return client


@pytest.fixture
def browser(app, provider):
    """browser(groups=[...]) -> a Browser nobody has signed in with yet."""
    return lambda **who: Browser(app, provider, **who)


@pytest.fixture
def sales_ready(admin, on, runner):
    """The 'sales' dashboard, registered and running."""
    register(admin, dashboard_yaml("sales"))
    on("sales").get("/")
    assert on("sales").get("/").status_code == 200
    return runner.app_for("sales")


@pytest.fixture
def example_yaml() -> str:
    return EXAMPLE.read_text()


def dashboard_yaml(name: str = "sales", **changes) -> str:
    """A small valid dashboard.yaml, with fields replaced by ``changes``."""
    import yaml

    spec = {
        "name": name,
        "image": f"{name}:latest",
        "port": 8501,
        "data": [f"s3://some-data/{name}/"],
        "access": {"groups": ["analysts"]},
        **changes,
    }
    return yaml.safe_dump(spec)


def register(admin: TestClient, yaml_text: str):
    return admin.post(
        "/api/dashboards", content=yaml_text, headers={"Content-Type": "application/yaml"}
    )


def websocket(client: TestClient, path: str, origin: str | None = None):
    """Open a WebSocket on the client's host, as a page of that host would (browsers say
    which origin is opening it) unless another ``origin`` is given."""
    host = client.base_url.host
    headers = {"Origin": origin or f"http://{host}"}
    return client.websocket_connect(f"ws://{host}{path}", headers=headers)
