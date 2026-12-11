import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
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

    async def test_router_lane_is_not_asked_in_choice_mode(self):
        """R34: a router lane never sees the options and its answer is always "not a reply key": do not call it."""
        entries = [{"provider": "custom", "model": "router", "base_url": "http://router.invalid/v1"},
                   {"provider": "provider", "model": "own"}]
        choices = lane_replies.choices({"fast": entries}, {}, None, tv={"page": "cards"}, card="ready")
        asked = []

        async def ask(http, binding, system, user, timeout):
            asked.append(binding["model"])
            return {"text": "card_status", "first_s": 0.01}

        with patch.object(tiers, "ask", side_effect=ask):
            key, model, _, errors = await tiers.race(None, "fast", entries, "", "What is the card status?", choices=choices)
            self.assertEqual((key, model, asked, errors), ("card_status", "own", ["own"], {}))
            asked.clear()
            text, model, _, _ = await tiers.race(None, "fast", entries, "", "What is 2 plus 2?")  # plain mode still asks it
            self.assertEqual(sorted(asked), ["own", "router"])
            asked.clear()  # every binding a router: nothing is asked, and the tier returns empty (no crash, no wait)
            only = [entries[0]]
            self.assertEqual(await tiers.race(None, "fast", only, "", "What is the card status?", choices=choices), ("", None, None, {}))
            self.assertEqual(asked, [])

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


def board(path, statuses):
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path)
    con.execute("create table tasks (id, title, assignee, status, started_at, created_at)")
    con.executemany("insert into tasks values (?, '', '', ?, 0, ?)", [(f"t_{i}", s, i) for i, s in enumerate(statuses)])
    con.commit()
    con.close()


class WorkFacts(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        root = self.dir / "hermes"
        board(root / "kanban.db", ["running", "running", "done", "blocked"])
        board(root / "kanban/boards/z0live/kanban.db", ["running"])
        board(root / "kanban/boards/_archived/kanban.db", ["running"])
        (root / "kanban/boards/default").mkdir(parents=True)
        (root / "kanban/boards/default/kanban.db").write_text("")  # the empty stub a board switch leaves
        failures = self.dir / "FAILURES.jsonl"
        failures.write_text("\n".join(json.dumps(r) for r in [
            {"kind": "slow", "at": "20:01:00", "wall": 1},
            {"kind": "cause", "sig": "guest-failed", "at": "19:00:00", "wall": 2},
            {"kind": "cause", "sig": "lane-skip-actions", "at": "20:02:10", "wall": 3},
            {"kind": "cause", "sig": "lane-skip-actions", "at": "20:08:01", "wall": 4}]) + "\n")
        conductor = self.dir / "state.json"
        conductor.write_text(json.dumps({"now": 1000.0, "asks": [
            {"id": "a", "lanes": [{"state": "running"}, {"state": "running"}, {"state": "done"}]},
            {"id": "b", "lanes": [{"state": "running"}]}, {"id": "c", "lanes": [{"state": "failed"}]}]}))
        self.paths = dict(root=root, failures=failures, conductor=conductor)

    def test_a_work_question_reads_cards_failures_and_conductor(self):
        facts = lane_replies.work_facts("Pull up all running work and recurring failures", now=1010.0, **self.paths)
        self.assertEqual(facts, {
            "running_cards": "Kanban has 3 cards running: 2 on default, 1 on z0live.",
            "top_failure": "The call watcher's most repeated failure is lane skip actions, logged 2 times, last at 20:08.",
            "conductor_lanes": "The conductor has 3 lanes running on 2 asks."})

    def test_a_stale_conductor_says_when_it_was_read_and_a_missing_source_adds_nothing(self):
        paths = {**self.paths, "failures": self.dir / "missing.jsonl"}
        facts = lane_replies.work_facts("what is running?", now=1000.0 + 3600, **paths)
        self.assertNotIn("top_failure", facts)
        self.assertRegex(facts["conductor_lanes"], r"^As of \d\d:\d\d, the conductor had 3 lanes running on 2 asks\.$")

    def test_a_question_about_something_else_reads_nothing(self):
        self.assertEqual(lane_replies.work_facts("Is the camera mirrored?", **self.paths), {})

    def test_the_menu_drops_a_spoken_line_and_an_unfitting_handoff(self):
        menu = lane_replies.choices({}, {}, None, request="what's running?",
                                    said={lane_replies.HANDOFFS["lane_launch"]})
        self.assertNotIn("lane_launch", menu)
        self.assertNotIn("work_status", menu)
        self.assertIn("work_status", lane_replies.choices({}, {}, None, request="Why is it blocked?"))
