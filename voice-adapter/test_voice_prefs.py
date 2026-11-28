"""voice_prefs: spoken voice preferences replayed from the owner's phrasing; persistence, receipts, call wiring."""
import asyncio
from fractions import Fraction
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import voice_prefs as vp  # noqa: E402

# The owner's own phrasings for this feature (call 11-28) and close variants.
REPLAY = [
    ("Can we switch your voice to a guy's voice", {"kind": "set", "desc": "guy"}),
    ("[chuckle Can we switch your voice to a guy's voice", {"kind": "set", "desc": "guy"}),
    ("switch to a deeper voice", {"kind": "set", "desc": "deeper"}),
    ("talk faster", {"kind": "set", "speed": 1}),
    ("be more casual", {"kind": "set", "style": "casual"}),
    ("use the clip I sent", {"kind": "clip"}),
    ("Hey, don't read ID numbers to me because that is useless.", {"kind": "set", "rule": "don't read ID numbers to me"}),
    ("talk less", {"kind": "set", "length": "concise"}),
    ("be more thorough", {"kind": "set", "length": "thorough"}),
    ("be concise", {"kind": "set", "length": "concise"}),
    ("talk more in general", {"kind": "set", "length": "thorough"}),
    ("keep it short from now on", {"kind": "set", "length": "concise"}),
    ("Use Cedar", {"kind": "set", "name": "cedar"}),
    ("switch your voice to cove", {"kind": "set", "name": "cove"}),
    ("let me hear cove", {"kind": "preview", "name": "cove", "desc": None}),
    ("I'd like to hear Cove, please", {"kind": "preview", "name": "cove", "desc": None}),
    ("what does spruce sound like", {"kind": "preview", "name": "spruce", "desc": None}),
    ("preview a deeper voice", {"kind": "preview", "name": None, "desc": "deeper"}),
    ("preview", {"kind": "preview", "name": None, "desc": None, "pending": True}),
    ("slow down a bit", {"kind": "set", "speed": -1}),
    ("talk a lot slower", {"kind": "set", "speed": -2}),
    ("normal speed please", {"kind": "set", "speed": "normal"}),
    ("stop saying on it", {"kind": "set", "rule": "don't say on it"}),
    ("never read UUIDs out loud", {"kind": "set", "rule": "never read UUIDs out loud"}),
    ("go back to your normal voice", {"kind": "reset"}),
    ("undo that voice change", {"kind": "undo"}),
    ("what voice are you using", {"kind": "query"}),
    ("change your voice", {"kind": "choose"}),
    ("use a female voice", {"kind": "set", "desc": "female"}),
]
# Not voice preferences: the feature described, lanes, other bots, and long turns that only mention voice or speed.
NOT_COMMANDS = [
    "Like let's say I want you to talk faster",
    "if I say something like, hey, don't read ID numbers to me, that should be a saved preference",
    "can we get a voice preference system hooked up so I can change your voice from conversation",
    "drop the sol lanes",
    "add two opus lanes",
    "use sol lanes for voice",
    "ask the pc bot to change the voice settings",
    "spin up a hundred cloud servers and use all of them to speed up and maximize concurrency please",
    "Yeah, man, it has to be that adapter, because it got slower after we added the second voice",
    "I had the idea of making a digital twin of him or a clone of him using his voice",
    "is it best oriented to capturing my voice in an effective way",
    "does live voice mode work",
    "how many lanes are attached to this voice call",
    "why did the live voice model get annoyed",
    "can you set up multiple voices in this call directly",
    "what's the weather",
    "slow down, what did the deploy log say about the release and the restart window this morning",
    "record this call",
    "say more about that",
    "explain more",
    "keep it short, what's on my calendar",
    "don't switch to a deeper voice",
    "the old voice sounded better last week",
    "Can you use the clip I sent to write captions?",
    "use this recording to figure out the voiceover timing",
    "use the sample in the video",
    "use the clip for the film",
    "Can you use the voice recording I sent to preview the captions?",
    "Can you use the clip I sent to make a video about Cedar trees?",
    "Can you use the clip I sent to make a video about Cedar?",
    "use the recording I sent to preview the captions",
    "use the clip I sent to make captions with Cedar",
    "play it",
]
# Non-voice clip turns that must reach ordinary delegation: no preview, no write.
CLIP_DELEGATIONS = [
    "Can you use the voice recording I sent to preview the captions?",
    "Can you use the clip I sent to make a video about Cedar trees?",
    "Use my audio sample to make a video about the cove.",
    "Use my sample to preview the cove captions.",
    "Use Cove as the title of the film.",
    "Preview Cedar captions.",
    "Can you preview the voiceover for the Cove trailer?",
    "Make the video sound warmer with this audio sample.",
]


