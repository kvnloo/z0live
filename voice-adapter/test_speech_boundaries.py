"""No internal identifier reaches a voice as words to say: every text-to-speech boundary hands scrubbed text
(speech_scrub.scrub_speech), while control fields, silent context, traces and bookkeeping keep the ids.

All ids here are made up. Provider audio is not filtered: these tests cover the text z0live hands a voice."""
import asyncio
import json
import os
from types import SimpleNamespace
import unittest

os.environ.setdefault("HERMES_MOBILE_VOICE_LIAISON", "0")
os.environ.setdefault("HERMES_VOICE_ENGINE", "gpt-live")
from unittest.mock import patch  # noqa: E402

import grok_leg  # noqa: E402
from guest_floor import Answer  # noqa: E402
import mobile_live as live  # noqa: E402
import needs_voice  # noqa: E402
import passthru  # noqa: E402
from test_gpt_guest import TimedGuestTest, output, turn  # noqa: E402

IDS = ("t_ab12cd34", "N731", "#482", "3fa9c1e", "918273645510")
LINE = "Card t_ab12cd34 is running for ask N731. The fix is in #482 at commit 3fa9c1e, run 918273645510."


def setUpModule():
    config = patch.object(live.guest_voice, "configured", return_value=None)
    config.start()
    unittest.addModuleCleanup(config.stop)


def said(events):
    """The text of provider events (subscription dialect) on the speakable channel."""
    return "".join(c.get("text", "") for e in events if isinstance(e, dict) and e.get("channel") == "speakable"
                   for c in e.get("content", []))


class Clean(unittest.TestCase):
    def assertClean(self, text, keeps=("running", "fix")):
        self.assertTrue(text.strip(), "nothing was handed to the voice")
        for token in IDS:
            self.assertNotIn(token, text)
        for word in keeps:
            self.assertIn(word, text)


class ProtocolBoundary(Clean):
    def protocol(self):
        p = live.Protocol(host_delegation=True)
        p.seen.append("deleg_1")
        return p

    def test_a_final_message_is_handed_to_the_voice_without_ids(self):
        events = self.protocol().from_mobile(
            {"type": "session.commentary.append", "delegation_id": "deleg_1", "content": LINE})
        self.assertClean(said(events))
        self.assertTrue(said(events).startswith('"Agent Final Message":\n\n'))

    def test_the_delegation_id_field_and_silent_context_keep_their_ids(self):
        p = self.protocol()
        events = p.from_mobile({"type": "session.commentary.append", "delegation_id": "deleg_1", "content": LINE})
        self.assertEqual({e["delegation_item_id"] for e in events}, {"deleg_1"})  # control field, never speech
        silent = p.from_mobile({"type": "session.thinking.append", "delegation_id": "deleg_1", "content": LINE})
        self.assertEqual([e["channel"] for e in silent], ["commentary"])
        self.assertEqual(silent[0]["content"][0]["text"], LINE)  # the model's silent context is not speech


class PrimaryBoundary(Clean, unittest.IsolatedAsyncioTestCase):
    async def test_speak_for_hands_clean_words_and_books_the_original(self):
        call = live.Call(live.Manager(None))
        sent = []
        call.send = lambda event, to_provider=False, **_: sent.append(event)
        try:
            call.protocol.seen.append("deleg_1")
            call.speak_for("deleg_1", LINE)
            self.assertClean(said(sent))
            self.assertEqual(call.spoken_for["deleg_1"], [LINE])  # bookkeeping: lane cards compare against it
        finally:
            await call.close("test")


