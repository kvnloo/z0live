"""Ripple desk bridge (ripple_tools.py): spoken parser, strict tools, HTTP client, live call state,
broker registration (server.register_ripple + /v1/tools/control_ripple) and the ask_z0 fast path."""

import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import MagicMock, patch
import urllib.error
import urllib.request

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from z0live_desktop import ripple_tools as rt
from z0live_desktop.core import Store


class FakeRipple:
    """A stand-in for ripple's server/voice.ts: records requests, answers like it."""

    def __init__(self, status=200, delivered=1):
        self.requests, self.status, self.delivered = [], status, delivered
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["content-length"])))
                outer.requests.append((self.path, {k.lower(): v for k, v in self.headers.items()}, body))
                if outer.status != 200:
                    out = {"error": "verb must be one of …"}
                elif self.path == "/api/desk/voice-command":
                    out = {"ok": outer.delivered > 0, "delivered": outer.delivered, "applied": outer.delivered > 0,
                           "id": "c1", "say": "ripple PR 26 is up." if outer.delivered else "Ripple got it, but no desk is open to show it."}
                else:
                    out = {"ok": True, "clients": outer.delivered}
                raw = json.dumps(out).encode()
                self.send_response(outer.status)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class Env(unittest.TestCase):
    def setUp(self):
        self.ripple = FakeRipple()
        self.addCleanup(self.ripple.close)
        env = patch.dict(os.environ, {"RIPPLE_URL": self.ripple.url, "RIPPLE_TOKEN": "unit-token", "Z0LIVE_RIPPLE": "on"})
        env.start()
        self.addCleanup(env.stop)
        rt._STATE = None


class SpokenTests(unittest.TestCase):
    def test_owner_phrasings(self):
        cases = {
            "put PR 26 on Ripple": {"verb": "open_pr", "target": "PR 26"},
            "Hey z0, show the elements diff on ripple.": {"verb": "open_diff", "target": "elements"},
            "show me the elements PR 12 diff on the big screen": {"verb": "open_diff", "target": "elements PR 12"},
            "focus PR 26": {"verb": "focus_card", "target": "PR 26"},
            "zoom out to HQ": {"verb": "zoom", "level": "overview"},
            "zoom into the Android build on Ripple": {"verb": "zoom", "level": "detail", "target": "Android build"},
            "switch to the Android track on ripple": {"verb": "switch_board", "board": "Android track"},
            "switch to Android track board": {"verb": "switch_board", "board": "Android track"},
            "open agent logs": {"verb": "focus_card", "target": "agent logs"},
            "dismiss": {"verb": "dismiss_card"},
            "dismiss the pulse": {"verb": "dismiss_card", "target": "the pulse"},
            "what needs me next on ripple": {"verb": "spotlight_next_attention"},
            "pin https://x.dev/shot.png on ripple": {"verb": "pin_artifact", "url": "https://x.dev/shot.png"},
            "show z0live#293 on ripple": {"verb": "open_pr", "target": "z0live#293"},
        }
        for text, want in cases.items():
            got = rt.spoken_command(text)
            assert got is not None, text
            self.assertEqual({k: v for k, v in got.items() if k != "utterance"}, want, text)
            self.assertEqual(got["utterance"], " ".join(text.split()))

    def test_ordinary_work_is_not_a_desk_command(self):
        for text in ("what's the weather", "open the garage", "fix the failing CI on PR 26",
                     "put a reminder at five", "show me my calendar", "", "x" * 500):
            self.assertIsNone(rt.spoken_command(text), text)

    def test_show_on_ripple_argument(self):
        self.assertEqual(rt.from_show("https://github.com/kvnloo/ripple/pull/26/files"),
                         {"verb": "open_diff", "target": "https://github.com/kvnloo/ripple/pull/26/files"})
        self.assertEqual(rt.from_show("https://x.dev/a.mp4", "demo"), {"verb": "pin_artifact", "url": "https://x.dev/a.mp4", "title": "demo"})
        self.assertEqual(rt.from_show("PR 26"), {"verb": "open_pr", "target": "PR 26"})
        self.assertEqual(rt.from_show("agent logs"), {"verb": "focus_card", "target": "agent logs"})

    def test_tool_schemas_are_strict(self):
        for tool in rt.TOOLS:
            self.assertFalse(tool["parameters"]["additionalProperties"])
        self.assertEqual(rt.NAMES, ("control_ripple", "show_on_ripple", "drop_to_room"))


