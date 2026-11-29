"""Forwards a browser's requests to a dashboard's container, HTTP and WebSocket.

The container sees what a browser would send it, minus anything of dashyard's: dashyard's
cookies and any Authorization header are removed, so a container never receives a session
it could replay. In the other direction, cookies the container tries to set for a parent
domain (which every other dashboard would then receive) are dropped.
"""

import anyio
import httpx
import websockets
from fastapi import HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import StreamingResponse
from starlette.background import BackgroundTask

# Per-connection headers that must not be copied from one hop to the next.
HOP_BY_HOP = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailers",
    "transfer-encoding", "upgrade", "content-length",
}  # fmt: skip
WEBSOCKET_HANDSHAKE = {
    "host", "sec-websocket-key", "sec-websocket-version", "sec-websocket-extensions",
    "sec-websocket-protocol", "sec-websocket-accept",
}  # fmt: skip
# dashyard states these itself; whatever the browser claimed is not passed on.
OURS = {"authorization", "x-forwarded-host", "x-forwarded-proto"}
OUR_PREFIX = "x-dashyard-"
COOKIE_PREFIXES = ("dashyard", "__Host-dashyard")  # every cookie dashyard sets starts so


def _is_ours(cookie_name: str) -> bool:
    return cookie_name.strip().startswith(COOKIE_PREFIXES)


def request_headers(headers, *, skip: set[str], extra: dict[str, str]) -> list[tuple[str, str]]:
    """What the container receives: the browser's headers without dashyard's, plus ``extra``."""
    out = []
    for name, value in headers.items():
        lower = name.lower()
        if lower in skip or lower in OURS or lower.startswith(OUR_PREFIX):
            continue
        if lower == "cookie":
            kept = [c for c in value.split(";") if not _is_ours(c.partition("=")[0])]
            if not kept:
                continue
            value = ";".join(kept).strip()
        out.append((name, value))
    return out + list(extra.items())


def keep_set_cookie(value: str, host: str) -> bool:
    """False for a cookie the container may not set: one for another (parent) domain, which
    sibling dashboards and the sign-in host would receive, or one of dashyard's own."""
    name, *attributes = value.split(";")
    if _is_ours(name.partition("=")[0]):
        return False
    for attribute in attributes:
        key, _, domain = attribute.strip().partition("=")
        if key.lower() == "domain" and domain.strip().lstrip(".").lower() != host.lower():
            return False
    return True


def _target(scheme: str, address: str, request: Request | WebSocket) -> str:
    # The path exactly as the browser sent it (not decoded and re-encoded).
    path = request.scope["raw_path"].decode("latin-1")
    query = request.scope["query_string"].decode("latin-1")
    return f"{scheme}://{address}{path}" + (f"?{query}" if query else "")


async def forward_http(
    client: httpx.AsyncClient, request: Request, address: str, extra: dict[str, str]
):
    headers = request_headers(request.headers, skip=HOP_BY_HOP, extra=extra)
    body = await request.body()
    upstream_request = client.build_request(
        request.method, _target("http", address, request), headers=headers, content=body or None
    )
    try:
        upstream = await client.send(upstream_request, stream=True)
    except httpx.TimeoutException as e:
        if isinstance(e, httpx.ConnectTimeout):
            raise HTTPException(502, "the dashboard could not be reached") from e
        # Connected, and then too slow: the container is up, so this is not "starting".
        raise HTTPException(504, "the dashboard took too long to answer") from e
    except httpx.TransportError as e:
        raise HTTPException(502, f"the dashboard did not answer ({type(e).__name__})") from e
    host = request.url.hostname or ""
    response = StreamingResponse(
        upstream.aiter_raw(),
        status_code=upstream.status_code,
        background=BackgroundTask(upstream.aclose),
    )
    # Header by header rather than as a dict: a response may set several cookies.
    response.raw_headers = [
        (k.lower().encode("latin-1"), v.encode("latin-1"))
        for k, v in upstream.headers.multi_items()
        if k.lower() not in ("connection", "keep-alive", "transfer-encoding")
        and (k.lower() != "set-cookie" or keep_set_cookie(v, host))
    ]
    return response


async def forward_websocket(browser: WebSocket, address: str, extra: dict[str, str]) -> None:
    headers = request_headers(browser.headers, skip=HOP_BY_HOP | WEBSOCKET_HANDSHAKE, extra=extra)
    # Connect to the container's address, but name the host the browser used, so the
    # container sees the same Host header on a WebSocket as on any other request.
    host, _, port = address.rpartition(":")
    try:
        upstream = await websockets.connect(
            _target("ws", browser.headers.get("host") or address, browser),
            host=host,
            port=int(port),
            subprotocols=browser.scope.get("subprotocols") or None,
            additional_headers=headers,
            max_size=None,
            open_timeout=10,
            proxy=None,  # the container is on a private address: never via an outbound proxy
        )
    except (OSError, websockets.WebSocketException, TimeoutError):
        await browser.close(code=1011)
        return
    await browser.accept(subprotocol=upstream.subprotocol)

    async def browser_to_app() -> None:
        while True:
            message = await browser.receive()
            if message["type"] == "websocket.disconnect":
                return
            data = message.get("text")
            await upstream.send(data if data is not None else message["bytes"])

    async def app_to_browser() -> None:
        async for data in upstream:
            if isinstance(data, str):
                await browser.send_text(data)
            else:
                await browser.send_bytes(data)

    # Pump both directions until either side goes away, then stop the other. A task group
    # (rather than bare asyncio tasks) keeps this well behaved when the server itself
    # cancels the handler, for example at shutdown.
    async with anyio.create_task_group() as pumps:

        async def pump(direction) -> None:
            try:
                await direction()
            except (WebSocketDisconnect, RuntimeError, websockets.ConnectionClosed, OSError):
                pass  # one side closed while we were sending to it
            pumps.cancel_scope.cancel()

        pumps.start_soon(pump, browser_to_app)
        pumps.start_soon(pump, app_to_browser)

    # Always close the connection to the container, even if we are being cancelled, but do
    # not let a slow close handshake hold things up.
    with anyio.CancelScope(shield=True), anyio.move_on_after(2):
        await upstream.close()
        try:
            await browser.close()
        except (RuntimeError, WebSocketDisconnect):
            pass  # the browser side is already closed, e.g. the tab was shut
