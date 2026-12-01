import unittest

from aiohttp import ClientSession, web
from aiohttp.test_utils import TestServer

import dashboard_socket
import game_facts


class LiveReads(unittest.IsolatedAsyncioTestCase):
    async def test_game_posts_only_get_state_and_ignores_unrecognized_fields(self):
        async def unavailable(request):
            self.assertEqual(await request.json(), {"command": "get_state"})
            return web.json_response({"error": "no_game_tab"}, status=503)

        async def state(request):
            self.assertEqual(await request.json(), {"command": "get_state"})
            return web.json_response({"scene": "Training yard", "sensors": {"camera": "tracking"},
                                      "unrecognized": "not an observation", "immersive": False})

        app = web.Application()
        app.router.add_post("/no-tab", unavailable)
        app.router.add_post("/active", state)
        async with TestServer(app) as server, ClientSession() as http:
            urls = tuple(str(server.make_url(path)) for path in ("/no-tab", "/active"))
            facts, source = await game_facts.read(http, bridges=urls)
            self.assertEqual(source, urls[1])
            self.assertEqual(set(facts), {"scene", "camera", "immersive"})
            self.assertEqual(facts[game_facts.direct_key("Is the camera on?")],
                             "The game reports camera and hand tracking status: tracking.")
            self.assertIsNone(game_facts.direct_key("Turn on the camera"))
            self.assertEqual(await game_facts.read(http, bridges=urls[:1]), ({}, None))

    async def test_authenticated_ticket_and_expired_bearer(self):
        async def ticket(request):
            if request.headers.get("Authorization") != "Bearer fresh-fixture":
                return web.Response(status=401)
            self.assertEqual(request.headers.get("X-Hermes-Profile"), "test-profile")
            return web.json_response({"ticket": "one-use-fixture"})

        async def socket(request):
            offered = request.headers.get("Sec-WebSocket-Protocol", "")
            if "hermes-gateway-ticket.one-use-fixture" not in offered:
                return web.Response(status=403)
            self.assertNotIn("token", request.query)
            self.assertEqual(request.query["profile"], "test-profile")
            ws = web.WebSocketResponse(protocols=("hermes-gateway-v1",))
            await ws.prepare(request)
            await ws.send_str("accepted")
            await ws.close()
            return ws

        app = web.Application()
        app.router.add_post("/api/auth/ws-ticket", ticket)
        app.router.add_get("/api/ws", socket)
        async with TestServer(app) as server, ClientSession() as http:
            url = str(server.make_url("/api/ws").with_scheme("ws"))
            async with await dashboard_socket.connect(http, url, "fresh-fixture", "test-profile") as ws:
                self.assertEqual(await ws.receive_str(), "accepted")
            with self.assertRaisesRegex(dashboard_socket.SocketUnavailable, r"^dashboard socket ticket HTTP 401$"):
                await dashboard_socket.connect(http, url, "expired-fixture", "test-profile")