class ClientTests(Env):
    def test_control_ripple_posts_with_bearer_and_returns_one_sentence(self):
        out = rt.execute("control_ripple", {"verb": "open_pr", "target": "PR 26"})
        self.assertEqual(out["say"], "ripple PR 26 is up.")
        self.assertTrue(out["ok"])
        path, headers, body = self.ripple.requests[-1]
        self.assertEqual(path, "/api/desk/voice-command")
        self.assertEqual(body, {"verb": "open_pr", "target": "PR 26"})
        self.assertEqual(headers["authorization"], "Bearer unit-token")
        self.assertEqual(headers["x-ripple"], "1")

    def test_strict_args(self):
        for name, args in (("control_ripple", {"verb": "rm"}), ("control_ripple", {"verb": "zoom", "level": "huge"}),
                           ("control_ripple", {"verb": "zoom", "extra": "1"}), ("show_on_ripple", {}),
                           ("show_on_ripple", {"what": "x", "more": 1})):
            with self.assertRaises(ValueError, msg=args):
                rt.execute(name, args)
        with self.assertRaises(LookupError):
            rt.execute("fly_to", {})
        self.assertEqual(self.ripple.requests, [])

    def test_no_desk_and_unreachable_are_spoken_honestly(self):
        self.ripple.delivered = 0
        self.assertEqual(rt.execute("show_on_ripple", {"what": "PR 26"}),
                         {"ok": False, "say": "Ripple got it, but no desk is open to show it.", "applied": False, "delivered": 0, "id": "c1"})
        with patch.dict(os.environ, {"RIPPLE_URL": "http://127.0.0.1:9"}):
            out = rt.execute("control_ripple", {"verb": "dismiss_card"})
        self.assertEqual((out["ok"], out["say"]), (False, "I couldn't reach Ripple."))
        self.assertNotIn("unit-token", json.dumps(out))

    def test_opt_in(self):
        with patch.dict(os.environ, {"Z0LIVE_RIPPLE": "", "RIPPLE_URL": ""}):
            self.assertFalse(rt.enabled())
        with patch.dict(os.environ, {"Z0LIVE_RIPPLE": "off"}):
            self.assertFalse(rt.enabled())
            self.assertEqual(rt.command({"verb": "dismiss_card"}), {"ok": False, "say": "Ripple control is turned off."})