class CommandTests(unittest.TestCase):
    def test_replay_of_owner_phrasing(self):
        for text, want in REPLAY:
            with self.subTest(text=text):
                self.assertEqual(vp.command(text), want)

    def test_non_commands_never_fire(self):
        for text in NOT_COMMANDS:
            with self.subTest(text=text):
                self.assertIsNone(vp.command(text))


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.file = Path(self.dir.name) / "voices.json"
        self.file.write_text(json.dumps({"guest": "grok"}))

    def run_(self, text, engine="gpt-live", now=1000.0):
        return vp.apply(text, engine, path=self.file, now=now)

    def doc(self):
        return json.loads(self.file.read_text())

    def test_deeper_voice_persists_per_engine_keeps_guest_and_backs_up(self):
        r = self.run_("switch to a deeper voice")
        self.assertTrue(r["ok"])
        self.assertIn("Next call uses Arbor", r["say"])  # the lowest measured GPT-Live voice
        doc = self.doc()
        self.assertEqual(doc["guest"], "grok")  # merged, never overwritten
        self.assertEqual(doc["primary"]["voices"], {"gpt-live": "arbor", "realtime": "cedar", "grok": "rex"})
        self.assertEqual(doc["primary"]["history"][-1]["said"], "switch to a deeper voice")  # verbatim
        backups = list(self.file.parent.glob("voices.json.bak-*-prefs"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(json.loads(backups[0].read_text()), {"guest": "grok"})
        self.assertEqual(vp.voice("gpt-live", self.file), "arbor")
        self.assertEqual(vp.voice("realtime", self.file), "cedar")

    def test_realtime_receipt_names_cedar(self):
        r = self.run_("switch to a deeper voice", engine="realtime")
        self.assertTrue(r["say"].startswith("Next OpenAI Realtime call uses Cedar"))

    def test_named_voice_for_other_engine_is_refused_without_writing(self):
        r = self.run_("use cedar")  # a gpt-realtime voice; the phone call runs GPT-Live
        self.assertFalse(r["ok"])
        self.assertIn("isn't a voice on this engine", r["say"])
        self.assertNotIn("primary", self.doc())

    def test_speed_steps_and_clamps_then_normal(self):
        self.assertIn("a little faster", self.run_("talk faster")["say"])
        self.assertEqual(vp.speed_level(self.file), 1)
        self.run_("talk a lot faster", now=1001)
        self.assertEqual(vp.speed_level(self.file), 2)  # clamped at +2
        self.assertEqual(vp.realtime_speed(self.file), 1.25)
        self.run_("normal speed please", now=1002)
        self.assertEqual(vp.speed_level(self.file), 0)
        self.assertNotIn("speed", self.doc()["primary"])

    def test_rules_dedupe_cap_and_note_stays_bounded(self):
        r = self.run_("don't read ID numbers to me")
        self.assertEqual(r["say"], "Saved: don't read ID numbers to me.")
        self.assertIn("don't read ID numbers to me", r["note"])  # applies now on the live session too
        self.run_("Don't read ID numbers to me!", now=1001)
        self.assertEqual(self.doc()["primary"]["rules"], ["don't read ID numbers to me"])
        for i in range(12):
            self.run_(f"never read ticket {i} numbers aloud", now=1100 + i)
        rules = self.doc()["primary"]["rules"]
        self.assertEqual(len(rules), vp.MAX_RULES)
        self.assertEqual(rules[-1], "never read ticket 11 numbers aloud")  # newest wins
        self.assertLessEqual(len(vp.persona_note(self.file)), vp.NOTE_CHARS)

    def test_length_replaces_the_other(self):
        self.run_("be concise")
        self.run_("be more thorough", now=1001)
        self.assertEqual(self.doc()["primary"]["length"], "thorough")
        self.assertIn("fuller answers", vp.persona_note(self.file))
        self.assertNotIn("short", vp.persona_note(self.file))

    def test_clip_is_saved_honestly_and_voice_unchanged(self):
        r = self.run_("use the clip I sent")
        self.assertFalse(r["ok"])
        self.assertIn("Cloning isn't wired into calls yet", r["say"])
        self.assertEqual(self.doc()["primary"]["clip"]["requested"], "use the clip I sent")
        self.assertEqual(vp.voice("gpt-live", self.file), "sol")

    def test_preview_is_read_only_and_names_the_sentence(self):
        r = self.run_("let me hear cove")
        self.assertEqual(r["preview"]["voice"], "cove")
        self.assertIn("this is Cove", r["preview"]["sentence"])
        self.assertEqual(self.doc(), {"guest": "grok"})

    def test_same_second_writes_each_back_up_exact_prior_state(self):
        self.run_("use Cove")
        before = self.doc()
        self.run_("talk faster")
        backups = sorted(self.file.parent.glob("voices.json.bak-*-prefs"))
        self.assertEqual(len(backups), 2)
        self.assertEqual(json.loads(backups[-1].read_text()), before)

    def test_invalid_primary_is_repaired_without_losing_guest(self):
        self.file.write_text(json.dumps({"guest": "grok", "primary": {"voices": ["broken"], "speed": True}}))
        self.assertEqual(vp.voice("gpt-live", self.file), "sol")
        self.assertEqual(vp.speed_level(self.file), 0)
        self.run_("use Cove")
        self.assertEqual(vp.voice("gpt-live", self.file), "cove")
        self.assertEqual(self.doc()["guest"], "grok")

    def test_verbatim_includes_spacing_and_punctuation(self):
        words = "  Switch to a deeper voice,  please!  "
        self.run_(words)
        self.assertEqual(self.doc()["primary"]["history"][-1]["said"], words)

    def test_reset_and_undo(self):
        self.run_("use spruce voice")
        self.run_("talk faster", now=1001)
        self.assertIn("Next call uses Sol", self.run_("go back to your normal voice", now=1002)["say"])
        self.assertEqual(vp.voice("gpt-live", self.file), "sol")
        self.assertEqual(vp.speed_level(self.file), 0)
        r = self.run_("undo that voice change", now=1003)
        self.assertIn("Undone. Next call uses Spruce", r["say"])
        self.assertEqual(vp.speed_level(self.file), 1)
        self.assertEqual(self.doc()["guest"], "grok")

    def test_unreadable_file_means_defaults(self):
        self.file.write_text("{not json")
        self.assertEqual(vp.voice("gpt-live", self.file), "sol")
        self.file.write_text(json.dumps({"primary": {"voices": {"gpt-live": "siri"}, "speed": 9}}))
        self.assertEqual(vp.voice("gpt-live", self.file), "sol")  # invalid names never reach the provider
        self.assertEqual(vp.speed_level(self.file), 0)

    def test_backups_are_capped(self):
        for i in range(vp.KEEP_BACKUPS + 5):
            self.run_("talk faster" if i % 2 else "talk slower", now=1000 + i)
        self.assertLessEqual(len(list(self.file.parent.glob("voices.json.bak-*-prefs"))), vp.KEEP_BACKUPS)

    def test_guest_merge_helper(self):
        self.run_("use spruce voice")
        vp.set_guest("", self.file)
        self.assertEqual(self.doc()["guest"], "")
        self.assertEqual(vp.voice("gpt-live", self.file), "spruce")


class CallWiringTests(unittest.IsolatedAsyncioTestCase):
    """mobile_live.Call.voice_command and the preview overlay, on a stub call (no network)."""

    async def asyncSetUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.file = Path(self.dir.name) / "voices.json"
        self.file.write_text(json.dumps({"guest": "grok"}))
        env = mock.patch.dict(os.environ, {"Z0LIVE_VOICES_FILE": str(self.file),
                                           "Z0LIVE_VOICE_PREVIEWS": self.dir.name})
        env.start()
        self.addCleanup(env.stop)
        import mobile_live
        self.live = mobile_live

    def stub(self):
        live = self.live
        call = live.Call.__new__(live.Call)
        from collections import Counter
        call.id, call.closed, call.leg = "test-call-0001", False, None
        call.counts = Counter()
        call.spoken, call.notes, call.spawned, call.traced = [], [], [], []
        call.protocol = live.Protocol(host_delegation=True)
        call.speak_for = lambda did, text, lane=False: call.spoken.append(text)
        call.note = lambda text, turn_id=None: call.notes.append(text)
        call.spawn = lambda coro: (call.spawned.append(coro), coro.close())
        call.trace = lambda ev, **d: call.traced.append((ev, d))
        call.profile = "owner"  # an owner call (release: guest-profile calls get no owner features)
        # Release-train commands that run ahead of voice_command in host_delegate; not what these tests cover.
        call.route_readback = lambda did, text: False
        call.join_command = lambda did, request: False
        return call

    async def test_guest_profile_call_never_saves_a_voice_preference(self):
        call = self.stub()
        call.profile = "guest"
        before = self.file.read_text()
        self.assertFalse(call.voice_command("d1", "talk faster"))
        self.assertEqual(getattr(call, "spoken"), [])
        self.assertEqual(self.file.read_text(), before)

    async def test_two_word_preferences_are_not_held_as_release_fragments(self):
        """Release F5 holds <=3-word fragments; a standalone preference must still reach voice_command."""
        for said, check in (("Talk faster.", lambda p: p.get("speed") == 1),
                            ("Use Cove.", lambda p: vp.voice("gpt-live", self.file) == "cove"),
                            ("Be concise.", lambda p: p.get("length") == "concise")):
            with self.subTest(said=said):
                self.file.write_text(json.dumps({"guest": "grok"}))
                call = self.stub()
                call.approvals, call.approval_quiet_until = [], 0
                call.lane_command = lambda did, request: False
                call.bot_ask = mock.Mock(return_value=True)
                did, request = self.queue_turn(call, "d1", said, said)
                self.assertNotIn("d1", call.protocol.held)
                self.assertIsNotNone(request)
                await call.host_delegate(did, request)
                call.bot_ask.assert_not_called()
                self.assertTrue(check(vp.primary(self.file)), vp.primary(self.file))
                self.assertEqual(len(getattr(call, "spoken")), 1)
        for said in ("Cedar.", "Faster.", "Yeah."):  # bare words stay fragments: held, nothing saved
            with self.subTest(said=said):
                call = self.stub()
                before = self.file.read_bytes()
                self.assertEqual(self.queue_turn(call, "d1", said, said), ("d1", None))
                self.assertIn("d1", call.protocol.held)
                self.assertEqual(self.file.read_bytes(), before)

    async def test_voice_request_is_answered_saved_and_not_sent_to_hermes(self):
        call = self.stub()
        self.assertTrue(call.voice_command("d1", "Can we switch your voice to a guy's voice"))
        self.assertEqual(call.spoken, ["Next call uses Cove, composed and direct. Want to hear it? Say preview."])
        self.assertEqual(json.loads(self.file.read_text())["primary"]["voices"]["gpt-live"], "cove")
        self.assertEqual(json.loads(self.file.read_text())["guest"], "grok")
        # The same words delegated again within 20 s are swallowed, not applied twice.
        self.assertTrue(call.voice_command("d2", "Can we switch your voice to a guy's voice"))
        self.assertEqual(len(call.spoken), 1)
        self.assertFalse(call.voice_command("d3", "what's on my calendar"))

    async def test_pace_and_rules_apply_now_as_a_note(self):
        call = self.stub()
        call.voice_command("d1", "Hey, don't read ID numbers to me because that is useless.")
        self.assertEqual(call.spoken, ["Saved: don't read ID numbers to me."])
        self.assertIn("don't read ID numbers to me", call.notes[-1])
        call.voice_command("d2", "talk faster")
        self.assertIn("a little faster", call.notes[-1])

    def queue_turn(self, call, did, spoken, delegated):
        p = call.protocol
        p.from_provider({"type": "turn.created", "turn": {"role": "user"}})
        p.from_provider({"type": "delegation.created", "item": {"target": "client", "id": did,
                         "content": [{"text": delegated}]}})
        p.from_provider({"type": "turn.done", "turn": {"role": "user", "transcript": spoken}})
        return p.pending_host.pop(0)

    async def test_matching_turn_is_verbatim_even_with_paraphrase_and_later_turn(self):
        call = self.stub()
        call.approvals, call.approval_quiet_until = [], 0
        call.lane_command = lambda did, request: False
        call.bot_ask = mock.Mock(return_value=True)
        words = "Can we switch your voice to a guy’s  voice?"
        first = self.queue_turn(call, "d1", words, "switch your voice to Cove")
        second = self.queue_turn(call, "d2", "Talk faster, please!", "increase the speaking pace")
        # The voice preference handler may execute after another turn was already received.
        await call.host_delegate(*first)
        await call.host_delegate(*second)
        self.assertEqual([h["said"] for h in vp.primary(self.file)["history"]], [words, "Talk faster, please!"])

    async def test_only_voice_clip_shorthand_is_intercepted(self):
        call = self.stub()
        call.approvals, call.approval_quiet_until = [], 0
        call.lane_command = lambda did, request: False
        call.bot_ask = mock.Mock(return_value=True)  # next routing stage; no external work
        captions = "Can you use the clip I sent to write captions?"
        await call.host_delegate(*self.queue_turn(call, "d1", captions, "use the clip I sent"))
        call.bot_ask.assert_called_once()
        self.assertIn("write captions", call.bot_ask.call_args.args[1])
        self.assertEqual(vp.primary(self.file), {})
        call.bot_ask.reset_mock()
        await call.host_delegate(*self.queue_turn(call, "d2", "Use the clip I sent.", "use my voice memo"))
        call.bot_ask.assert_not_called()
        self.assertEqual(vp.primary(self.file)["clip"]["requested"], "Use the clip I sent.")

    async def test_non_voice_clip_turns_reach_ordinary_delegation(self):
        for said in CLIP_DELEGATIONS:
            with self.subTest(said=said):
                call = self.stub()
                call.approvals, call.approval_quiet_until = [], 0
                call.lane_command = lambda did, request: False
                call.bot_ask = mock.Mock(return_value=True)  # next routing stage; no external work
                before = self.file.read_bytes()
                queued = self.queue_turn(call, "d1", said, said)
                if "d1" in call.protocol.held:
                    # Release F5: a short fragment ("Preview Cedar captions.") is held before delegation and never
                    # reaches host_delegate; it must not bind preference words or touch the store either.
                    self.assertEqual(queued, ("d1", None))
                    self.assertNotIn("d1", call.protocol.preference_sources)
                    self.assertEqual(self.file.read_bytes(), before)
                    continue
                await call.host_delegate(*queued)
                self.assertEqual((call.bot_ask.call_count, self.file.read_bytes(), getattr(call, "spawned")), (1, before, []))
                call.bot_ask.assert_called_once_with("d1", said)
                self.assertEqual(call.spoken, [])

    async def test_media_speed_delegates_but_speaking_pace_saves(self):
        call = self.stub()
        call.approvals, call.approval_quiet_until = [], 0
        call.lane_command = lambda did, request: False
        call.bot_ask = mock.Mock(return_value=True)
        before = self.file.read_bytes()
        for i, said in enumerate(("Use my audio sample to make the video go faster.",
                                  "Read faster versions of that article.", "Speed up the video.")):
            with self.subTest(said=said):
                call.bot_ask.reset_mock()
                did = f"m{i}"
                await call.host_delegate(*self.queue_turn(call, did, said, said))
                call.bot_ask.assert_called_once_with(did, said)
                self.assertEqual(self.file.read_bytes(), before)
                self.assertEqual((getattr(call, "spoken"), getattr(call, "spawned")), ([], []))
        call.bot_ask.reset_mock()
        await call.host_delegate(*self.queue_turn(call, "pace", "Talk faster.", "increase speaking pace"))
        call.bot_ask.assert_not_called()
        self.assertEqual(vp.primary(self.file)["speed"], 1)
        self.assertEqual(vp.primary(self.file)["history"][-1]["said"], "Talk faster.")

    async def test_only_standalone_call_preferences_can_mutate_the_store(self):
        vp.apply("Use Cove", path=self.file)
        vp.apply("Talk faster", path=self.file)
        before = self.file.read_bytes()
        backups = set(self.file.parent.glob("voices.json.bak-*-prefs"))
        media = (
            ("Can you restore the original voice in the video edit?", "Restore your default voice."),
            ("Can you undo the voice change in the video edit?", "Undo that voice change."),
            ("Make the narration less wordy in the video edit.", "Be concise."),
            ("Be concise in the release notes.", "Be concise."),
            ("Keep it short from now on in every trailer.", "Keep it short from now on."),
            ("Update the script so we never read ticket numbers out loud.", "Never read ticket numbers out loud."),
            ("Never say the title in the trailer.", "Never say the title out loud."),
            ("Change your voice to Cove in the trailer.", "Switch your voice to Cove."),
            ("Tell me what voice the narrator is using.", "What voice are you using?"),
        )
        for i, (said, paraphrase) in enumerate(media):
            with self.subTest(said=said):
                call = self.stub()
                call.approvals, call.approval_quiet_until = [], 0
                call.lane_command = mock.Mock(return_value=False)
                call.bot_ask = mock.Mock(return_value=True)
                did = f"edit{i}"
                await call.host_delegate(*self.queue_turn(call, did, said, paraphrase))
                self.assertEqual(self.file.read_bytes(), before)
                self.assertEqual(set(self.file.parent.glob("voices.json.bak-*-prefs")), backups)
                call.bot_ask.assert_called_once()
                routed_id, routed_text = call.bot_ask.call_args.args
                self.assertEqual(routed_id, did)
                self.assertIn(said, routed_text)
                self.assertEqual((getattr(call, "spoken"), getattr(call, "spawned")), ([], []))

    async def test_standalone_reset_undo_length_and_rule_keep_the_final_words(self):
        vp.apply("Use Cove", path=self.file)
        call = self.stub()
        call.approvals, call.approval_quiet_until = [], 0
        call.lane_command = mock.Mock(return_value=False)
        call.bot_ask = mock.Mock(return_value=True)
        for i, (said, key, expected) in enumerate((
            ("Restore your default voice.", "voice", "sol"),
            ("Undo that voice change.", "voice", "cove"),
            ("Could you be concise, please?", "length", "concise"),
            ("Never read ticket numbers out loud.", "rules", ["never read ticket numbers out loud"]),
        )):
            with self.subTest(said=said):
                await call.host_delegate(*self.queue_turn(call, f"pref{i}", said, "adjust preferences"))
                pref = vp.primary(self.file)
                actual = vp.voice("gpt-live", self.file) if key == "voice" else pref[key]
                self.assertEqual(actual, expected)
                self.assertEqual(pref["history"][-1]["said"], said)
        call.bot_ask.assert_not_called()
        self.assertEqual(len(getattr(call, "spoken")), 4)

    async def test_model_wording_cannot_intercept_explicit_non_voice_clip_turn(self):
        # The adapter transcript is explicit and non-voice; the model's shorthand paraphrase must not win.
        call = self.stub()
        call.approvals, call.approval_quiet_until = [], 0
        call.lane_command = lambda did, request: False
        call.bot_ask = mock.Mock(return_value=True)
        said = "Can you use the clip I sent to make a video about Cedar trees?"
        await call.host_delegate(*self.queue_turn(call, "d1", said, "use the clip I sent"))
        call.bot_ask.assert_called_once()
        self.assertEqual(vp.primary(self.file), {})

    async def test_missing_transcript_does_not_save_model_supplied_clip_words(self):
        call = self.stub()
        call.approvals, call.approval_quiet_until = [], 0
        call.lane_command = lambda did, request: False
        call.bot_ask = mock.Mock(return_value=True)
        await call.host_delegate(*self.queue_turn(call, "d1", "", "use the clip I sent"))
        call.bot_ask.assert_called_once()
        self.assertEqual(vp.primary(self.file), {})

    async def test_preview_spawns_playback(self):
        call = self.stub()
        call.approvals, call.approval_quiet_until = [], 0
        call.lane_command = mock.Mock(return_value=False)
        call.bot_ask = mock.Mock(return_value=True)
        before = self.file.read_bytes()
        await call.host_delegate(*self.queue_turn(call, "d1", "Let me hear Cove.", "preview Cove"))
        self.assertEqual(call.spoken, ["Here's Cove."])
        self.assertEqual(len(call.spawned), 1)
        call.bot_ask.assert_not_called()
        self.assertEqual(self.file.read_bytes(), before)

    async def test_call_uses_saved_voice_and_persona_note(self):
        vp.apply("use spruce voice", path=self.file)
        vp.apply("be concise", path=self.file, now=2000)
        self.assertEqual(vp.voice("gpt-live"), "spruce")
        self.assertIn("keep answers short", vp.persona_note())

    async def test_preview_overlay_swaps_frames_then_passes_through(self):
        import av
        import voice_preview

        class Source:
            def __init__(self):
                self.n = 0

            async def recv(self):
                frame = av.AudioFrame(format="s16", layout="mono", samples=960)
                frame.planes[0].update(b"\x01\x00" * 960)
                frame.sample_rate, frame.pts, frame.time_base = 48000, self.n, Fraction(1, 48000)
                self.n += 960
                return frame

            def stop(self):
                pass

        overlay = voice_preview.PreviewOverlay(Source())
        self.assertEqual(bytes((await overlay.recv()).planes[0])[:2], b"\x01\x00")  # passthrough
        overlay.play(b"\x07\x00" * 1500)  # 1.5 frames of preview
        self.assertEqual(bytes((await overlay.recv()).planes[0])[:2], b"\x07\x00")
        second = bytes((await overlay.recv()).planes[0])
        self.assertEqual(second[:2], b"\x07\x00")
        self.assertEqual(second[-2:], b"\x00\x00")  # padded tail
        self.assertFalse(overlay.playing)
        self.assertEqual(bytes((await overlay.recv()).planes[0])[:2], b"\x01\x00")
        overlay.play(b"\x07\x00" * 1500)
        overlay.cancel()
        self.assertEqual(bytes((await overlay.recv()).planes[0])[:2], b"\x01\x00")

    async def test_preview_wav_roundtrip_and_trim(self):
        import voice_preview
        pcm = bytes(48000) + (b"\x00\x10" * 4800) + bytes(48000)
        out = Path(self.dir.name) / "x.wav"
        voice_preview.write_wav(out, voice_preview.trim(pcm))
        got = voice_preview.read_wav(out)
        self.assertLess(len(got), len(pcm))
        self.assertGreaterEqual(len(got), 4800 * 2)


class SurfacesTests(unittest.TestCase):
    """The Hermes plugin (guest write merges; voice words via z0live_configure) and desktop set_voice_preference."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.file = Path(self.dir.name) / "voices.json"

    def test_plugin_guest_write_keeps_primary_voice_and_voice_words_apply(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("_z0live_plugin_under_test",
                                                      Path(__file__).resolve().parents[1] / "__init__.py")
        plugin = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(plugin)
        cfg = {**plugin.DEFAULTS, "voices_file": str(self.file), "lanes_file": str(Path(self.dir.name) / "lanes.json")}
        configure = plugin.make_configure(cfg.get)
        out = json.loads(configure({"voice": "switch to a deeper voice"}))
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["applied"]["voice"]["voice"], "arbor")
        json.loads(configure({"guest": "grok"}))
        doc = json.loads(self.file.read_text())
        self.assertEqual((doc["guest"], doc["primary"]["voices"]["gpt-live"]), ("grok", "arbor"))
        self.assertIn("error", json.loads(configure({"voice": "what's the weather"})))
        status = json.loads(plugin.make_status(cfg.get)({}))
        self.assertEqual(status["voice"]["next_call"]["gpt-live"], "arbor")

    def test_desktop_tool_and_mint_voice(self):
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "desktop"))
        with mock.patch.dict(os.environ, {"Z0LIVE_VOICES_FILE": str(self.file)}):
            from z0live_desktop import core
            names = [t["name"] for t in core.builtin_tools()]
            self.assertIn("set_voice_preference", names)
            self.assertLess(names.index("set_voice_preference"), names.index("configure_lanes") + 1)
            prefs = core._voice_prefs()
            self.assertEqual(core.session_voice()[0], "marin")
            store = core.Store(self.dir.name)
            device = store.authenticate(store.pair("fixture phone"))
            now = time.time()
            with store.connect() as db:
                db.execute("INSERT INTO sessions(id,device,client,created,updated,context,tools,ended) "
                           "VALUES(?,?,'lawnchair',?,?,'{}','[]',0)", ("prefs-session", device, now, now))
            def tool(words):
                item = "item_" + str(len(words))
                store.add_events(device, [{"session_id": "prefs-session", "type": "user_transcript",
                    "text": words, "data": {"event_id": "realtime-final:" + item, "final": True}}])
                return store.tool(device, "set_voice_preference", {
                    "session_id": "prefs-session", "input_item_id": item, "arguments": {"request": words}})
            result = tool("switch to a deeper voice")
            self.assertTrue(result["say"].startswith("Next OpenAI Realtime call uses Cedar"), result)
            self.assertTrue(tool("talk faster")["ok"])
            self.assertFalse(tool("use the clip I sent")["ok"])
            self.assertEqual(prefs.primary(self.file)["clip"]["requested"], "use the clip I sent")
            voice, speed, note = core.session_voice()
            self.assertEqual((voice, speed), ("cedar", 1.12))
            self.assertIn("faster", note)


if __name__ == "__main__":
    unittest.main()
