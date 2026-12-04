"""Intent loop (Grok intent manager <-> Hermes chief of staff), two bounded rounds. No network, no live call.

ISOLATED CALL HARNESS: CallHarness runs the real Call loop methods, the real GuestVoice and the real speak_for with
scripted provider events and a stubbed Hermes. It is never a live call. Set INTENT_LOOP_HARNESS_OUT=<dir> to keep its
trace and the published round record as evidence.
"""
import asyncio
from collections import deque
import json
import os
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

import guest_voice
import intent_loop
import intent_loop_accept
import live_status
import mobile_live

CARD_A, CARD_B = "t_aaaa1111", "t_bbbb2222"


def verifier(known):
    return lambda card: ({"card": card, "verified": True, "status": known[card], "title": "x", "read_at": 1.0}
                         if card in known else {"card": card, "verified": False, "error": "not_on_board"})


class LoopUnitTest(unittest.TestCase):
    def setUp(self):
        self.events = []
        self.loop = intent_loop.IntentLoop("hermes-subscription-0123456789abcdef", lambda ev, **kw: self.events.append(
            (ev, kw)), verifier({CARD_A: "running", CARD_B: "done"}))

    def kinds(self):
        return [e for e, _ in self.events]

    def test_two_rounds_then_done_and_no_third(self):
        self.assertEqual(self.loop.owner_said("Grok, run the intent loop with Hermes")[0][0], "grok_note")
        [(act, req)] = self.loop.grok_said("Ship one money loop first. Everything else waits.")
        self.assertEqual(act, "hermes_request")
        self.assertIn("il-01234567-r1", req)
        self.assertIn("exactly ONE kanban card", req)
        [(act, _)] = self.loop.hermes_answered(f"Card {CARD_A} is running and serves it. Also see {CARD_B}.")
        self.assertEqual(act, "grok_turn")
        r1 = self.loop.rounds[0]
        self.assertEqual((r1.card, r1.receipt["status"]), (CARD_A, "running"))  # one card: the first named
        [(act, _)] = self.loop.grok_said("Accept. That card serves the money loop.")
        self.assertEqual(act, "grok_turn")  # asks Grok for round 2's priority
        self.loop.grok_said("Cut the queue the owner triages to ten cards.")
        self.loop.hermes_answered(f"{CARD_B} is done: the queue is capped.")
        [(act, text)] = self.loop.grok_said("Redirect: prove it on the TV instead.")
        self.assertEqual(act, "primary_note")
        self.assertIn("finished its 2 rounds", text)
        self.assertEqual([r.id for r in self.loop.rounds], ["il-01234567-r1", "il-01234567-r2"])
        self.assertEqual([r.verdict for r in self.loop.rounds], ["accept", "redirect"])
        self.assertEqual(self.loop.state, "done")
        self.assertEqual(self.loop.grok_said("Next priority: more."), [])  # bounded: nothing past round 2
        self.assertEqual(self.kinds().count("intent_loop.round_opened"), 2)

    def test_redirect_opens_next_round_with_its_priority(self):
        self.loop.owner_said("Grok, be my intent manager")
        self.loop.grok_said("Ship one money loop first.")
        self.loop.hermes_answered(f"{CARD_A} serves it.")
        [(act, req)] = self.loop.grok_said("Redirect. Make the morning digest first.")
        self.assertEqual(act, "hermes_request")
        self.assertIn("il-01234567-r2", req)
        self.assertIn("Redirect. Make the morning digest first.", self.loop.rounds[1].priority)

    def test_unverified_card_never_reaches_grok(self):
        self.loop.owner_said("Grok, intent loop please")
        self.loop.grok_said("Ship one money loop first.")
        self.assertEqual(self.loop.hermes_answered("I made t_deadbeef for it."), [])
        self.assertEqual(self.loop.state, "receipt")
        self.assertEqual(self.loop.hermes_answered("No card yet."), [])  # no id: still waiting
        self.assertIn("intent_loop.receipt_missing", self.kinds())
        self.assertEqual(self.loop.hermes_answered(f"Use {CARD_A}.")[0][0], "grok_turn")

    def test_verdict_must_be_explicit_reprompts_once_then_stops(self):
        self.loop.owner_said("Grok, run the intent loop")
        self.loop.grok_said("Ship one money loop first.")
        self.loop.hermes_answered(f"{CARD_A}.")
        [(act, text)] = self.loop.grok_said("Sounds good to me.")
        self.assertEqual(act, "grok_turn")
        self.assertIn("accept or the word redirect", text)
        [(act, _)] = self.loop.grok_said("Looks fine.")
        self.assertEqual((act, self.loop.state), ("primary_note", "stopped"))

    def test_not_armed_without_the_loop_words_and_owner_can_stop(self):
        self.assertEqual(self.loop.owner_said("Grok, what's your favorite planet?"), [])
        self.assertEqual(self.loop.grok_said("Saturn."), [])
        self.loop.owner_said("Grok, run the intent loop")
        self.loop.owner_said("Grok, stop the loop")
        self.assertEqual(self.loop.state, "stopped")
        self.assertEqual(self.loop.grok_said("Ship one money loop first."), [])

    def test_both_words_first_one_wins(self):
        self.assertEqual(intent_loop.IntentLoop._verdict("Accept. No need to redirect."), "accept")
        self.assertEqual(intent_loop.IntentLoop._verdict("Redirect, I can't accept that."), "redirect")

    def test_read_aloud(self):
        self.assertTrue(intent_loop.read_aloud("card seven six... 76cc93eb is done", "", "t_76cc93eb"))
        answer = "The deploy card for the call fixes finished and was verified on the live service."
        self.assertTrue(intent_loop.read_aloud("The call fixes deploy finished, verified on the service.", answer, "t_x"))
        self.assertFalse(intent_loop.read_aloud("On it, checking now.", answer, "t_76cc93eb"))