class DuplexBoundary(Clean, TimedGuestTest):
    async def test_the_primary_answer_and_its_ledger_entry_are_clean(self):
        g = self.guest
        self.speak("p1", LINE)
        self.assertClean(said(self.call.sent))
        pieces = [p.text for e in g.ledger.entries for p in e.pieces]
        self.assertEqual(len(pieces), 1)
        self.assertClean(pieces[0])  # the ledger must never wait for the voice to say an id it was not handed

    async def test_an_answer_read_without_its_id_counts_as_spoken_and_is_not_handed_back(self):
        g, answer = self.guest, "That is already running as card t_ab12cd34, so I won't start a second one."
        self.speak("p1", answer)
        self.at(101)
        g.observe("primary", turn("created", "", role="assistant", tid="r1"))
        g.observe("primary", output("That is already running as a card, so I won't start a second one."))
        self.at(104)
        g.observe("primary", turn("done", "", role="assistant", tid="r1"))
        for second in (108, 120, 140):
            self.at(second)
            g.flush_answers()
        self.assertEqual(self.speakable("start a second one"), 1)
        self.assertNotIn("floor.answer_unsaid", self.call.traces)
        self.assertNotIn("(say:", str(self.call.sent))

    async def test_the_guests_answer_is_clean_too(self):
        g = self.guest
        g.observe("primary", turn("done", "Tek, what shipped?", 50_000, 51_000))
        g.protocol.seen.append("g1")
        g.floor.enqueue(Answer("guest", "g1", LINE), g.config.name)
        g.flush_answers()
        self.assertEqual(self.call.sent[-1]["delegation_item_id"], "g1")
        self.assertClean(said(self.call.sent))
        self.assertClean(" ".join(p.text for e in g.ledger.entries for p in e.pieces))


class Leg(grok_leg.GrokLeg):
    ready, ws = True, SimpleNamespace(closed=False)

    def __init__(self):
        call = SimpleNamespace(got=[], muted=False, closed=False, trace=lambda *a, **k: None,
                               message=lambda raw, from_provider: None)
        super().__init__(call, "persona")
        self.ready, self.ws, self.sent = True, SimpleNamespace(closed=False), []

    async def raw(self, event, **_):
        self.sent.append(event)


class GrokBoundary(Clean, unittest.IsolatedAsyncioTestCase):
    def speakable(self, leg, text, did="call_1"):
        leg.outbound({"type": "delegation.context.append", "delegation_item_id": did, "channel": "speakable",
                      "content": [{"type": "input_text", "text": text}]})

    async def test_the_tool_result_and_a_later_update_are_clean_and_keep_the_call_id(self):
        leg = Leg()
        self.speakable(leg, '"Agent Final Message":\n\n' + LINE)
        await asyncio.sleep(0.01)
        self.speakable(leg, LINE)
        await asyncio.sleep(0.01)
        first, update = leg.sent[0]["item"], leg.sent[2]["item"]
        self.assertEqual((first["type"], first["call_id"]), ("function_call_output", "call_1"))
        self.assertClean(first["output"])
        self.assertTrue(update["content"][0]["text"].startswith("Update from Hermes; say this aloud: "))
        self.assertClean(update["content"][0]["text"])

    async def test_a_silent_note_keeps_its_ids(self):
        leg = Leg()
        leg.outbound({"type": "session.context.append", "channel": "developer",
                      "content": [{"type": "input_text", "text": LINE}]})
        await asyncio.sleep(0.01)
        self.assertEqual(leg.sent[0]["item"]["content"][0]["text"], LINE)

    async def test_a_blocker_line_said_through_grok_is_clean(self):
        leg = Leg()
        call = SimpleNamespace(leg=leg, trace=SimpleNamespace(turn_id=0))
        self.assertTrue(await needs_voice.speak(call, "New blocker for you: t_ab12cd34."))
        text = leg.sent[0]["item"]["content"][0]["text"]
        self.assertIn("Say this aloud: New blocker for you", text)
        self.assertNotIn("t_ab12cd34", text)

    async def test_a_passthru_update_said_through_grok_is_clean(self):
        leg = Leg()
        tasks = []
        call = SimpleNamespace(leg=leg, closed=False, trace=SimpleNamespace(turn_id=0),
                               spawn=lambda coro: tasks.append(asyncio.ensure_future(coro)))
        passthru.say(call, LINE)
        await asyncio.gather(*tasks)
        self.assertClean(json.dumps(leg.sent[0]))


class BlockerBoundary(Clean, unittest.IsolatedAsyncioTestCase):
    async def test_a_blocker_line_said_through_gpt_live_is_clean(self):
        sent = []
        call = SimpleNamespace(leg=None, provider_ready=True, provider_dc=SimpleNamespace(readyState="open"),
                               protocol=live.Protocol(host_delegation=True),
                               send=lambda event, to_provider=False: sent.append(event))
        self.assertTrue(await needs_voice.speak(call, "New blocker for you: t_ab12cd34."))
        self.assertIn("New blocker for you", said(sent))
        self.assertNotIn("t_ab12cd34", said(sent))


if __name__ == "__main__":
    unittest.main()
