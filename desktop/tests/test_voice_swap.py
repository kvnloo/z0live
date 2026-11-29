"""Desktop mid-call OpenAI Realtime voice swap (voice_swap.py + gesture-client.mjs).

Broker controls run in-process with the provider mint mocked. The replay serves this broker over HTTP to
replay_midcall_swap.mjs, which drives the real page callback with faked OpenAI transports. Synthetic text;
temporary preference store; no network, credentials or owner data.
"""

import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from z0live_desktop import voice_swap
from z0live_desktop.core import Store
from z0live_desktop.identity_voice import voice_route
from z0live_desktop.server import Handler, Server


class FakeMint:
    """Stands in for core.mint: records the voice and handoff each credential was minted with."""

    def __init__(self):
        self.calls, self.fail = [], False

    def __call__(self, context, tools, *, voice=None, handoff=""):
        if self.fail:
            raise RuntimeError("upstream unavailable")
        from z0live_desktop.core import session_voice
        voice = voice or session_voice()[0]
        self.calls.append({"voice": voice, "handoff": handoff, "context": context})
        return {"value": f"fixture-secret-{len(self.calls)}", "expires_at": 1, "model": "gpt-realtime", "voice": voice}


class SwapBase(unittest.TestCase):
    flag = "1"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR"))
        root = Path(self.tmp.name)
        self.voices = root / "voices.json"
        env = {"Z0LIVE_VOICES_FILE": str(self.voices), "Z0LIVE_VOICE_PREVIEWS": str(root / "previews"),
               "Z0LIVE_LANES_FANOUT": "off", "Z0LIVE_HERMES_NOTES": "off", voice_swap.FLAG: self.flag,
               "Z0LIVE_LANES": str(root / "lanes.json")}  # never read the owner's lanes config
        for p in (patch.dict(os.environ, env), patch("z0live_desktop.voice_runtime.load_plan", return_value=None)):
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self.tmp.cleanup)
        self.mint = FakeMint()
        p = patch("z0live_desktop.core.mint", self.mint)
        p.start()
        self.addCleanup(p.stop)
        self.store = Store(root / "broker")
        self.token = self.store.pair("fixture desktop")
        self.device = str(self.store.authenticate(self.token))

    def session(self, client="web", caps=("voice_preview", "voice_transcript_binding", "voice_swap"), device=None):
        return self.store.new_session(device or self.device, {"client": client, "tools": [],
                                      "context": {"app": "z0live-desktop-gestures", "capabilities": list(caps)}})

    def say(self, sid, words, *, args=None, final=True, device=None):
        item = uuid.uuid4().hex
        self.store.add_events(device or self.device, [{"session_id": sid, "type": "user_transcript", "text": words,
                                                        "data": {"event_id": "realtime-final:" + item, "final": final}}])
        return item, self.store.tool(device or self.device, "set_voice_preference", {
            "session_id": sid, "call_id": "c-" + item, "input_item_id": item,
            "arguments": {"request": words if args is None else args}})

    def prefs(self):
        return self.voices.read_bytes() if self.voices.exists() else b""


class FlagOffTests(SwapBase):
    flag = ""

    def test_default_off_keeps_next_call_behavior(self):
        opened = self.session()
        self.assertNotIn("voice_swap", opened)
        _, result = self.say(opened["session_id"], "Switch to Cedar.")
        self.assertIn("Next OpenAI Realtime call uses Cedar", result["say"])
        self.assertNotIn("swap", result)
        with self.assertRaises(LookupError):
            self.store.voice_swap(self.device, {"session_id": opened["session_id"], "swap_id": "x"})