class KanbanVerifierTest(unittest.TestCase):
    def test_reads_the_board_read_only(self):
        with tempfile.TemporaryDirectory() as d:
            db = Path(d) / "kanban.db"
            con = sqlite3.connect(db)
            con.execute("create table tasks (id text, title text, assignee text, status text, started_at int, "
                        "created_at int)")
            con.execute("insert into tasks values (?, 'Ship it', 'tek', 'done', 1, 1)", (CARD_A,))
            con.commit()
            con.close()
            verify = intent_loop.kanban_verifier(live_status.kanban_db(db))
            ok = verify(CARD_A)
            self.assertEqual((ok["verified"], ok["status"], ok["assignee"]), (True, "done", "tek"))
            self.assertEqual(verify(CARD_B)["error"], "not_on_board")
        broken = intent_loop.kanban_verifier(lambda: 1 / 0)(CARD_A)
        self.assertEqual((broken["verified"], broken["error"]), (False, "ZeroDivisionError"))


class CallHarness:
    """ISOLATED CALL HARNESS. The real Call loop methods + real GuestVoice + real speak_for; scripted events."""
    intent_loop_event = mobile_live.Call.intent_loop_event
    intent_loop_delegate = mobile_live.Call.intent_loop_delegate
    intent_loop_hold = mobile_live.Call.intent_loop_hold
    speak_for = mobile_live.Call.speak_for
    guest_note = mobile_live.Call.guest_note

    def __init__(self, answers, known, out: Path | None):
        self.id = "hermes-subscription-harness0000000000000000"
        self.closed, self.duplex = False, None
        self.records, self.sent, self.tasks = [], [], set()
        self.protocol = SimpleNamespace(exchanges=deque(maxlen=8), seen=set(),
                                        from_mobile=lambda msg: [msg])
        self.answers = deque(answers)
        self.asked = []
        self.guest = guest_voice.GuestVoice(self, guest_voice.GuestConfig("grok", "Grok", "rex", role="intent-manager"))
        self.guest.ready = True
        self.grok_raw = []

        async def raw(event, **_):
            self.grok_raw.append(event)
        self.guest.raw = raw
        root = (out or Path(tempfile.mkdtemp())) / "intent-loop"
        self.intent_loop = intent_loop.IntentLoop(self.id, self.trace, verifier(known),
                                                  intent_loop.file_publisher(self.id, root), label="isolated-harness")
        self.record_path = root / f"{self.id}.json"

    def trace(self, ev, **kw):
        self.records.append({"t": time.time(), "ev": ev, **kw})

    def send(self, event, to_provider=False, turn_id=None):
        self.sent.append(event)

    def spawn(self, coro):
        task = asyncio.create_task(coro)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        return task

    def refresh_guest_context(self):
        pass

    async def ask_hermes(self, did, request):
        self.asked.append((did, request))
        return self.answers.popleft()


