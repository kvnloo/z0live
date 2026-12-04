"""The bound Hermes chat is told once when a call starts and once when it ends (chat_notes + Call lifecycle)."""
import asyncio
import json
import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault('HERMES_MOBILE_VOICE_LIAISON', '0')
os.environ.setdefault("HERMES_VOICE_ENGINE", "gpt-live")
import chat_notes as cn  # noqa: E402


class Notes(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)

    def start(self, call, at, sid="gui1", engine="gpt-live", **kw):
        return cn.call_started("fixture-profile", sid, call, engine, now=at, base=self.base, **kw)

    def take(self, at, sid="gui1", parent=""):
        return cn.take("fixture-profile", sid, parent, base=self.base, now=at)

    def test_start_is_told_once_then_end_with_the_summary_link(self):
        self.start("c1", 1000.0)
        note = self.take(1001.0)
        self.assertIn("Voice call started", note)
        self.assertIn("via GPT-Live", note)
        self.assertIn("not a message from the owner", note)
        self.assertEqual(self.take(1002.0), "")  # told once
        self.assertTrue(cn.call_ended("fixture-profile", "gui1", "c1", reason="client_closed", requests=3,
                                      summary="/tmp/c1.md", now=1300.0, base=self.base))
        end = self.take(1301.0)
        self.assertIn("Voice call ended", end)
        self.assertIn("5 minutes", end)
        self.assertIn("3 requests", end)
        self.assertIn("Call summary: /tmp/c1.md", end)
        self.assertNotIn("Voice call started", end)
        self.assertEqual(self.take(1302.0), "")

    def test_a_reconnect_never_announces_a_second_start(self):
        self.start("c1", 1000.0)
        self.assertIn("started", self.take(1001.0))
        # the phone dropped and redialled: the old leg closes after the new one opens
        self.assertTrue(self.start("c2", 1050.0)["joined"])
        self.assertFalse(cn.call_ended("fixture-profile", "gui1", "c1", now=1051.0, base=self.base))
        self.assertEqual(self.take(1052.0), "")
        # ended, then redialled within RECONNECT_S before the chat had a turn: still one call
        cn.call_ended("fixture-profile", "gui1", "c2", now=1100.0, base=self.base)
        self.assertTrue(self.start("c3", 1100.0 + cn.RECONNECT_S - 1)["joined"])
        self.assertEqual(self.take(1250.0), "")
        cn.call_ended("fixture-profile", "gui1", "c3", now=1400.0, base=self.base)
        self.assertIn("ended", self.take(1401.0))

    def test_redial_after_chat_heard_end_is_a_new_start(self):
        self.start("c1", 1000.0)
        self.assertIn("started", self.take(1001.0))
        cn.call_ended("fixture-profile", "gui1", "c1", now=1030.0, base=self.base)
        self.assertIn("ended", self.take(1031.0))
        self.assertFalse(self.start("c2", 1040.0)["joined"])
        self.assertIn("Voice call started", self.take(1041.0))
        cn.call_ended("fixture-profile", "gui1", "c2", now=1050.0, base=self.base)
        self.assertIn("ended", self.take(1051.0))

    def test_a_later_call_is_a_new_start(self):
        self.start("c1", 1000.0)
        cn.call_ended("fixture-profile", "gui1", "c1", now=1100.0, base=self.base)
        self.assertIn("ended", self.take(1101.0))
        self.assertFalse(self.start("c9", 1100.0 + cn.RECONNECT_S + 5, engine="grok")["joined"])
        self.assertIn("via Grok Voice", self.take(1300.0))

    def test_a_start_and_end_between_turns_are_told_together(self):
        self.start("c1", 1000.0)
        cn.call_ended("fixture-profile", "gui1", "c1", now=1030.0, base=self.base)
        note = self.take(1031.0)
        self.assertIn("started", note)
        self.assertIn("ended", note)
        self.assertIn("under a minute", note)

    def test_parallel_calls_and_chat_turns_share_one_episode(self):
        calls = [f"call-{i}" for i in range(8)]
        with ThreadPoolExecutor(max_workers=8) as pool:
            starts = list(pool.map(lambda call: self.start(call, 1000.0), calls))
            self.assertEqual(sum(not start["joined"] for start in starts), 1)
            notes = list(pool.map(self.take, [1001.0] * 8))
            self.assertEqual(sum("Voice call started" in note for note in notes), 1)
            ended = list(pool.map(lambda call: cn.call_ended(
                "fixture-profile", "gui1", call, now=1030.0, requests=1, base=self.base), calls))
            self.assertEqual(sum(ended), 1)
        self.assertIn("8 requests", self.take(1031.0))

    def test_only_the_bound_chat_or_its_continuation_is_told(self):
        self.start("c1", 1000.0)
        self.assertEqual(self.take(1001.0, sid="other"), "")
        self.assertEqual(cn.take("other-profile", "gui1", base=self.base, now=1001.0), "")  # another profile's chat

        self.assertFalse(cn.call_ended("fixture-profile", "gui1", "someone-elses-call", now=1002.0, base=self.base))
        self.assertIn("started", self.take(1003.0, sid="gui1-child", parent="gui1"))
        self.assertEqual(self.take(1004.0), "")  # the parent's told state is the same record

    def test_malformed_ids_write_nothing(self):
        self.assertEqual(cn.call_started("fixture-profile", "../x", "c1", "grok", base=self.base), {})
        self.assertEqual(list(self.base.rglob("*")), [])

    def test_a_crashed_adapter_never_claims_a_live_call_hours_later(self):
        self.start("c1", 1000.0)
        self.assertEqual(self.take(1000.0 + cn.STALE_S + 1), "")
        self.assertFalse(self.start("c2", 1000.0 + cn.STALE_S + 2)["joined"])


