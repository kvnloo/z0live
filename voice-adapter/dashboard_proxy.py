#!/usr/bin/env python3
"""Tailnet-only HTTP/WebSocket proxy for the loopback Hermes dashboard."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import logging
from pathlib import Path
from aiohttp import ClientConnectionError, ClientSession, ClientTimeout, TCPConnector, WSMsgType, WSServerHandshakeError, web

from voice_slots import Slots

LOG = logging.getLogger("dashboard_proxy")

VOICE_PATHS = {
    "/api/audio/voice-live/status",
    "/api/audio/voice-live/session",
    "/api/audio/voice-live/diagnostics",
}
VOICE_SLOTS = web.AppKey("voice_slots", Slots)

# HERMES_DASHBOARD_UPSTREAM: where the real dashboard listens. The desktop host binds it to loopback; the Studio
# binds it to its tailnet address, so this proxy sits on another port there.
UPSTREAM_HOST = os.environ.get("HERMES_DASHBOARD_UPSTREAM", "127.0.0.1:9119")
UPSTREAM_HTTP = f"http://{UPSTREAM_HOST}"
UPSTREAM_WS = f"ws://{UPSTREAM_HOST}"
_DEFAULT_UPSTREAM_HOST = UPSTREAM_HOST
_DEFAULT_UPSTREAM_HTTP = UPSTREAM_HTTP
# HERMES_PROXY_FORWARDED_PROTO: the scheme the app really uses. The dashboard trusts loopback proxies and
# marks session cookies Secure when this says https; an http:// client (the Studio front door) then never
# returns them and every /api/auth/ws-ticket fails with no_cookie. The desktop host sits behind tailscale serve TLS.
FORWARDED_PROTO = os.environ.get("HERMES_PROXY_FORWARDED_PROTO", "https")
# Blue/green dashboard slots: the deployer flips `route.json` ({"active": 9119|9120}) atomically and this proxy
# re-reads it per request (mtime-cached), so an upgrade boots the standby slot, flips, and never drops a request.
# Missing, corrupt or out-of-range route => the static upstream above (fail-safe, never a 5xx from the proxy itself).
DASHBOARD_PORTS = (9119, 9120)
DASHBOARD_SLOTS_DIR = Path(os.environ.get("Z0LIVE_DASHBOARD_SLOTS", str(Path.home() / ".local/share/z0live/dashboard-slots")))


class DashboardRoute:
    def __init__(self, directory: Path = DASHBOARD_SLOTS_DIR, fallback: str | None = None):
        self.path = Path(directory) / "route.json"
        self.fallback = fallback
        self._stamp = None

    def _default(self) -> str:
        return self.fallback or UPSTREAM_HOST

    def host(self) -> str:
        try:
            stat = self.path.stat()
            stamp = (stat.st_mtime_ns, stat.st_ino, stat.st_size)
            if stamp != self._stamp:
                active = json.loads(self.path.read_text())["active"]
                if type(active) is not int or active not in DASHBOARD_PORTS:
                    raise ValueError("invalid dashboard route")
                self._host, self._stamp = f"127.0.0.1:{active}", stamp
            return self._host
        except (OSError, ValueError, KeyError, TypeError):
            self._stamp = None
            return self._default()


DASHBOARD_ROUTE = web.AppKey("dashboard_route", DashboardRoute)

HOP_HEADERS = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
}


def upstream_headers(request: web.Request, host: str | None = None) -> dict[str, str]:
    host = host or UPSTREAM_HOST
    headers = {
        key: value
        for key, value in request.headers.items()
        if key.lower() not in HOP_HEADERS
        and key.lower() not in {"host", "origin", "content-length"}
    }
    headers["Host"] = host
    headers["Origin"] = f"http://{host}"
    headers["X-Forwarded-Host"] = request.host
    headers["X-Forwarded-Proto"] = FORWARDED_PROTO
    return headers


def dashboard_host(request: web.Request) -> str:
    route = request.app.get(DASHBOARD_ROUTE)
    if route is not None:
        return route.host()
    if UPSTREAM_HOST != _DEFAULT_UPSTREAM_HOST:
        return UPSTREAM_HOST
    if UPSTREAM_HTTP != _DEFAULT_UPSTREAM_HTTP:
        return UPSTREAM_HTTP.split("://", 1)[-1].rstrip("/")
    return UPSTREAM_HOST


async def websocket_proxy(request: web.Request) -> web.StreamResponse:
    protocols = tuple(
        value.strip()
        for value in request.headers.get("Sec-WebSocket-Protocol", "").split(",")
        if value.strip()
    )
    host = dashboard_host(request)
    headers = {
        key: value for key, value in upstream_headers(request, host).items()
        if not key.lower().startswith("sec-websocket-")
    }
    upstream_url = f"ws://{host}{request.rel_url}"
    session: ClientSession = request.app["client"]
    try:
        async with asyncio.timeout(HEADER_TIMEOUT):
            upstream = await session.ws_connect(
                upstream_url, headers=headers, protocols=protocols,
                autoping=True, heartbeat=30,
            )
    except WSServerHandshakeError as exc:
        return web.Response(status=exc.status, text="WebSocket upstream rejected the connection")
    except TimeoutError:
        LOG.warning("websocket upstream %s timed out after %ss", request.path, HEADER_TIMEOUT)
        return web.Response(status=504, text="WebSocket upstream timed out")
    except (ClientConnectionError, OSError) as exc:
        LOG.warning("websocket upstream %s unreachable: %s", request.path, exc)
        return web.Response(status=502, text="WebSocket upstream unavailable")
    async with upstream:
        downstream = web.WebSocketResponse(
            protocols=(upstream.protocol,) if upstream.protocol else (),
            autoping=True, heartbeat=30,
        )
        await downstream.prepare(request)
        async def downstream_to_upstream() -> None:
            async for message in downstream:
                if message.type == WSMsgType.TEXT:
                    await upstream.send_str(message.data)
                elif message.type == WSMsgType.BINARY:
                    await upstream.send_bytes(message.data)
                elif message.type == WSMsgType.CLOSE:
                    await upstream.close()

        async def upstream_to_downstream() -> None:
            async for message in upstream:
                if message.type == WSMsgType.TEXT:
                    await downstream.send_str(message.data)
                elif message.type == WSMsgType.BINARY:
                    await downstream.send_bytes(message.data)
                elif message.type == WSMsgType.CLOSE:
                    await downstream.close()

        tasks = [
            asyncio.create_task(downstream_to_upstream()),
            asyncio.create_task(upstream_to_downstream()),
        ]
        try:
            done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in pending:
                task.cancel()
            await asyncio.gather(*done, *pending, return_exceptions=True)
        finally:
            if not downstream.closed:
                await downstream.close()
    return downstream


async def http_proxy(request: web.Request) -> web.StreamResponse:
    if request.headers.get("Upgrade", "").lower() == "websocket":
        return await websocket_proxy(request)

    body = await request.read()
    session: ClientSession = request.app["client"]
    if request.path in VOICE_PATHS:
        slots = request.app.get(VOICE_SLOTS)
        if slots is not None:
            try:
                async with slots.admit() as upstream:
                    return await forward_http(
                        request, body, session, upstream,
                        {"X-Z0Live-Voice-Port": upstream.rsplit(":", 1)[1]},
                    )
            except (OSError, ValueError, TypeError, ClientConnectionError, TimeoutError, web.HTTPBadGateway):
                raise web.HTTPServiceUnavailable(text="Voice adapter unavailable") from None
        upstream = os.environ.get("HERMES_MOBILE_VOICE_UPSTREAM", "").rstrip("/")
        if upstream:
            return await forward_http(request, body, session, upstream)
    host = dashboard_host(request)
    return await forward_http(
        request, body, session, f"http://{host}",
        {"X-Z0Live-Dashboard-Port": host.rsplit(":", 1)[1]}, host,
    )


def _seconds(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return default


# Bounded waits so one hung upstream handler can never pin a socket forever. A hung request answers 504 after
# HEADER_TIMEOUT; a body that stalls mid-flight is cut after IDLE_TIMEOUT without bytes. Server-sent events are
# exempt from the idle cut (they are quiet by design) and end when either side disconnects.
CONNECT_TIMEOUT = _seconds("HERMES_PROXY_CONNECT_TIMEOUT", 10)
HEADER_TIMEOUT = _seconds("HERMES_PROXY_HEADER_TIMEOUT", 60)
IDLE_TIMEOUT = _seconds("HERMES_PROXY_IDLE_TIMEOUT", 60)
DISCONNECT_POLL = 1.0
STREAMING_TYPES = ("text/event-stream",)


def _client_gone(request: web.Request) -> bool:
    transport = request.transport
    return transport is None or transport.is_closing()


async def _next_chunk(request: web.Request, content, idle: float | None) -> bytes:
    """Next upstream chunk (b'' at EOF). Raises TimeoutError after `idle` quiet seconds, ConnectionResetError
    if the downstream client left while we were waiting."""
    read = asyncio.ensure_future(content.readany())
    waited = 0.0
    try:
        while True:
            done, _ = await asyncio.wait({read}, timeout=DISCONNECT_POLL)
            if done:
                return read.result()
            if _client_gone(request):
                raise ConnectionResetError("client disconnected")
            waited += DISCONNECT_POLL
            if idle is not None and waited >= idle:
                raise TimeoutError("upstream body stalled")
    finally:
        if not read.done():
            read.cancel()
            await asyncio.gather(read, return_exceptions=True)


async def forward_http(request, body, session, upstream, extra_headers=None, header_host=None):
    context = session.request(
        request.method,
        f"{upstream}{request.rel_url}",
        headers=upstream_headers(request, header_host or UPSTREAM_HOST),
        data=body or None,
        allow_redirects=False,
        auto_decompress=False,
    )
    try:
        async with asyncio.timeout(HEADER_TIMEOUT):
            response = await context.__aenter__()
    except TimeoutError:
        LOG.warning("upstream %s %s: no response headers in %ss", request.method, request.path, HEADER_TIMEOUT)
        raise web.HTTPGatewayTimeout(text="Upstream timed out") from None
    except (ClientConnectionError, OSError) as exc:
        LOG.warning("upstream %s %s unreachable: %s", request.method, request.path, exc)
        raise web.HTTPBadGateway(text="Upstream unavailable") from None
    started = False
    try:
        headers = {
            key: value
            for key, value in response.headers.items()
            if key.lower() not in HOP_HEADERS
        }
        headers.update(extra_headers or {})
        streaming = response.content_type.lower() in STREAMING_TYPES
        out = web.StreamResponse(status=response.status, reason=response.reason, headers=headers)
        if "Content-Length" in response.headers and request.method != "HEAD":
            out.content_length = int(response.headers["Content-Length"])
        await out.prepare(request)
        started = True
        if request.method != "HEAD":
            idle = None if streaming else IDLE_TIMEOUT
            while chunk := await _next_chunk(request, response.content, idle):
                await out.write(chunk)
        await out.write_eof()
        return out
    except (ConnectionResetError, ClientConnectionError, TimeoutError, asyncio.CancelledError) as exc:
        # Client left, upstream stalled, or we were cancelled: drop the upstream socket instead of pooling it.
        response.close()
        if isinstance(exc, asyncio.CancelledError):
            raise
        LOG.info("proxy stream %s %s ended early: %r", request.method, request.path, exc)
        if started:
            if request.transport is not None:
                request.transport.close()
            return out
        raise web.HTTPBadGateway(text="Upstream failed") from None
    finally:
        await context.__aexit__(None, None, None)


async def client_context(app: web.Application):
    # limit=0: no pool ceiling, so a pile of slow or streaming requests can't starve /login or /api/health
    # (the default limit=100 is what wedged the front door). Hang protection comes from the timeouts above.
    connector = TCPConnector(limit=0, keepalive_timeout=15, enable_cleanup_closed=sys.version_info < (3, 12, 7), force_close=False)
    timeout = ClientTimeout(total=None, connect=CONNECT_TIMEOUT, sock_connect=CONNECT_TIMEOUT, sock_read=None)
    app["client"] = ClientSession(timeout=timeout, connector=connector)
    yield
    await app["client"].close()


def make_app(slots=None, route=None):
    app = web.Application(client_max_size=64 * 1024 * 1024)
    if route is not None:
        app[DASHBOARD_ROUTE] = route
    if slots is not None:
        app[VOICE_SLOTS] = slots
    app.cleanup_ctx.append(client_context)
    app.router.add_route("*", "/{tail:.*}", http_proxy)
    return app


def main() -> None:
    directory = os.environ.get("Z0LIVE_VOICE_SLOTS")
    app = make_app(Slots(directory) if directory else None, DashboardRoute())
    # HERMES_PROXY_HOSTS: comma list of bind addresses; add the k3s cni0 gateway so the
    # Tailscale operator's ingress pod on the desktop host can reach this proxy. Default stays loopback-only.
    hosts = [h for h in os.environ.get("HERMES_PROXY_HOSTS", "127.0.0.1").split(",") if h]
    web.run_app(app, host=hosts, port=int(os.environ.get("HERMES_PROXY_PORT", "9165")), access_log=None)


if __name__ == "__main__":
    main()
