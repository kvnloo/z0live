"""Cross-surface attention sync (surface_sync.py): schema, cast, TTL, long poll, voice Follow Me,
and the HTTP + SSE round trip Elements -> z0live -> Ripple with device bearer auth."""

import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from z0live_desktop.core import Store
from z0live_desktop.server import Server, Handler
from z0live_desktop.surface_sync import SurfaceSync, SurfaceError, describe, voice_cast

PR = "https://github.com/kvnloo/ripple/pull/26"


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class SchemaTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.s = SurfaceSync(clock=self.clock, ttl=60)

    def test_focus_is_stamped_by_broker_and_repo_derived_from_pr(self):
        out = self.s.set_focus("dev-phone", {"surface": "elements", "pr_url": PR, "thread_id": "t-42",
                                            "updated_at": 1, "actor": "forged", "title": "  Desk\n v2 "})
        state = out["state"]
        self.assertEqual(state["updated_at"], 1000.0)
        self.assertEqual(state["actor"], "dev-phone")
        self.assertEqual(state["repo"], "kvnloo/ripple")
        self.assertEqual(state["title"], "Desk v2")
        self.assertEqual(out["version"], 1)

    def test_invalid_focus_is_refused(self):
        for bad in (
            [], {"surface": "tv"}, {"surface": "ripple", "pr_url": "https://evil.example/pull/1"},
            {"surface": "ripple", "repo": "no-slash"}, {"surface": "ripple", "artifact_url": "javascript:alert(1)"},
            {"surface": "ripple", "thread_id": "../etc"}, {"surface": "ripple", "secret": "x"},
            {"surface": "ripple", "repo": 5},
        ):
            with self.assertRaises(SurfaceError, msg=repr(bad)):
                self.s.set_focus("d", bad)

    def test_same_millisecond_writes_resolve_to_the_latest(self):
        # updated_at is millisecond-rounded; two writes in one tick (a fast runner) must still pick the later one.
        self.s.set_focus("phone", {"surface": "elements", "pr_url": PR, "thread_id": "t-7"})
        self.s.cast("phone", {"target": "ripple", "from": "elements"})
        self.assertEqual(self.s.current()["surface"], "ripple")
        self.assertEqual(self.s.snapshot()["current"]["surface"], "ripple")
        self.s.set_focus("phone", {"surface": "elements", "thread_id": "t-8"})
        self.assertEqual(self.s.current()["surface"], "elements")
        self.assertEqual(self.s.current(exclude="elements")["surface"], "ripple")

    def test_cast_moves_freshest_other_focus_and_from_overrides(self):
        self.s.set_focus("phone", {"surface": "elements", "pr_url": PR})
        self.clock.now += 1
        self.s.set_focus("desk", {"surface": "ripple", "board": "z0live"})
        out = self.s.cast("phone", {"target": "ripple"})  # freshest focus not on ripple: elements
        self.assertEqual(out["from"], "elements")
        self.assertEqual(out["state"]["surface"], "ripple")
        self.assertEqual(out["state"]["pr_url"], PR)
        self.assertNotIn("board", out["state"])
        back = self.s.cast("voice", {"target": "elements", "from": "ripple"})
        self.assertEqual(back["state"]["pr_url"], PR)
        inline = self.s.cast("phone", {"target": "ripple", "state": {"thread_id": "t-9"}})
        self.assertEqual(inline["from"], "phone")
        self.assertEqual(self.s.get_one("ripple")["thread_id"], "t-9")

    def test_cast_errors(self):
        with self.assertRaises(LookupError):
            self.s.cast("a", {"target": "ripple"})
        for bad in ({"target": "x"}, {"target": "ripple", "from": "x"}, {"target": "ripple", "evil": 1},
                    {"target": "ripple", "state": "x"}, {"target": "ripple", "state": {"title": "only a title"}}):
            with self.assertRaises(SurfaceError, msg=repr(bad)):
                self.s.cast("a", bad)

    def test_focus_expires_after_ttl(self):
        self.s.set_focus("p", {"surface": "elements", "thread_id": "t1"})
        self.assertIsNotNone(self.s.current())
        self.clock.now += 61
        self.assertIsNone(self.s.current())
        self.assertEqual(self.s.snapshot()["focus"], {})
        self.assertEqual(self.s.context_line(), "")

    def test_long_poll_wakes_on_cast_and_filters_by_target(self):
        self.s.set_focus("p", {"surface": "elements", "pr_url": PR})
        got = {}

        def waiter():
            got["out"] = self.s.long_poll("ripple", after=1, wait=5)

        thread = threading.Thread(target=waiter)
        thread.start()
        time.sleep(0.05)
        self.s.set_focus("p", {"surface": "elements", "thread_id": "x"})  # not ripple: no wake
        time.sleep(0.05)
        self.assertTrue(thread.is_alive())
        started = time.monotonic()
        self.s.cast("p", {"target": "ripple"})
        thread.join(2)
        self.assertLess(time.monotonic() - started, 0.15)
        events = got["out"]["events"]
        self.assertEqual([e["kind"] for e in events], ["cast"])
        self.assertEqual(got["out"]["focus"]["surface"], "ripple")

    def test_gap_when_cursor_fell_out_of_history(self):
        for i in range(300):
            self.s.set_focus("p", {"surface": "elements", "thread_id": f"t{i}"})
        events, version, gap = self.s.wait(3, 0)
        self.assertTrue(gap)
        self.assertEqual(version, 300)
        self.assertFalse(self.s.wait(300, 0)[2])


