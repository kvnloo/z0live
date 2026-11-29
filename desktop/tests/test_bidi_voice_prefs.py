"""Owner voice preferences on native Frameless Bidi calls (next call only). No network, no provider.

The sideband is driven frame by frame through LiveCall.receive. Writes must come only from the provider's
finalized user transcript for the delegation's own user turn, never from the model's delegation text.
"""

import base64
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
import wave

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from z0live_desktop import bidi_voice, live  # noqa: E402
from z0live_desktop.core import Store  # noqa: E402
from z0live_desktop.identity_voice import voice_route  # noqa: E402
from test_bidi import PHONE_TOOLS, FakeSocket, RecordingDelegator, fake_token  # noqa: E402

PCM48 = b"".join(int(6000 * (1 if (i // 40) % 2 else -1)).to_bytes(2, "little", signed=True) for i in range(48000))


class FakeTimer:
    """Deterministic stand-in for threading.Timer: the test decides when it fires."""

    made = []

    def __init__(self, seconds, fn, args=()):
        self.seconds, self.fn, self.args, self.cancelled, self.daemon = seconds, fn, args, False, False
        FakeTimer.made.append(self)

    def start(self):
        pass

    def cancel(self):
        self.cancelled = True

    @classmethod
    def fire_all(cls):
        for t in list(cls.made):
            if not t.cancelled:
                t.cancelled = True
                t.fn(*t.args)


def turn(role, text, turn_id):
    return json.dumps({"type": "turn.done", "turn": {"id": turn_id, "role": role, "transcript": text}})


def delegation(item, text, user_turn):
    body = {"id": item, "type": "delegation", "target": "client",
            "content": [{"type": "input_text", "text": text}]}
    if user_turn is not None:
        body["user_bidi_turn_id"] = user_turn
    return json.dumps({"type": "delegation.created", "item": body})


class BidiVoicePrefTests(unittest.TestCase):
    def setUp(self):
        FakeTimer.made = []
        self.tmp = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR"))
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.voices = root / "voices.json"
        for p in (patch("z0live_desktop.voice_runtime.load_plan", return_value=None),
                  patch.dict(os.environ, {"Z0LIVE_LIVE_TRANSPORT": "bidi", "Z0LIVE_VOICES_FILE": str(self.voices),
                                          "Z0LIVE_VOICE_PREVIEWS": str(root / "previews"),
                                          "Z0LIVE_RELAY_HOME": "/nonexistent/z0live-relay"}),
                  patch.object(live, "grounding", return_value=""),
                  patch.object(live, "handoff_context", return_value="")):
            p.start()
            self.addCleanup(p.stop)
        os.environ.pop("Z0LIVE_LIVE_VOICE", None)
        self.store = Store(root / "broker")
        self.token = self.store.pair("unit phone")
        self.device = self.store.authenticate(self.token)
        self.renders = []
        self.store.bidi_preview_renderer = lambda v, s: self.renders.append((v, s)) or PCM48

    def session(self, device=None, capabilities=(), client="dash"):
        body = {"client": client, "tools": PHONE_TOOLS, "transports": ["bidi", "realtime"],
                "context": {"capabilities": list(capabilities)}}
        with patch("z0live_desktop.core.mint", side_effect=AssertionError("bidi must not mint")):
            return self.store.new_session(device or self.device, body)

    def call(self, capabilities=(), device=None, client="dash"):
        device = device or self.device
        sid = self.session(device, capabilities, client)["session_id"]
        delegator = RecordingDelegator()
        c = live.LiveCall(self.store, sid, device, "rtc_unit", fake_token(), "s", "r", delegator,
                          connector=None, capabilities=list(capabilities))
        c.ws = FakeSocket([])
        c.voice_gate.timer = FakeTimer
        return c, delegator

    def spoken(self, c):
        return [m["content"][0]["text"] for m in c.ws.sent if m["type"].endswith("context.append")]

    def saved(self):
        return json.loads(self.voices.read_text()) if self.voices.exists() else {}

    # -- binding --------------------------------------------------------------------------------
    def test_transcript_first_writes_verbatim_words_not_the_paraphrase(self):
        c, d = self.call()
        said = "Could you switch to a deeper voice, please?"
        c.receive(turn("user", said, "u1"))
        c.receive(delegation("item_1", "Kevin wants you to use Cove instead.", "u1"))
        self.assertEqual(d.delegations, [])  # never routed to Hermes
        pref = self.saved()["bidi"]
        self.assertEqual(pref["voice"], "arbor")  # transcript (deeper), not paraphrase (Cove)
        self.assertNotIn("primary", self.saved())  # no desktop/Realtime or Grok pick written
        self.assertEqual(pref["history"][-1]["said"], said)
        self.assertEqual(pref["history"][-1]["by"], "bidi")
        [say] = self.spoken(c)
        self.assertIn("On the next GPT-Live phone call, I'll use Arbor", say)
        self.assertNotIn("OpenAI Realtime", say)
        self.assertEqual(c.ws.sent[0]["type"], "delegation.context.append")
        self.assertEqual(c.ws.sent[0]["delegation_item_id"], "item_1")

    def test_delegation_first_waits_for_its_own_finalized_turn(self):
        c, d = self.call()
        c.receive(delegation("item_1", "Change the voice pace: faster.", "u1"))
        self.assertFalse(self.voices.exists())  # nothing written from the paraphrase while waiting
        c.receive(turn("user", "Talk faster.", "u1"))
        self.assertEqual(self.saved()["bidi"]["speed"], 1)
        self.assertIn("On the next GPT-Live phone call, I'll talk a little faster.", self.spoken(c)[0])
        self.assertEqual(d.delegations, [])

    def test_missing_transcript_never_writes(self):
        c, d = self.call()
        c.receive(delegation("item_1", "Use Arbor voice", "u9"))
        FakeTimer.fire_all()  # no turn.done for u9 ever arrived
        self.assertFalse(self.voices.exists())
        self.assertEqual(self.spoken(c), ['"Agent Final Message":\n\n' + bidi_voice.NOT_CONFIRMED])
        self.assertEqual(d.delegations, [])

    def test_unbound_delegation_never_writes(self):
        c, d = self.call()
        c.receive(turn("user", "Use Arbor.", "u1"))
        c.receive(delegation("item_1", "Use Arbor.", None))  # no user_bidi_turn_id: cannot bind
        self.assertIn("couldn't confirm", self.spoken(c)[0])
        FakeTimer.fire_all()  # the transcript's own grace receipt still runs from Kevin's words
        self.assertEqual(self.saved()["bidi"]["voice"], "arbor")

    def test_stale_transcript_from_an_older_turn_never_writes(self):
        c, d = self.call()
        c.receive(turn("user", "Use Arbor.", "u1"))
        c.voice_gate.pending.pop("u1").cancel()  # suppose the grace receipt has not fired yet
        c.receive(turn("user", "What's on my calendar?", "u2"))
        c.receive(delegation("item_1", "Switch voice to Arbor", "u1"))
        self.assertFalse(self.voices.exists())
        self.assertIn("couldn't confirm", self.spoken(c)[0])

    def test_matching_turn_that_is_not_a_voice_command_routes_normally(self):
        c, d = self.call()
        c.receive(delegation("item_1", "Change the voice memo app settings", "u1"))
        c.receive(turn("user", "Open the voice memo app settings.", "u1"))
        self.assertEqual(d.delegations, [("item_1", "Change the voice memo app settings")])
        self.assertFalse(self.voices.exists())
        self.assertEqual(self.spoken(c), [])

    def test_ordinary_delegations_are_not_held(self):
        c, d = self.call()
        c.receive(delegation("item_1", "Open Spotify", "u1"))
        self.assertEqual(d.delegations, [("item_1", "Open Spotify")])
        c.receive(turn("user", "open spotify", "u1"))
        self.assertEqual(FakeTimer.made, [])

    def test_no_delegation_still_gets_one_receipt_and_one_write(self):
        c, d = self.call()
        c.receive(turn("user", "Be more casual.", "u1"))
        c.receive(turn("assistant", "Sure.", "a1"))
        FakeTimer.fire_all()
        self.assertEqual(self.saved()["bidi"]["style"], ["casual"])
        self.assertEqual(c.ws.sent[-1]["type"], "session.context.append")
        self.assertIn("On the next GPT-Live phone call, I'll sound casual.", self.spoken(c)[-1])
        c.receive(delegation("item_late", "Be more casual", "u1"))  # a late duplicate repeats, never re-applies
        self.assertEqual(len(self.saved()["bidi"]["history"]), 1)
        self.assertEqual(len(self.spoken(c)), 2)
        self.assertTrue(c.delegated())  # missed-delegation recovery will not send it to Hermes

    def test_acknowledgement_recovery_does_not_route_a_voice_command_to_hermes(self):
        c, d = self.call()
        c.receive(turn("user", "Talk slower.", "u1"))
        with patch.object(live.threading, "Timer", FakeTimer):
            c.receive(turn("assistant", "On it.", "a1"))
        FakeTimer.fire_all()
        self.assertEqual(d.delegations, [])
        self.assertEqual(self.saved()["bidi"]["speed"], -1)

    # -- owner only, supported only ---------------------------------------------------------------
    def test_guest_identity_never_writes(self):
        guest = "z0bridge:dev_0123456789abcdef:cred_0123456789abcdef"
        c, d = self.call(device=guest, client="lawnchair")
        c.receive(turn("user", "Use Arbor.", "u1"))
        c.receive(delegation("item_1", "Use Arbor voice", "u1"))
        self.assertFalse(self.voices.exists())
        self.assertIn("Only Kevin's paired phone", self.spoken(c)[0])
        self.assertFalse(voice_route("POST", "/v1/voice/preview"))  # identity route cannot fetch samples

    def test_unsupported_preferences_are_declined_without_a_write(self):
        c, d = self.call()
        for i, words in enumerate(("Be more concise.", "Use the clip I sent.", "Undo that voice change.",
                                   "Don't read ID numbers to me.")):
            c.receive(turn("user", words, f"u{i}"))
            c.receive(delegation(f"item_{i}", "voice preference: " + words, f"u{i}"))
        self.assertFalse(self.voices.exists())
        self.assertEqual(len(self.spoken(c)), 4)
        self.assertTrue(all("isn't supported here" in s for s in self.spoken(c)))

    def test_desktop_setter_is_still_refused_on_a_bidi_session(self):
        sid = self.session()["session_id"]
        result = self.store.tool(self.device, "set_voice_preference",
                                 {"session_id": sid, "arguments": {"request": "use Marin"}})
        self.assertFalse(result["ok"])
        self.assertFalse(self.voices.exists())

    # -- reconnect honours preset, pace and style; current call untouched ---------------------
    def test_next_call_uses_preset_pace_and_style_and_current_call_is_unchanged(self):
        signaled = []

        def signal(offer, instructions, voice, *_):
            signaled.append((voice, instructions))
            return "v=0 answer", "rtc_unit%d" % len(signaled)

        calls = live.LiveCalls(self.store, delegator=RecordingDelegator(), signaler=signal, access=fake_token)
        first = self.session()["session_id"]
        with patch.object(live.LiveCall, "start"):
            opened = calls.open(self.device, {"session_id": first, "sdp": "v=0 offer"})
        self.assertEqual((opened["voice"], signaled[0][0]), ("sol", "sol"))
        current = calls.get(first)
        current.ws = FakeSocket([])
        current.voice_gate.timer = FakeTimer
        for i, words in enumerate(("Use Arbor.", "Talk faster.", "Be more casual.")):
            current.receive(turn("user", words, f"u{i}"))
            current.receive(delegation(f"item_{i}", words, f"u{i}"))
        # The live call got receipts only: no session.update, no voice change on this call.
        self.assertTrue(all(m["type"] == "delegation.context.append" for m in current.ws.sent))
        self.assertEqual(current.voice, "sol")
        nxt = self.session()
        self.assertEqual(nxt["voice"], "arbor")
        with patch.object(live.LiveCall, "start"):
            again = calls.open(self.device, {"session_id": nxt["session_id"], "sdp": "v=0 offer"})
        self.assertEqual((again["voice"], signaled[1][0]), ("arbor", "arbor"))
        self.assertIn("speak a little faster than your default pace; sound casual", signaled[1][1])
        self.assertNotIn("faster than your default", signaled[0][1])

    def test_saved_preset_wins_over_deployment_default(self):
        bidi_voice.prefs().save(lambda doc: {**doc, "bidi": {"voice": "cove"}})
        with patch.dict(os.environ, {"Z0LIVE_LIVE_VOICE": "vale"}):
            self.assertEqual(live.voice(), "cove")
        self.voices.write_text("{not json")
        with patch.dict(os.environ, {"Z0LIVE_LIVE_VOICE": "vale"}):
            self.assertEqual(live.voice(), "vale")  # unreadable store never blocks a call

    # -- transport scope: desktop and phone settings never cross ------------------------------------
    DESKTOP = {"guest": {"voice": "maple"},
               "primary": {"voices": {"realtime": "coral", "gpt-live": "juniper", "grok": "ara"}, "speed": 2,
                           "style": ["formal"], "length": "concise", "rules": ["don't read ID numbers to me"],
                           "history": [{"said": "Switch to a deeper voice.", "by": "voice"}]}}

    def seed_desktop(self):
        self.voices.write_text(json.dumps(self.DESKTOP))

    def test_desktop_settings_do_not_change_the_next_bidi_call(self):
        # What a desktop "deeper" / "talk much faster" / "be more formal" / "be concise" leaves behind.
        self.seed_desktop()
        with patch.dict(os.environ, {"Z0LIVE_LIVE_VOICE": "vale"}):
            self.assertEqual(live.voice(), "vale")  # not the desktop GPT-Live pick (juniper)
        self.assertEqual(live.voice(), "sol")
        self.assertEqual(bidi_voice.next_call_note(), "")  # no desktop pace, style, length or rules
        self.assertEqual(self.session()["voice"], "sol")

    def test_desktop_setter_write_does_not_reach_bidi(self):
        p = bidi_voice.prefs()
        for words in ("Switch to a deeper voice.", "Talk faster.", "Be more casual.", "Be concise."):
            p.apply(words, "realtime", path=self.voices)
        self.assertEqual(p.voice("gpt-live", self.voices), "arbor")  # desktop store does hold a GPT-Live pick
        self.assertEqual((live.voice(), bidi_voice.next_call_note()), ("sol", ""))
        self.assertNotIn("bidi", self.saved())

    def test_bidi_set_writes_no_other_engine_and_leaves_primary_byte_identical(self):
        self.seed_desktop()
        c, d = self.call()
        for i, words in enumerate(("Switch to a deeper voice.", "Talk faster.", "Be more casual.")):
            c.receive(turn("user", words, f"u{i}"))
            c.receive(delegation(f"item_{i}", words, f"u{i}"))
        doc = self.saved()
        self.assertEqual(doc["primary"], self.DESKTOP["primary"])
        self.assertEqual(doc["guest"], self.DESKTOP["guest"])
        self.assertEqual({k: doc["bidi"][k] for k in ("voice", "speed", "style")},
                         {"voice": "arbor", "speed": 1, "style": ["casual"]})
        self.assertFalse(set(doc["bidi"]) & {"voices", "length", "rules"})  # no Realtime/Grok picks, no length
        self.assertTrue(all(s.startswith('"Agent Final Message":\n\nOn the next GPT-Live phone call, ')
                            for s in self.spoken(c)))

    def test_bidi_reset_keeps_desktop_length_rules_and_realtime_voice(self):
        self.seed_desktop()
        c, d = self.call()
        c.receive(turn("user", "Use Cove.", "u0"))
        c.receive(delegation("item_0", "Use Cove", "u0"))
        c.receive(turn("user", "Talk slower.", "u1"))
        c.receive(delegation("item_1", "Talk slower", "u1"))
        self.assertEqual(live.voice(), "cove")
        c.receive(turn("user", "Restore your default voice.", "u2"))
        c.receive(delegation("item_2", "Restore default voice", "u2"))
        doc = self.saved()
        self.assertEqual(doc["primary"], self.DESKTOP["primary"])  # coral, concise, the ID-number rule all kept
        self.assertFalse(set(doc["bidi"]) & {"voice", "speed", "style"})
        self.assertEqual(doc["bidi"]["history"][-1]["said"], "Restore your default voice.")
        self.assertEqual((live.voice(), bidi_voice.next_call_note()), ("sol", ""))
        say = self.spoken(c)[-1]
        self.assertIn("On the next GPT-Live phone call, I'll use Sol at the usual pace and style.", say)
        self.assertIn("Desktop voice settings didn't change.", say)
        p = bidi_voice.prefs()
        self.assertEqual((p.voice("realtime", self.voices), p.voice("gpt-live", self.voices)), ("coral", "juniper"))

    def test_desktop_reset_and_undo_do_not_touch_bidi(self):
        bidi_voice.prefs().save(lambda doc: {**doc, "bidi": {"voice": "cove", "speed": -1}})
        p = bidi_voice.prefs()
        p.apply("Use Cedar.", "realtime", path=self.voices)
        p.apply("Restore your default voice.", "realtime", path=self.voices)
        p.apply("Undo that voice change.", "realtime", path=self.voices)
        self.assertEqual(self.saved()["bidi"], {"voice": "cove", "speed": -1})
        self.assertEqual(live.voice(), "cove")
        self.assertIn("a little slower", bidi_voice.next_call_note())

    def test_query_reports_only_phone_settings(self):
        self.seed_desktop()
        c, d = self.call()
        c.receive(turn("user", "Which voice are you using?", "u1"))
        c.receive(delegation("item_1", "Which voice?", "u1"))
        say = self.spoken(c)[0]
        self.assertIn("On the next GPT-Live phone call, I'll use Sol.", say)
        self.assertNotIn("formal", say)
        self.assertEqual(self.saved(), self.DESKTOP)  # a query writes nothing

    def test_a_realtime_only_voice_is_refused_on_the_phone(self):
        c, d = self.call()
        c.receive(turn("user", "Use Cedar.", "u1"))
        c.receive(delegation("item_1", "Use Cedar", "u1"))
        self.assertIn("Cedar isn't a phone call voice", self.spoken(c)[0])
        self.assertFalse(self.voices.exists())

    # -- preview --------------------------------------------------------------------------------------
    def test_preview_plays_one_sentence_without_writing_or_touching_the_call(self):
        c, d = self.call(capabilities=["voice_preview"])
        c.receive(turn("user", "Let me hear Cove.", "u1"))
        c.receive(delegation("item_1", "Preview the Cove voice", "u1"))
        self.assertFalse(self.voices.exists())
        self.assertEqual(self.spoken(c), ['"Agent Final Message":\n\nHere\'s Cove.'])
        [item] = [i for i in self.store.inbox(self.device)["messages"] if i["action"] == "voice_preview"]
        self.assertEqual(item["params"], {"voice": "cove", "engine": "gpt-live", "endpoint": "/v1/voice/preview",
                                          "session_id": c.sid})
        clip = self.store.voice_preview(self.device, {"session_id": c.sid, "voice": "cove"})
        with wave.open(io.BytesIO(base64.b64decode(clip["audio_b64"]))) as w:
            self.assertEqual((w.getnchannels(), w.getsampwidth(), w.getframerate()), (1, 2, 48000))
            self.assertEqual(w.readframes(w.getnframes()), PCM48)
        self.assertEqual(self.renders, [("cove", "Hi Kevin, this is Cove, and this is how I sound on a call.")])
        self.assertFalse(self.voices.exists())  # still nothing saved
        with self.assertRaises(LookupError):  # one grant per spoken request
            self.store.voice_preview(self.device, {"session_id": c.sid, "voice": "cove"})
        self.assertEqual(live.voice(), "sol")

    def test_preview_on_a_client_without_a_player_is_honest(self):
        c, d = self.call()
        c.receive(turn("user", "Let me hear Cove.", "u1"))
        c.receive(delegation("item_1", "Preview the Cove voice", "u1"))
        self.assertIn("can't play samples yet", self.spoken(c)[0])
        self.assertEqual([i for i in self.store.inbox(self.device)["messages"] if i["action"] == "voice_preview"], [])
        with self.assertRaises(LookupError):
            self.store.voice_preview(self.device, {"session_id": c.sid, "voice": "cove"})


if __name__ == "__main__":
    unittest.main()
