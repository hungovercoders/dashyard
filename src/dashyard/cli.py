"""dashyard deploy: register a dashboard.yaml with a dashyard, from a laptop or a workflow.

    dashyard deploy dashboard.yaml --url https://admin.dash.example.com [--image IMAGE]

Who you are is settled without a stored secret:
  - in GitHub Actions (with `permissions: id-token: write`) the workflow's own OpenID
    Connect token is used; dashyard checks which repository may deploy which dashboard
  - otherwise DASHYARD_TOKEN, an ID token from your sign-in provider
  - against a local dashyard with no provider, the dev sign-in

This file uses only the standard library, so the GitHub Action can run it as it is.
"""

import argparse
import http.client
import json
import os
import re
import sys
import urllib.request
from pathlib import Path
from urllib.parse import quote, urlsplit


def request(url: str, method: str, path: str, token: str | None = None, body: bytes | None = None):
    """One request to dashyard's admin host. Returns (status, parsed JSON or text)."""
    parts = urlsplit(url)
    secure = parts.scheme == "https"
    # Browsers resolve *.localhost to this machine themselves; Python does not.
    host = "127.0.0.1" if (parts.hostname or "").endswith(".localhost") else parts.hostname
    port = parts.port or (443 if secure else 80)
    make = http.client.HTTPSConnection if secure else http.client.HTTPConnection
    connection = make(host, port, timeout=60)
    headers = {"Host": parts.netloc, "Content-Type": "application/yaml"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        connection.request(method, path, body=body, headers=headers)
        response = connection.getresponse()
        text = response.read().decode()
    except OSError as e:
        sys.exit(f"cannot reach dashyard at {url} ({e})")
    finally:
        connection.close()
    try:
        return response.status, json.loads(text)
    except ValueError:
        return response.status, text


def token_for(url: str) -> tuple[str, str]:
    """(token, where it came from)."""
    if os.environ.get("DASHYARD_TOKEN"):
        return os.environ["DASHYARD_TOKEN"], "DASHYARD_TOKEN"
    ask, bearer = (os.environ.get(f"ACTIONS_ID_TOKEN_REQUEST_{n}") for n in ("URL", "TOKEN"))
    if ask and bearer:
        # The audience ties the token to this dashyard: no other service will accept it.
        ask += ("&" if "?" in ask else "?") + f"audience={quote(url, safe='')}"
        call = urllib.request.Request(ask, headers={"Authorization": f"Bearer {bearer}"})  # noqa: S310
        with urllib.request.urlopen(call, timeout=30) as response:  # noqa: S310
            return json.load(response)["value"], "the workflow's GitHub token"
    if os.environ.get("GITHUB_ACTIONS"):
        sys.exit("this workflow cannot get a GitHub token: add `permissions: id-token: write`")
    status, body = request(url, "POST", "/dev/token", body=b"")
    if status == 200:
        return body["token"], "the local dev sign-in"
    sys.exit("set DASHYARD_TOKEN to an ID token from your sign-in provider")


def with_image(text: str, image: str) -> str:
    """Replace the top-level `image:` of a dashboard.yaml, leaving the rest as written."""
    changed, count = re.subn(r"(?m)^image:.*$", f"image: {image}", text, count=1)
    return changed if count else f"image: {image}\n{text}"


def deploy(args) -> None:
    url = args.url.rstrip("/")
    text = Path(args.file).read_text()
    if args.image:
        text = with_image(text, args.image)
    token, source = token_for(url)
    status, body = request(url, "POST", "/api/dashboards", token, text.encode())
    if status == 201:
        print(f"deployed '{body['name']}' ({body['image']}) using {source}")
        print(f"it is at {body['url']}")
        return
    print(f"not deployed ({status}), using {source}:", file=sys.stderr)
    problems = body.get("errors") or [body.get("detail")] if isinstance(body, dict) else [body]
    for problem in problems:
        print(f"  {problem}", file=sys.stderr)
    sys.exit(1)


def _version() -> str:
    try:
        from importlib.metadata import version

        return version("dashyard")
    except Exception:  # noqa: BLE001 - the single file copied somewhere, not installed
        return "unknown"


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="dashyard", description="Deploy dashboards to dashyard.")
    parser.add_argument("--version", action="version", version=f"dashyard {_version()}")
    commands = parser.add_subparsers(dest="command", required=True)
    command = commands.add_parser("deploy", help="register or replace a dashboard")
    command.add_argument("file", help="path to a dashboard.yaml")
    command.add_argument(
        "--url",
        default=os.environ.get("DASHYARD_URL", "http://admin.localhost:8000"),
        help="dashyard's admin address (default: $DASHYARD_URL, or the local one)",
    )
    command.add_argument("--image", help="use this image instead of the one in the file")
    command.set_defaults(run=deploy)
    args = parser.parse_args(argv)
    args.run(args)


if __name__ == "__main__":
    main()