class VoiceTests(unittest.TestCase):
    def test_voice_cast_phrases(self):
        for text in ("throw this on Ripple", "Put it up on the big screen please", "cast that to the desk",
                     "show the PR on my monitor"):
            self.assertEqual(voice_cast(text), "ripple", text)
        for text in ("send this to my phone", "pull it to phone", "move this back to Elements"):
            self.assertEqual(voice_cast(text), "elements", text)
        for text in ("what's ripple doing", "send an email to Sam", "throw the ball", "", None, "x" * 500):
            self.assertIsNone(voice_cast(text), text)

    def test_voice_command_and_context_line(self):
        clock = Clock()
        s = SurfaceSync(clock=clock, ttl=60)
        self.assertEqual(s.voice_command("v", "throw this on ripple")[0],
                         "There's nothing on your screens I can move yet.")
        self.assertIsNone(s.voice_command("v", "how is the build"))
        s.set_focus("phone", {"surface": "elements", "pr_url": PR, "title": "Desk v2"})
        clock.now += 5
        line = s.context_line()
        self.assertIn("pull request #26 in kvnloo/ripple", line)
        self.assertIn("Elements on his phone", line)
        self.assertIn("focused 5 s ago", line)
        spoken, result = s.voice_command("v", "throw this on ripple")
        self.assertEqual(spoken, "On Ripple now.")
        self.assertEqual(result["state"]["surface"], "ripple")
        self.assertEqual(describe(None), "")


