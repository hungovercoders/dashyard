"""Tests run the real app against the AWS Emulator (`task test` starts it), with a fake runner."""

import json
import socket
import threading
import uuid
from pathlib import Path

import pytest
import uvicorn
from fastapi.testclient import TestClient

from dashyard.app import create_app
from dashyard.config import Settings
from dashyard.runner import RunState
from dashyard.storage import Storage

EXAMPLE = Path(__file__).parent.parent / "examples/sales/dashboard.yaml"
DOMAIN = "dash.test"


class FakeApp:
    """A stand-in for a dashboard container: a real HTTP server on a free local port. It
    answers every request with what it received (and sets the cookies in ``set_cookies``),
    echoes WebSocket messages, and on the message "headers" replies with the headers of the
    WebSocket handshake."""

    def __init__(self, env: dict[str, str]):
        self.env = env
        self.requests: list[dict] = []
        self.set_cookies: list[str] = []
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
                await send({"type": "http.response.start", "status": 200, "headers": out})
                payload = json.dumps({"app": name, **seen}).encode()
                await send({"type": "http.response.body", "body": payload})

        self.socket = socket.socket()
        self.socket.bind(("127.0.0.1", 0))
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
        self.states: dict[str, RunState] = {}
        self.apps: dict[str, FakeApp] = {}
        self.app_ready = True
        self.fail_start: str | None = None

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

    def stop(self, handle):
        app = self.apps.pop(handle, None)
        if app:
            app.close()
        self.states.pop(handle, None)

    def app_for(self, name: str) -> FakeApp:
        """The running FakeApp of a dashboard."""
        return next(a for a in self.apps.values() if a.env["DASHYARD_NAME"] == name)


@pytest.fixture
def settings() -> Settings:
    # A bucket per test, so tests never see each other's dashboards.
    return Settings(mode="local", bucket=f"dashyard-test-{uuid.uuid4().hex[:10]}", domain=DOMAIN)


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
    for obj in storage.s3.list_objects_v2(Bucket=storage.bucket).get("Contents", []):
        storage.s3.delete_object(Bucket=storage.bucket, Key=obj["Key"])
    storage.s3.delete_bucket(Bucket=storage.bucket)


@pytest.fixture
def runner() -> FakeRunner:
    runner = FakeRunner()
    yield runner
    for app in runner.apps.values():
        app.close()


@pytest.fixture
def app(settings, storage, runner):
    return create_app(settings, runner)


@pytest.fixture
def on(app):
    """on("sales") -> a TestClient whose requests go to sales.<domain>."""

    def make(host: str) -> TestClient:
        base = f"http://{host}.{DOMAIN}" if host else f"http://{DOMAIN}"
        return TestClient(app, base_url=base, follow_redirects=False)

    return make


@pytest.fixture
def admin(on) -> TestClient:
    return on("admin")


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


def websocket(client: TestClient, path: str, **kwargs):
    """Open a WebSocket on the client's host (the test client would use 'testserver')."""
    return client.websocket_connect(f"ws://{client.base_url.host}{path}", **kwargs)
