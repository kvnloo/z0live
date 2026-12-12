"""Front-door proxy: bounded timeouts, pool isolation, SSE passthrough, WebSocket forwarding."""
import asyncio
import unittest
from unittest.mock import patch

from aiohttp import ClientSession, ClientTimeout, TCPConnector, WSMsgType, web
from aiohttp.test_utils import TestServer

import dashboard_proxy as proxy


class ProxyTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.state = {"sse_closed": asyncio.Event(), "hung": 0}

        async def login(request):
            resp = web.json_response({"ok": True, "q": dict(request.query)}, status=200)
            resp.set_cookie("sid", "abc")
            return resp

        async def hang(request):
            self.state["hung"] += 1
            await asyncio.sleep(3600)

        async def redirect(request):
            raise web.HTTPFound("/login")

        async def echo(request):
            return web.json_response({"body": (await request.read()).decode(), "xfp": request.headers["X-Forwarded-Proto"]})

        async def sse(request):
            resp = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
            await resp.prepare(request)
            try:
                for i in range(1000):
                    await resp.write(f"data: {i}\n\n".encode())
                    await asyncio.sleep(0.05)
            finally:
                self.state["sse_closed"].set()

        async def quiet_sse(request):
            resp = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
            await resp.prepare(request)
            try:
                await asyncio.sleep(3600)
            finally:
                self.state["sse_closed"].set()

        async def ws(request):
            sock = web.WebSocketResponse()
            await sock.prepare(request)
            async for msg in sock:
                if msg.type == WSMsgType.TEXT:
                    await sock.send_str("echo:" + msg.data)
            return sock

        app = web.Application()
        app.router.add_get("/login", login)
        app.router.add_get("/api/status", hang)
        app.router.add_get("/redir", redirect)
        app.router.add_post("/echo", echo)
        app.router.add_get("/events", sse)
        app.router.add_get("/quiet", quiet_sse)
        app.router.add_get("/api/ws", ws)
        self.upstream = await self.enterAsyncContext(TestServer(app))
        base = str(self.upstream.make_url("/")).rstrip("/")
        for target, value in (
            ("UPSTREAM_HTTP", base),
            ("UPSTREAM_WS", base.replace("http://", "ws://")),
            ("UPSTREAM_HOST", base.split("//")[1]),
            ("HEADER_TIMEOUT", 3),
            ("IDLE_TIMEOUT", 0.5),
            ("DISCONNECT_POLL", 0.05),
        ):
            patcher = patch.object(proxy, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.front = await self.enterAsyncContext(TestServer(proxy.make_app()))
        self.http = await self.enterAsyncContext(ClientSession(timeout=ClientTimeout(total=10), connector=TCPConnector(limit=0)))

    def url(self, path):
        return str(self.front.make_url(path))

    async def test_hung_upstream_returns_504_without_blocking_login(self):
        hung = asyncio.create_task(self.http.get(self.url("/api/status")))
        await asyncio.sleep(0.1)
        async with self.http.get(self.url("/login?a=1")) as response:
            self.assertEqual(response.status, 200)
            self.assertEqual((await response.json())["q"], {"a": "1"})
        response = await hung
        self.assertEqual(response.status, 504)
        response.release()

    async def test_many_hung_requests_beyond_default_pool_never_wedge_fast_endpoints(self):
        hung = []
        for _ in range(11):  # staggered so the loopback listen backlog never overflows
            hung += [asyncio.create_task(self.http.get(self.url("/api/status"))) for _ in range(10)]
            await asyncio.sleep(0.03)
        async with asyncio.timeout(1.5):  # >100 sockets pinned upstream, past the default pool size
            while self.state["hung"] <= 100:
                await asyncio.sleep(0.02)
        async with asyncio.timeout(2):
            async with self.http.get(self.url("/login")) as response:
                self.assertEqual(response.status, 200)
        statuses = set()
        for task in hung:
            response = await task
            statuses.add(response.status)
            response.release()
        self.assertEqual(statuses, {504})

    async def test_connector_has_no_pool_ceiling(self):
        self.assertEqual(self.front.app["client"].connector.limit, 0)

    async def test_sse_streams_incrementally_and_upstream_closes_on_client_disconnect(self):
        async with self.http.get(self.url("/events")) as response:
            self.assertEqual(response.headers["Content-Type"], "text/event-stream")
            first = await asyncio.wait_for(response.content.readany(), 1)
            self.assertTrue(first.startswith(b"data: 0"))
            second = await asyncio.wait_for(response.content.readany(), 1)  # arrives before stream ends
            self.assertIn(b"data:", second)
        await asyncio.wait_for(self.state["sse_closed"].wait(), 3)

    async def test_quiet_sse_is_not_idle_cut_and_closes_on_disconnect(self):
        async with self.http.get(self.url("/quiet")) as response:
            self.assertEqual(response.status, 200)
            await asyncio.sleep(1.0)  # past IDLE_TIMEOUT: still open
            self.assertFalse(self.state["sse_closed"].is_set())
        await asyncio.wait_for(self.state["sse_closed"].wait(), 3)

    async def test_http_cookies_redirects_body_and_forwarded_headers(self):
        async with self.http.get(self.url("/login")) as response:
            self.assertIn("sid=abc", response.headers["Set-Cookie"])
        async with self.http.get(self.url("/redir"), allow_redirects=False) as response:
            self.assertEqual(response.status, 302)
            self.assertEqual(response.headers["Location"], "/login")
        async with self.http.post(self.url("/echo"), data=b"hello") as response:
            self.assertEqual(await response.json(), {"body": "hello", "xfp": proxy.FORWARDED_PROTO})
        async with self.http.get(self.url("/missing")) as response:
            self.assertEqual(response.status, 404)

    async def test_unreachable_upstream_is_502(self):
        with patch.object(proxy, "UPSTREAM_HTTP", "http://127.0.0.1:9"):
            async with self.http.get(self.url("/login")) as response:
                self.assertEqual(response.status, 502)

    async def test_websocket_forwarding(self):
        async with self.http.ws_connect(self.url("/api/ws")) as sock:
            await sock.send_str("hi")
            self.assertEqual((await asyncio.wait_for(sock.receive(), 2)).data, "echo:hi")


if __name__ == "__main__":
    unittest.main()