class BrokerSwapTests(SwapBase):
    def grant(self, sid, words="Switch to Cedar."):
        _, result = self.say(sid, words)
        self.assertTrue(result["ok"], result)
        return result["swap"]

    def test_finalized_command_grants_then_cutover_persists_once(self):
        opened = self.session()
        self.assertTrue(opened["voice_swap"])
        sid = opened["session_id"]
        self.store.add_events(self.device, [
            {"session_id": sid, "type": "user_transcript", "text": "How did the build go?", "data": {"final": True}},
            {"session_id": sid, "type": "assistant_transcript", "text": "On it.", "data": {}},
            {"session_id": sid, "type": "tool_call", "text": "", "data": {"name": "ask_z0", "call_id": "call_build"}},
        ])
        grant = self.grant(sid)
        self.assertEqual(self.prefs(), b"", "a grant writes nothing")
        minted = self.store.voice_swap(self.device, {"session_id": sid, "swap_id": grant["swap_id"]})
        self.assertEqual((minted["voice"], minted["value"]), ("cedar", "fixture-secret-2"))
        handoff = self.mint.calls[-1]["handoff"]
        self.assertEqual(self.mint.calls[-1]["voice"], "cedar")
        for expected in ("Owner: How did the build go?", "You: On it.", "call_build: ask_z0; no result yet",
                         "Do not call a tool again"):
            self.assertIn(expected, handoff)
        self.assertNotIn("set_voice_preference", handoff)
        with self.assertRaises(LookupError):  # single-use grant
            self.store.voice_swap(self.device, {"session_id": sid, "swap_id": grant["swap_id"]})
        receipt = self.store.voice_swap_commit(self.device, {"session_id": sid, "swap_id": grant["swap_id"],
                                                             "outcome": "cutover", "command_to_cutover_ms": 812})
        self.assertEqual((receipt["outcome"], receipt["saved"], receipt["from"]), ("cutover", True, "marin"))
        saved = json.loads(self.prefs())["primary"]
        self.assertEqual(saved["voices"]["realtime"], "cedar")
        self.assertEqual(saved["history"][-1]["said"], "Switch to Cedar.")
        self.assertTrue(saved["history"][-1]["by"].startswith("desktop-swap:"))
        before = self.prefs()
        again = self.store.voice_swap_commit(self.device, {"session_id": sid, "swap_id": grant["swap_id"], "outcome": "cutover"})
        self.assertEqual(again, receipt)
        self.assertEqual(self.prefs(), before, "replayed commit is idempotent")
        with sqlite3.connect(self.store.path) as db:
            rows = [json.loads(r[0]) for r in db.execute("SELECT body FROM events WHERE event_key LIKE 'voice-swap:%'")]
        self.assertEqual([(r["data"]["outcome"], r["data"]["command_to_cutover_ms"]) for r in rows], [("cutover", 812)])
        _, same = self.say(sid, "Use Cedar.")
        self.assertEqual(same["say"], "You're already hearing Cedar.")

    def test_failed_candidate_writes_nothing_and_frees_the_call(self):
        sid = self.session()["session_id"]
        grant = self.grant(sid)
        self.store.voice_swap(self.device, {"session_id": sid, "swap_id": grant["swap_id"]})
        receipt = self.store.voice_swap_commit(self.device, {"session_id": sid, "swap_id": grant["swap_id"],
                                                             "outcome": "failed", "reason": "candidate_not_ready"})
        self.assertEqual((receipt["outcome"], receipt["saved"], receipt["reason"]), ("failed", False, "candidate_not_ready"))
        self.assertEqual(self.prefs(), b"")
        with self.assertRaises(LookupError):  # a failed swap cannot be promoted afterwards
            self.store.voice_swap_commit(self.device, {"session_id": sid, "swap_id": "other", "outcome": "cutover"})
        self.assertEqual(self.store.voice_swap_commit(self.device, {"session_id": sid, "swap_id": grant["swap_id"],
                                                                    "outcome": "cutover"})["outcome"], "failed")
        self.assertEqual(self.prefs(), b"")
        self.assertEqual(self.grant(sid, "Switch to Sage.")["voice"], "sage")

    def test_cutover_requires_a_staged_candidate(self):
        sid = self.session()["session_id"]
        grant = self.grant(sid)
        with self.assertRaises(LookupError):
            self.store.voice_swap_commit(self.device, {"session_id": sid, "swap_id": grant["swap_id"], "outcome": "cutover"})
        self.assertEqual(self.prefs(), b"")

    def test_mint_failure_drops_the_grant(self):
        sid = self.session()["session_id"]
        grant = self.grant(sid)
        self.mint.fail = True
        with self.assertRaises(RuntimeError):
            self.store.voice_swap(self.device, {"session_id": sid, "swap_id": grant["swap_id"]})
        self.mint.fail = False
        self.assertEqual(self.prefs(), b"")
        self.assertEqual(self.grant(sid, "Switch to Sage.")["voice"], "sage")

    def test_expired_grant_writes_nothing(self):
        sid = self.session()["session_id"]
        grant = self.grant(sid)
        with patch.object(voice_swap.time, "monotonic", return_value=time.monotonic() + voice_swap.GRANT_S + 1):
            with self.assertRaises(LookupError):
                self.store.voice_swap(self.device, {"session_id": sid, "swap_id": grant["swap_id"]})
        self.assertEqual(self.store.swaps.done[grant["swap_id"]]["outcome"], "expired")
        self.assertEqual(self.prefs(), b"")

    def test_only_one_switch_at_a_time_and_one_grant_per_turn(self):
        sid = self.session()["session_id"]
        item, first = self.say(sid, "Switch to Cedar.")
        _, busy = self.say(sid, "Switch to Sage.")
        self.assertEqual((busy["ok"], busy["say"]), (False, "A voice switch is already in progress."))
        duplicate = self.store.tool(self.device, "set_voice_preference", {"session_id": sid, "input_item_id": item,
                                                                         "arguments": {"request": "Switch to Cedar."}})
        self.assertTrue(duplicate.get("duplicate"))
        self.assertEqual(self.prefs(), b"")

    def test_model_only_or_unfinalized_requests_never_switch(self):
        sid = self.session()["session_id"]
        _, chat = self.say(sid, "What is on my calendar?", args="Switch to Cedar.")
        self.assertFalse(chat["ok"])
        self.assertNotIn("swap", chat)
        _, partial = self.say(sid, "Switch to Cedar.", final=False)
        self.assertFalse(partial["ok"])
        unbound = self.store.tool(self.device, "set_voice_preference", {"session_id": sid, "arguments": {"request": "Switch to Cedar."}})
        self.assertFalse(unbound["ok"])
        self.assertEqual(self.prefs(), b"")
        self.assertEqual(self.store.swaps.grants, {})

    def test_next_call_mixed_and_preview_commands_keep_existing_behavior(self):
        sid = self.session()["session_id"]
        _, later = self.say(sid, "Switch to Cedar next call.")
        self.assertIn("Next OpenAI Realtime call uses Cedar", later["say"])
        _, pace = self.say(sid, "Talk faster.")
        self.assertNotIn("swap", pace)
        self.assertEqual(self.store.swaps.grants, {})

    def test_out_of_scope_surfaces_get_no_swap(self):
        for opened in (self.session(caps=("voice_preview",)), self.session(client="lawnchair")):
            self.assertNotIn("voice_swap", opened)
            _, result = self.say(opened["session_id"], "Switch to Cedar.")
            self.assertNotIn("swap", result)
        self.assertFalse(voice_swap.eligible("z0bridge:guest", "web", "realtime", {"capabilities": ["voice_swap"]}))
        self.assertFalse(voice_swap.eligible(self.device, "web", "bidi", {"capabilities": ["voice_swap"]}))
        self.assertFalse(voice_route("POST", "/v1/realtime/swap"))
        self.assertFalse(voice_route("POST", "/v1/realtime/swap/commit"))

    def test_other_device_and_ended_call_cannot_promote(self):
        sid = self.session()["session_id"]
        grant = self.grant(sid)
        other = str(self.store.authenticate(self.store.pair("other fixture")))
        with self.assertRaises(LookupError):
            self.store.voice_swap(other, {"session_id": sid, "swap_id": grant["swap_id"]})
        self.store.voice_swap(self.device, {"session_id": sid, "swap_id": grant["swap_id"]})
        self.store.end(self.device, sid)
        receipt = self.store.voice_swap_commit(self.device, {"session_id": sid, "swap_id": grant["swap_id"], "outcome": "cutover"})
        self.assertEqual((receipt["outcome"], receipt["saved"]), ("failed", False))
        self.assertEqual(self.prefs(), b"")

    def test_handoff_context_is_bounded(self):
        rows = [{"type": "user_transcript", "text": "word " * 200, "data": {"final": True}} for _ in range(40)]
        rows += [{"type": "tool_call", "data": {"name": "ask_z0", "call_id": f"c{i}"}} for i in range(40)]
        text = voice_swap.handoff_context(rows)
        self.assertLess(len(text), voice_swap.TRANSCRIPT_TOTAL + 1500)
        self.assertEqual(text.count("Owner: "), voice_swap.TRANSCRIPT_TOTAL // (voice_swap.TRANSCRIPT_CHARS + 7))
        self.assertEqual(text.count(": ask_z0;"), voice_swap.LEDGER_POINTERS)


@unittest.skipUnless(shutil.which("node"), "node not installed")
class ReplayTests(SwapBase):
    def test_three_switch_replay_and_failure_controls(self):
        out = Path(self.tmp.name) / "replay.json"
        stop = threading.Event()

        def relay_after_first_cutover():
            # An in-flight work result published right after the first cutover (the replay asserts who speaks it).
            while not stop.wait(0.02):
                with sqlite3.connect(self.store.path) as db:
                    row = db.execute("SELECT session_id FROM events WHERE event_key LIKE 'voice-swap:%' "
                                     "AND body LIKE '%\"outcome\":\"cutover\"%' ORDER BY id LIMIT 1").fetchone()
                if row:
                    self.store.publish("Build finished.", sid=row[0], source="replay:inflight")
                    return

        with Server(("127.0.0.1", 0), Handler) as server:
            server.store = self.store
            server.origins = set()
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            relay = threading.Thread(target=relay_after_first_cutover, daemon=True)
            worker.start()
            relay.start()
            try:
                run = subprocess.run(["node", "--test", "--test-concurrency=1", str(Path(__file__).with_name("replay_midcall_swap.mjs"))],
                                     env={**os.environ, "REPLAY_BASE": f"http://127.0.0.1:{server.server_port}",
                                          "REPLAY_TOKEN": self.token, "REPLAY_VOICES": str(self.voices),
                                          "REPLAY_OUT": str(out)},
                                     capture_output=True, text=True, timeout=120)
            finally:
                stop.set()
                server.shutdown()
                worker.join()
        self.assertEqual(run.returncode, 0, run.stdout[-6000:] + run.stderr[-3000:])
        latencies = json.loads(out.read_text())["latencies"]
        self.assertEqual([l["voice"] for l in latencies], ["cedar", "sage", "verse"])
        print("\nREPLAY_LATENCY " + json.dumps(latencies), file=sys.stderr)
        history = json.loads(self.prefs())["primary"]["history"]
        swaps = [h["said"] for h in history if h["by"].startswith("desktop-swap:")]
        self.assertEqual(swaps, ["Switch to Cedar.", "Use Sage, please.", "Change your voice to Verse."],
                         "only the three successful cutovers persisted")
        voices = [c["voice"] for c in self.mint.calls]
        self.assertEqual(voices[:4], ["marin", "cedar", "sage", "verse"])
        second = self.mint.calls[2]["handoff"]
        self.assertIn("Owner: Switch to Cedar.", second)
        self.assertIn("This is Cedar.", second, "assistant transcript from the first cutover seeds the next candidate")


if __name__ == "__main__":
    unittest.main()