import mobile_live as live  # noqa: E402


def setUpModule():
    config = patch.object(live.guest_voice, "configured", return_value=None)
    config.start()
    unittest.addModuleCleanup(config.stop)


class CallLifecycle(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        env = patch.dict(os.environ, {"Z0LIVE_CHAT_NOTES_DIR": str(self.base)})
        env.start()
        self.addCleanup(env.stop)

    def call(self, profile="fixture-profile", token="tok"):
        call = live.Call(live.Manager(None), profile=profile)
        call.token = token
        call.send = lambda event, to_provider=False, **kw: None
        call.traced = []
        trace = call.trace
        call.trace = lambda ev, **kw: (call.traced.append((ev, kw)), trace(ev, **kw))
        call.trace.close = trace.close
        return call

    async def test_the_bound_chat_is_told_the_call_started_and_ended(self):
        call = self.call()
        with patch.object(live.chat_continuity, "anchor_chat", return_value=("gui9", "pin")):
            await asyncio.wait_for(call.note_chat_start(), 5)
        record = json.loads((self.base / "fixture-profile" / "gui9.json").read_text())
        self.assertEqual(record["open"], [call.id])
        start = cn.take("fixture-profile", "gui9", base=self.base)
        self.assertIn("Voice call started", start)
        self.assertIn("via GPT-Live", start)
        call.hermes_path.update({"d1": "background", "d2": "host"})
        await call.close("client_closed")
        end = cn.take("fixture-profile", "gui9", base=self.base)
        self.assertIn("Voice call ended", end)
        self.assertIn("1 request came from it", end)
        summary = end.rsplit("Call summary: ", 1)[1].strip()
        text = Path(summary).read_text()
        self.assertIn("client_closed", text)
        self.assertIn(call.id, text)
        self.assertIn(("chat.note", {"phase": "end", "chat": "gui9", "ended": True}),
                      [(e, {k: kw.get(k) for k in ("phase", "chat", "ended")}) for e, kw in call.traced])

    async def test_a_matched_chat_wins_over_the_anchor(self):
        call = self.call()
        loop = asyncio.get_running_loop()
        call.chat_lookup = loop.create_future()
        call.chat_lookup.set_result("gui-matched")
        with patch.object(live.chat_continuity, "anchor_chat", side_effect=AssertionError("anchor used")):
            await call.note_chat_start()
        self.assertTrue((self.base / "fixture-profile" / "gui-matched.json").exists())
        await call.close("test")

    async def test_no_binding_writes_no_note(self):
        call = self.call(token="")  # no app bearer: the call has no chat to land in
        await call.note_chat_start()
        await call.close("test")
        self.assertEqual(list(self.base.rglob("*.json")), [])

    async def test_a_call_without_owner_access_never_notes_a_chat(self):
        call = self.call()
        call.chat = "gui9"
        with patch.object(live.Call, "owner_features_allowed", return_value=False):
            await call.note_chat_start()
        await call.close("test")
        self.assertEqual(list(self.base.rglob("*")), [])

    async def test_a_failed_setup_never_announces_a_call(self):
        call = self.call()
        with patch.object(live.chat_continuity, "anchor_chat", return_value=("gui9", "pin")):
            await call.close("setup_failed")
        self.assertEqual(list(self.base.rglob("*.json")), [])


if __name__ == "__main__":
    unittest.main()
