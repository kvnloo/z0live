import unittest
from unittest.mock import patch

from aiohttp import ClientSession, web
from aiohttp.test_utils import TestServer

import game_facts
import lane_replies
import tiers


class LiveReads(unittest.IsolatedAsyncioTestCase):
    async def test_rejects_unverified_text_and_accepts_a_later_sourced_key(self):
        entries = [{"provider": "provider", "model": model} for model in ("early", "later")]
        choices = lane_replies.choices({"fast": entries}, {}, None, tv={"page": "cards"}, card="ready")

        async def ask(http, binding, system, user, timeout):
            self.assertIn("card_status: Kanban marks that card ready.", system)
            text = "That card is done and deployed." if binding["model"] == "early" else "card_status"
            return {"text": text, "first_s": 0.01}

        with patch.object(tiers, "ask", side_effect=ask):
            key, model, _, _ = await tiers.race(None, "fast", entries, "", "What is the card status?", choices=choices)
        self.assertEqual((key, model), ("card_status", "later"))
        self.assertEqual(choices[key].source, "kanban board")
        self.assertIn("2 voice answer lanes attached", choices["voice_inventory"].text)
        self.assertIn("counted separately", choices["voice_inventory"].text)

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
