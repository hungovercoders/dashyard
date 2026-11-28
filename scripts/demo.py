"""End-to-end demo: seed example data, register the example dashboard, and open it.

Run `task up` in another terminal first, then `task demo`.
"""

import argparse
import http.client
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).parent.parent
EXAMPLE = ROOT / "examples/sales"
DATA_URI = "s3://dashyard-demo/sales/"


def call(args, host: str, method: str, path: str, body: bytes | None = None, headers=None):
    """One request to dashyard. Always connects to where it listens; the Host header says
    which part is meant (browsers resolve *.localhost themselves, Python does not)."""
    connection = http.client.HTTPConnection(args.connect, timeout=60)
    headers = {"Host": f"{host}.{args.domain}", **(headers or {})}
    try:
        connection.request(method, path, body=body, headers=headers)
        response = connection.getresponse()
        return response.status, response.read(), response
    except OSError as e:
        sys.exit(f"cannot reach dashyard at {args.connect} ({e}). Is it running? (task up)")
    finally:
        connection.close()


def api(args, method: str, path: str, body: bytes | None = None):
    headers = {"Authorization": f"Bearer {args.token}", "Content-Type": "application/yaml"}
    status, data, _ = call(args, "admin", method, path, body, headers)
    return status, data


class Browser:
    """Opens a dashboard the way a browser does: follows the redirects to the sign-in host
    and back, keeping each host's cookies to itself."""

    def __init__(self, args):
        self.args, self.cookies = args, {}

    def get(self, host: str, path: str):
        for _ in range(8):
            jar = self.cookies.setdefault(host, {})
            headers = {"Accept": "text/html"}
            if jar:
                headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in jar.items())
            status, body, response = call(self.args, host, "GET", path, headers=headers)
            for cookie in response.headers.get_all("Set-Cookie") or []:
                name, _, value = cookie.split(";")[0].partition("=")
                jar[name] = value
            if status not in (303, 307):
                return status, body
            location = urlsplit(response.headers["Location"])
            if location.netloc:
                host = location.netloc.removesuffix(f".{self.args.domain}")
            path = location.path + (f"?{location.query}" if location.query else "")
        sys.exit("too many redirects while signing in")


def seed() -> None:
    """Write the example Parquet into the emulator, using the example image's own pandas."""
    ca = ROOT / ".emulator/9297/ca.pem"
    copy = ROOT / ".emulator/ca-for-containers.pem"  # the original is readable by its owner only
    shutil.copyfile(ca, copy)
    copy.chmod(0o644)
    subprocess.run(
        [
            "docker", "run", "--rm", "--network", "container:dashyard-aws",
            "--volume", f"{copy}:/ca.pem:ro", "--env", "AWS_CA_BUNDLE=/ca.pem",
            "--env", "AWS_ENDPOINT_URL=https://127.0.0.1:9297", "--env", "AWS_REGION=us-east-1",
            "--env", "AWS_ACCESS_KEY_ID=dashyard", "--env", "AWS_SECRET_ACCESS_KEY=dashyard-secret",
            "--entrypoint", "python", "dashyard-example-sales:latest", "/app/seed.py", DATA_URI,
        ],
        check=True,
    )  # fmt: skip


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--connect", default=os.environ.get("DASHYARD_CONNECT", "127.0.0.1:8000"))
    parser.add_argument("--domain", default=os.environ.get("DASHYARD_DOMAIN", "localhost:8000"))
    parser.add_argument("--seed-only", action="store_true", help="only write the example data")
    args = parser.parse_args()
    if args.seed_only:
        return seed()

    args.token = os.environ.get("DASHYARD_TOKEN")
    if not args.token:
        status, body, _ = call(args, "admin", "POST", "/dev/token", headers={"Content-Length": "0"})
        if status != 200:
            sys.exit(
                "this dashyard has a sign-in provider, so the demo cannot use the local dev "
                "sign-in. Set DASHYARD_TOKEN to an ID token of an administrator."
            )
        args.token = json.loads(body)["token"]

    seed()
    status, body = api(args, "POST", "/api/dashboards", (EXAMPLE / "dashboard.yaml").read_bytes())
    if status != 201:
        sys.exit(f"registering failed ({status}): {body.decode()}")
    dashboard = json.loads(body)
    name = dashboard["name"]
    print(f"registered dashboard '{name}' ({dashboard['image']})")

    print("signing in and opening it, which starts its container", end="", flush=True)
    browser = Browser(args)
    deadline = time.time() + 300
    while True:
        status, body = browser.get(name, "/")
        if status == 200:
            break
        if status != 503 or time.time() > deadline:
            state = json.loads(api(args, "GET", f"/api/dashboards/{name}")[1])
            sys.exit(f"\nthe dashboard did not start ({status}): {state.get('error')}")
        time.sleep(2)
        print(".", end="", flush=True)
    print(f" running\n  it answered through dashyard ({len(body):,} bytes of HTML)")
    status, _, _ = call(args, name, "GET", "/")
    print(f"  without signing in, the same address answers {status}")
    print(f"  it is stopped once unused for {dashboard['idle_timeout_seconds']} seconds")
    print(f"\nopen {dashboard['url']}")
    print(f"admin: http://admin.{args.domain}/dashboards/{name}")


if __name__ == "__main__":
    main()