class StateTests(Env):
    def collect(self):
        sent = []
        return sent, rt.RippleState(sender=sent.append)

    def test_call_phases_and_utterances(self):
        sent, s = self.collect()
        s.observe([{"type": "floor", "session_id": "s1", "data": {"state": "user"}}])
        s.flush()
        s.observe([{"type": "user_transcript", "text": "put PR 26", "data": {"final": False}}])
        s.flush()
        s.observe([{"type": "user_transcript", "text": "put PR 26 on Ripple"}])
        s.flush()
        s.observe([{"type": "assistant_transcript", "text": "PR 26 is up."}])
        s.flush()
        s.observe([{"type": "floor", "data": {"state": "quiet"}}])
        self.assertTrue(s.flush())
        time.sleep(0.05)
        phases = [(b["phase"], b.get("heard"), b.get("said"), b.get("partial")) for b in sent]
        self.assertEqual(phases[0][0], "hearing")
        self.assertIn(("hearing", "put PR 26", None, True), phases)
        self.assertIn(("thinking", "put PR 26 on Ripple", None, False), phases)
        self.assertIn(("speaking", "put PR 26 on Ripple", "PR 26 is up.", False), phases)
        self.assertEqual(sent[-1]["phase"], "listening")
        self.assertEqual(sent[-1]["session"], "s1")
        self.assertTrue(all(isinstance(b["at"], int) for b in sent))

    def test_typed_input_reacts_too_and_delegation_card(self):
        sent, s = self.collect()
        s.observe([{"type": "user_transcript", "text": "ship it", "data": {"source": "t3"}}])
        s.delegation("rt-abc", "  ship   it ", "running")
        s.flush()
        time.sleep(0.05)
        self.assertEqual(sent[-1]["source"], "t3")
        self.assertEqual(sent[-1]["delegation"], {"id": "rt-abc", "title": "ship it", "status": "running"})
        self.assertEqual(sent[-1]["phase"], "thinking")
        s.delegation("rt-abc", "ship it", "completed")
        s.flush()
        time.sleep(0.05)
        self.assertEqual((sent[-1]["phase"], sent[-1]["delegation"]["status"]), ("listening", "completed"))

    def test_newest_wins_and_a_dead_desk_never_raises(self):
        calls = []

        def slow(body):
            calls.append(body)
            time.sleep(0.1)
            raise OSError("desk down")

        s = rt.RippleState(sender=slow)
        for i in range(20):
            s.observe([{"type": "user_transcript", "text": f"word {i}", "data": {"final": False}}])
        s.flush(3)
        time.sleep(0.15)
        self.assertLess(len(calls), 5)
        self.assertEqual(calls[-1]["heard"], "word 19")
        self.assertGreaterEqual(s.failures, 1)

    def test_a_slow_desk_still_gets_every_task_change(self):
        sent, gate = [], threading.Event()

        def slow(body):
            gate.wait(2)
            sent.append(body)

        s = rt.RippleState(sender=slow)
        s.delegation("a", "layout", "running")
        s.delegation("b", "playback", "running")
        for i in range(20):
            s.observe([{"type": "user_transcript", "text": f"word {i}", "data": {"final": False}}])
        s.delegation("a", "layout", "completed")
        gate.set()
        self.assertTrue(s.flush())
        time.sleep(0.05)
        tasks = [(b["delegation"]["id"], b["delegation"]["status"]) for b in sent]
        self.assertEqual(list(dict.fromkeys(tasks)), [("a", "running"), ("b", "running"), ("a", "completed")])
        self.assertLess(len(sent), 6)  # transcripts still collapse to the newest

    def test_tap_mirrors_accepted_batches_into_ripple(self):
        add = MagicMock(return_value={"ok": True, "accepted": 1})
        wrapped = rt.tap(add)
        self.assertEqual(wrapped("dev", [{"type": "floor", "data": {"state": "assistant"}}]), {"ok": True, "accepted": 1})
        rt.state().flush()
        time.sleep(0.2)
        bodies = [b for p, _, b in self.ripple.requests if p == "/api/desk/voice-state"]
        self.assertEqual(bodies[-1]["phase"], "speaking")