class HarnessTest(unittest.IsolatedAsyncioTestCase):
    async def settle(self, n=8):
        for _ in range(n):
            await asyncio.sleep(0)

    async def grok_speaks(self, call, text):
        g = call.guest
        self.assertTrue(g.asked, "Grok must have been asked before it speaks")
        g.on_event({"type": "response.output_audio_transcript.done", "transcript": text})
        g.played = 48000  # audio reached the phone to its end (the FloorSwitch drained it)
        g.on_event({"type": "response.done", "response": {"status": "completed"}})
        await self.settle()

    async def hermes_reads(self, call, text):
        call.guest.until = 0  # Grok's hold is over
        call.guest.observe({"type": "turn.done", "turn": {"role": "assistant", "transcript": text}}, "")
        await self.settle()

    async def test_two_rounds_both_voices_one_card_each(self):
        out = os.environ.get("INTENT_LOOP_HARNESS_OUT")
        call = CallHarness([f"Card {CARD_A} is running: the Gemma fast lane deploy serves the money loop.",
                            f"Card {CARD_B} is done: the morning digest now lists what needs fifteen minutes."],
                           {CARD_A: "running", CARD_B: "done"}, Path(out) if out else None)
        g = call.guest
        # The owner names Grok and asks for the loop.
        g.observe({"type": "input_transcript.added"}, "Grok, run the intent loop with Hermes.")
        g.observe({"type": "turn.done", "turn": {"role": "user"}}, "Grok, run the intent loop with Hermes.")
        await self.settle()
        self.assertEqual(call.intent_loop.state, "priority")
        notes = [e["item"]["content"][0]["text"] for e in call.grok_raw if e["type"] == "conversation.item.create"]
        self.assertIn("round 1 of 2", notes[-1])
        # Round 1: Grok sets one priority; Hermes runs once; the answer's card is verified; Hermes reads it.
        await self.grok_speaks(call, "Priority one: close one money loop before starting anything new.")
        self.assertEqual([d for d, _ in call.asked], ["il-harness0-r1"])
        self.assertEqual(call.intent_loop.state, "verdict")
        self.assertFalse(g.addressed)  # Grok's verdict waits for Hermes to finish reading the card
        await self.hermes_reads(call, "On it.")  # an ack, not the reading: still waiting
        self.assertFalse(g.addressed)
        await self.hermes_reads(call, "Card aaaa1111 is running: the Gemma fast lane deploy serves the money loop.")
        self.assertTrue(g.asked)
        await self.grok_speaks(call, "Accept. That keeps the money loop first.")
        # Round 2: Grok is prompted for the next priority, then redirects.
        self.assertTrue(g.asked)
        await self.grok_speaks(call, "Priority two: a morning digest that shows what needs fifteen minutes.")
        self.assertEqual([d for d, _ in call.asked], ["il-harness0-r1", "il-harness0-r2"])
        await self.hermes_reads(call, "Card bbbb2222 is done: the morning digest now lists what needs fifteen minutes.")
        await self.grok_speaks(call, "Redirect: show that digest on the TV before calling it done.")
        loop = call.intent_loop
        self.assertEqual(loop.state, "done")
        self.assertEqual([(r.id, r.card, r.receipt["verified"], r.verdict) for r in loop.rounds],
                         [("il-harness0-r1", CARD_A, True, "accept"), ("il-harness0-r2", CARD_B, True, "redirect")])
        record = json.loads(call.record_path.read_text())
        self.assertEqual((record["label"], len(record["rounds"])), ("isolated-harness", 2))
        evs = [r["ev"] for r in call.records]
        for ev in ("intent_loop.armed", "intent_loop.round_opened", "intent_loop.receipt", "intent_loop.primary_read",
                   "intent_loop.verdict", "intent_loop.done", "guest.said", "guest.prompted"):
            self.assertIn(ev, evs)
        self.assertEqual(evs.count("guest.said"), 4)  # priority, verdict, priority, verdict: nothing past round 2
        self.assertEqual(evs.count("delegation.done"), 2)
        if out:
            Path(out, "harness-trace.jsonl").write_text("\n".join(json.dumps(r, default=str) for r in call.records))
        # The live acceptance check: this harness trace never passes; the same events relabelled live, closed after
        # the rounds and with TV + Dash proof naming both round ids, do; proof missing a round id does not.
        with tempfile.TemporaryDirectory() as d:
            harness = Path(d, "h.jsonl")
            harness.write_text("\n".join(json.dumps(r, default=str) for r in call.records + [{"ev": "call.closed"}]))
            tv, dash = Path(d, "tv.log"), Path(d, "dash.log")
            tv.write_text("render il-harness0-r1 il-harness0-r2")
            dash.write_text("dash il-harness0-r1")
            self.assertFalse(intent_loop_accept.check(harness, [tv])["pass"])
            live = Path(d, "live.jsonl")
            live.write_text("\n".join(json.dumps({**r, "label": "live"} if "label" in r else r, default=str)
                                      for r in call.records + [{"ev": "call.closed"}]))
            self.assertTrue(intent_loop_accept.check(live, [tv])["pass"])
            self.assertFalse(intent_loop_accept.check(live, [tv, dash])["pass"])
            self.assertFalse(intent_loop_accept.check(live, [])["pass"])
            early = Path(d, "early.jsonl")  # closed before round 2: fails
            rows = [{**r, "label": "live"} if "label" in r else r for r in call.records]
            cut = next(i for i, r in enumerate(rows) if r.get("round_id") == "il-harness0-r2")
            early.write_text("\n".join(json.dumps(r, default=str) for r in rows[:cut] + [{"ev": "call.closed"}]))
            self.assertFalse(intent_loop_accept.check(early, [tv])["pass"])

    async def test_no_loop_for_the_plain_guest(self):
        call = CallHarness([], {}, None)
        call.intent_loop = None
        call.guest.observe({"type": "input_transcript.added"}, "Grok, run the intent loop.")
        call.guest.observe({"type": "turn.done", "turn": {"role": "user"}}, "Grok, run the intent loop.")
        await self.settle()
        await self.grok_speaks(call, "Priority: money loop.")
        self.assertEqual(call.asked, [])


if __name__ == "__main__":
    unittest.main()
