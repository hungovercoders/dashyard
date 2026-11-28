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

ROOT = Path(__file__).parent.parent
EXAMPLE = ROOT / "examples/sales"
DATA_URI = "s3://dashyard-demo/sales/"


def call(args, host: str, method: str, path: str, body: bytes | None = None):
    """One request to dashyard. Always connects to where it listens; the Host header says
    which part is meant (browsers resolve *.localhost themselves, Python does not)."""
    connection = http.client.HTTPConnection(args.connect, timeout=60)
    headers = {"Host": f"{host}.{args.domain}", "Accept": "application/json"}
    if body is not None:
        headers["Content-Type"] = "application/yaml"
    try:
        connection.request(method, path, body=body, headers=headers)
        response = connection.getresponse()
        return response.status, response.read()
    except OSError as e:
        sys.exit(f"cannot reach dashyard at {args.connect} ({e}). Is it running? (task up)")
    finally:
        connection.close()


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
    args = parser.parse_args()

    seed()
    status, body = call(
        args, "admin", "POST", "/api/dashboards", (EXAMPLE / "dashboard.yaml").read_bytes()
    )
    if status != 201:
        sys.exit(f"registering failed ({status}): {body.decode()}")
    dashboard = json.loads(body)
    name = dashboard["name"]
    print(f"registered dashboard '{name}' ({dashboard['image']})")

    print("opening it, which starts its container", end="", flush=True)
    deadline = time.time() + 300
    while True:
        status, body = call(args, name, "GET", "/")
        if status == 200:
            break
        if status != 503 or time.time() > deadline:
            state = json.loads(call(args, "admin", "GET", f"/api/dashboards/{name}")[1])
            sys.exit(f"\nthe dashboard did not start ({status}): {state.get('error')}")
        time.sleep(2)
        print(".", end="", flush=True)
    print(f" running\n  it answered through dashyard ({len(body):,} bytes of HTML)")
    print(f"  it is stopped once unused for {dashboard['idle_timeout_seconds']} seconds")
    print(f"\nopen {dashboard['url']}")
    print(f"admin: http://admin.{args.domain}/dashboards/{name}")


if __name__ == "__main__":
    main()