class StoreTests(unittest.TestCase):
    def setUp(self):
        selected = patch("z0live_desktop.voice_runtime.load_plan", return_value=None)
        selected.start()
        self.addCleanup(selected.stop)
        self.tmp = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR"))
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(self.tmp.name)
        self.phone_token = self.store.pair("elements phone")
        self.desk_token = self.store.pair("ripple desk")

    def test_realtime_mint_carries_focus_and_hermes_request_is_grounded(self):
        captured = {}

        def fake(context, tools, display_tools=()):
            captured["context"] = context
            return {"value": "explicitly-mocked-secret", "expires_at": 1}

        device = self.store.authenticate(self.phone_token)
        with patch("z0live_desktop.core.mint", side_effect=fake):
            self.store.new_session(device, {"client": "web", "tools": []})
        self.assertNotIn("surface_focus", captured["context"])
        self.store.surfaces.set_focus(device, {"surface": "ripple", "pr_url": PR})
        with patch("z0live_desktop.core.mint", side_effect=fake):
            out = self.store.new_session(device, {"client": "web", "tools": []})
        self.assertEqual(captured["context"]["surface_focus"]["pr_url"], PR)
        request = self.store.live.delegator.request(out["session_id"], "what's failing on this?")
        self.assertIn("Ripple Desk on the big screen shows pull request #26", request)
        self.assertTrue(request.endswith("The user's request now: what's failing on this?"))

    def test_spoken_cast_short_circuits_hermes(self):
        delegator = self.store.live.delegator
        self.store.surfaces.set_focus("p", {"surface": "elements", "pr_url": PR})
        finished = {}

        class Call:
            sid = "s1"
            device = "dev-voice"

        with patch.object(delegator, "save") as save, \
                patch.object(delegator, "finish", side_effect=lambda call, did, text, status, marks:
                             finished.update(text=text, status=status)):
            delegator.handle(Call(), "d1", "throw this on ripple")
        self.assertEqual(finished, {"text": "On Ripple now.", "status": "completed"})
        self.assertEqual(save.call_args.kwargs["route"], "surface:cast")
        self.assertEqual(self.store.surfaces.get_one("ripple")["actor"], "dev-voice")

    # ----- HTTP ---------------------------------------------------------------------------------
    def start(self):
        server = Server(("127.0.0.1", 0), Handler)
        server.store = self.store
        server.origins = {"http://localhost:5173"}
        server.stop = threading.Event()
        server.sse_lock = threading.Lock()
        server.sse_clients = 0
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def stop():
            server.stop.set()
            server.shutdown()
            server.server_close()

        self.addCleanup(stop)
        return "http://127.0.0.1:" + str(server.server_port)

    def req(self, base, path, body=None, token=None):
        request = urllib.request.Request(
            base + path, data=json.dumps(body).encode() if body is not None else None,
            headers={"Content-Type": "application/json", **({"Authorization": "Bearer " + token} if token else {})})
        return urllib.request.urlopen(request, timeout=10)

    def test_http_requires_device_bearer(self):
        base = self.start()
        for token in (None, "not-a-token"):
            with self.assertRaises(urllib.error.HTTPError) as caught:
                self.req(base, "/v1/surface/focus", token=token)
            self.assertEqual(caught.exception.code, 401)
        with self.assertRaises(urllib.error.HTTPError) as caught:
            self.req(base, "/v1/surface/focus", {"surface": "nope"}, self.phone_token)
        self.assertEqual(caught.exception.code, 400)
        with self.assertRaises(urllib.error.HTTPError) as caught:
            self.req(base, "/v1/surface/cast", {"target": "ripple"}, self.phone_token)
        self.assertEqual(caught.exception.code, 404)

    def test_elements_to_ripple_over_sse_under_150ms(self):
        base = self.start()
        frames, ready = [], threading.Event()

        def ripple():
            request = urllib.request.Request(base + "/v1/surface/stream?surface=ripple",
                                             headers={"Authorization": "Bearer " + self.desk_token,
                                                      "Origin": "http://localhost:5173"})
            with urllib.request.urlopen(request, timeout=10) as stream:
                self.assertEqual(stream.headers["Access-Control-Allow-Origin"], "http://localhost:5173")
                event = {}
                for raw in stream:
                    line = raw.decode().rstrip("\n")
                    if line.startswith(": z0live surface connected"):
                        ready.set()
                    elif line.startswith("event: "):
                        event["event"] = line[7:]
                    elif line.startswith("data: "):
                        event["data"] = json.loads(line[6:])
                    elif line == "" and event:
                        frames.append((time.monotonic(), event))
                        event = {}
                        if frames[-1][1]["event"] == "cast":
                            return

        thread = threading.Thread(target=ripple, daemon=True)
        thread.start()
        self.assertTrue(ready.wait(5))
        with self.req(base, "/v1/surface/focus", {"surface": "elements", "pr_url": PR, "thread_id": "t-7"},
                      self.phone_token) as r:
            self.assertEqual(json.load(r)["state"]["surface"], "elements")
        sent = time.monotonic()
        with self.req(base, "/v1/surface/cast", {"target": "ripple", "from": "elements"}, self.phone_token) as r:
            self.assertEqual(json.load(r)["from"], "elements")
        thread.join(5)
        self.assertEqual(frames[0][1]["event"], "focus")  # snapshot first
        arrived, cast = frames[-1]
        self.assertEqual(cast["event"], "cast")
        self.assertEqual(cast["data"]["state"]["pr_url"], PR)
        self.assertEqual(cast["data"]["from"], "elements")
        self.assertEqual([f[1]["event"] for f in frames], ["focus", "cast"])  # elements focus filtered out
        self.assertLess(arrived - sent, 0.15)
        with self.req(base, "/v1/surface/focus?surface=ripple", token=self.desk_token) as r:
            self.assertEqual(json.load(r)["focus"]["thread_id"], "t-7")
        with self.req(base, "/v1/surface/focus?after=0&wait=0", token=self.desk_token) as r:
            body = json.load(r)
        self.assertEqual([e["kind"] for e in body["events"]], ["focus", "cast"])
        self.assertEqual(body["current"]["surface"], "ripple")


if __name__ == "__main__":
    unittest.main()