class BrokerTests(Env):
    def setUp(self):
        super().setUp()
        selected = patch("z0live_desktop.voice_runtime.load_plan", return_value=None)
        selected.start()
        self.addCleanup(selected.stop)
        self.tmp = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR"))
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(self.tmp.name)
        self.token = self.store.pair("unit device")
        self.device = self.store.authenticate(self.token)
        with patch("z0live_desktop.core.mint", return_value={"value": "explicitly-mocked-secret", "expires_at": 1}):
            self.sid = self.store.new_session(self.device, {"client": "web", "tools": []})["session_id"]

    def test_register_offers_tools_and_routes_http(self):
        from z0live_desktop import core, server as srv
        before = list(core.LIVE_TOOLS), list(core.TOOLS)
        self.addCleanup(lambda: (core.LIVE_TOOLS.__setitem__(slice(None), before[0]), core.TOOLS.__setitem__(slice(None), before[1])))
        srv.register_ripple(self.store)
        srv.register_ripple(self.store)  # idempotent
        names = [t["name"] for t in core.builtin_tools()]
        self.assertEqual(names.count("control_ripple"), 1)
        self.assertEqual(names.count("show_on_ripple"), 1)

        server = srv.Server(("127.0.0.1", 0), srv.Handler)
        server.store, server.origins, server.stop = self.store, set(), threading.Event()
        server.sse_lock, server.sse_clients = threading.Lock(), 0
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        def req(path, body):
            r = urllib.request.Request(f"http://127.0.0.1:{server.server_port}{path}", data=json.dumps(body).encode(),
                                       headers={"Content-Type": "application/json", "Authorization": "Bearer " + self.token})
            with urllib.request.urlopen(r, timeout=5) as res:
                return json.load(res)

        out = req("/v1/tools/control_ripple", {"session_id": self.sid, "arguments": {"verb": "zoom", "level": "overview"}})
        self.assertEqual(out["say"], "ripple PR 26 is up.")  # FakeRipple's sentence, passed through
        self.assertEqual(self.ripple.requests[-1][2], {"verb": "zoom", "level": "overview"})
        with self.assertRaises(urllib.error.HTTPError) as err:
            req("/v1/tools/control_ripple", {"session_id": self.sid, "arguments": {"verb": "nope"}})
        self.assertEqual(err.exception.code, 400)
        err.exception.close()
        # The event tap: a floor change posted by the phone reaches the desk.
        req("/v1/events", [{"session_id": self.sid, "type": "floor", "ts": time.time(), "data": {"state": "user"}}])
        rt.state().flush()
        time.sleep(0.2)
        states = [b for p, _, b in self.ripple.requests if p == "/api/desk/voice-state"]
        self.assertEqual(states[-1]["phase"], "hearing")
        self.assertEqual(states[-1]["session"], self.sid)

    def test_ask_z0_desk_command_runs_in_code_and_speaks_ripples_sentence(self):
        from z0live_desktop.delegation import Delegator
        hermes = MagicMock()
        d = Delegator(self.store, hermes=hermes)
        call = MagicMock()
        call.sid, call.call_id = self.sid, "realtime"
        call.closed.is_set.return_value = False
        call.append.return_value = True
        d.handle(call, "rt-unit", "put PR 26 on Ripple")
        hermes.assert_not_called()
        self.assertFalse(hermes.method_calls)
        self.assertEqual(self.ripple.requests[0][2]["verb"], "open_pr")
        self.assertEqual(self.ripple.requests[0][2]["target"], "PR 26")
        spoken = call.append.call_args[0][1]
        self.assertIn("ripple PR 26 is up.", json.dumps(spoken))


if __name__ == "__main__":
    unittest.main()


class BidiPersonaRippleTests(unittest.TestCase):
    """Bidi calls have no function tools: the persona itself must say the desk is reachable."""

    def test_persona_advertises_ripple_only_when_enabled(self):
        from z0live_desktop import live

        on = live.persona([], ripple=True)
        off = live.persona([], ripple=False)
        self.assertIn("Ripple desk", on)
        self.assertIn("open PR 42 on Ripple", on)
        self.assertNotIn("Ripple", off)
        self.assertLess(on.index("Ripple desk"), on.index("Anything else is not wired up yet"))

    def test_persona_default_follows_env(self):
        from z0live_desktop import live

        with patch.dict(os.environ, {"Z0LIVE_RIPPLE": "on"}, clear=False):
            self.assertIn("Ripple desk", live.persona([]))
        with patch.dict(os.environ, {"Z0LIVE_RIPPLE": "off", "RIPPLE_URL": ""}, clear=False):
            self.assertNotIn("Ripple desk", live.persona([]))

    def test_advertised_phrases_hit_the_fast_path(self):
        for said in ("show this on Ripple", "open PR 42 on Ripple", "zoom out on ripple",
                     "switch to the review board on ripple", "what needs me on ripple",
                     "dismiss that on ripple"):
            self.assertIsNotNone(rt.spoken_command(said), said)
