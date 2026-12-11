"""Replays of tonight's failure shapes through the real adapter (replay.py). Each fixture copies the event order and
timing of a real call; the words are made up, because call transcripts stay off GitHub."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

os.environ.setdefault("HERMES_VOICE_ENGINE", "gpt-live")  # never the owner's lanes config
import replay  # noqa: E402


def turn(t0, t1, role, text, tid):
    return [{"t": t0, "src": "provider", "rx": {"type": "turn.created", "turn": {"id": tid, "role": role,
                                                                                    "transcript": text.split()[0]}}},
            {"t": t1, "src": "provider", "rx": {"type": "turn.done", "turn": {"id": tid, "role": role,
                                                                                 "transcript": text}}}]


def delegation(t, did, text):
    return [{"t": t, "src": "provider", "rx": {"type": "delegation.created", "item": {
        "id": did, "type": "delegation", "target": "client", "content": [{"type": "input_text", "text": text}]}}}]


def hermes(did, work, answer):
    return [{"t": 0, "cost": "hermes", "did": did, "work": work, "answer": answer}]


def lane(did, tier, s, text):
    return [{"t": 0, "cost": "lane", "did": did, "tier": tier, "s": s, "text": text}]


def run(rows):
    import asyncio
    rows = [{"t": 0.5, "src": "provider", "rx": {"type": "session.started"}}] + rows
    return asyncio.run(replay.Replay(rows).run())


@patch("quiet_mode.enabled", lambda: False)  # backward-compatible behavior with the opt-out
class ReplayContract(unittest.TestCase):
    def test_requests_made_while_a_chat_turn_runs_get_one_answer_each(self):
        # 11-20 09:43 call: 11 requests landed while one chat turn ran. Each socket took that turn's one
        # message.complete as its own answer, so one final went to the voice 11 times. Now each runs beside the
        # turn as a background agent and is answered once, by its own answer.
        rows = (turn(5, 10, "user", "What is in the call traces we keep?", "u1") + delegation(9.8, "d1", "call traces")
                + turn(10, 11, "assistant", "On it.", "a1") + hermes("d1", 60, "Each call writes one trace file.")
                + turn(15, 20, "user", "And do we keep the audio too?", "u2") + delegation(19.8, "d2", "audio too")
                + turn(20, 21, "assistant", "Checking.", "a2") + hermes("d2", 30, "The audio is not kept.")
                + turn(28, 30, "user", "Hello, are you there?", "u3") + delegation(29.8, "d3", "Hello")
                + turn(30, 31, "assistant", "Still on it.", "a3") + hermes("d3", 5, "Yes, still here."))
        report = run(rows)
        self.assertEqual(report["duplicate_finals"], {})
        self.assertEqual(report["finals"], 3)
        self.assertEqual(report["backgrounded"], 3)  # task H: every request runs as a background agent (the fast path)
        self.assertEqual(report["held"], [])
        self.assertEqual(report["unanswered"], [])

    def test_a_request_past_the_side_bound_is_queued_not_folded_into_the_running_turn(self):
        # Take 7 of the 11-22 film call, chat path: the owner's long-run ask waited behind a running turn while the voice
        # said "Got it, I'll handle that". With the chat turn and SIDE_MAX background agents busy, the next request
        # was still submitted into the busy chat: the dashboard redirected the running turn, so that request had no
        # answer of its own and the first request was answered with the redirect's words. Now it waits for a free
        # agent, the voice says at once that it is queued and its place in line, and it gets its own answer.
        import mobile_live as live
        rows = (turn(5, 10, "user", "Install every merged build on my phone", "u1") + delegation(9.8, "d1", "install")
                + turn(10, 11, "assistant", "On it.", "a1") + hermes("d1", 120, "Every merged build is on the phone."))
        for i, t in enumerate((20, 30, 40, 50), start=2):
            rows += (turn(t - 5, t, "user", f"Question number {i} about the studio", f"u{i}")
                     + delegation(t - 0.2, f"d{i}", f"question {i}") + turn(t, t + 1, "assistant", "Checking.", f"a{i}")
                     + hermes(f"d{i}", 60 if i < 5 else 5, f"Answer number {i}."))
        with patch.object(live, "SIDE_MAX", 3):  # fixture: d1-d4 fill the chat line (1 + 3 agents), d5 is past it
            report = run(rows)
        self.assertEqual(report["held"], [], "a request past the bound was folded into the running turn")
        self.assertEqual(report["unanswered"], [])
        self.assertEqual(report["backgrounded"], 5, "d5 runs as its own background agent once one is free")
        queued = report["queued_s"]
        self.assertIn("d5", queued, "the voice was never told d5 is queued")
        self.assertLess(queued["d5"], 1.0, "the queued notice is prompt")
        self.assertNotIn("d5", report["receipt_s"], "'still working on it' is not true of a queued request")
        # d5 starts when the first background agent (d2, 60 s from 19.8 s) finishes, and gets its own answer.
        self.assertGreaterEqual(report["own_answer_s"]["d5"], 79.8 - 49.8)
        self.assertEqual(report["answers"]["d1"], "Every merged build is on the phone.")
        self.assertEqual(report["answers"]["d5"], "Answer number 5.")

    def test_side_by_side_requests_with_the_same_answer_are_spoken_once(self):
        rows = (turn(5, 10, "user", "How much disk is free on the studio?", "u1") + delegation(9.8, "d1", "disk")
                + turn(10, 11, "assistant", "On it.", "a1") + hermes("d1", 20, "The Studio has 23 gigabytes free.")
                + turn(15, 20, "user", "Sorry, I mean free space on the studio", "u2") + delegation(19.8, "d2", "free")
                + turn(20, 21, "assistant", "Checking.", "a2") + hermes("d2", 15, "The Studio has 23 gigabytes free."))
        report = run(rows)
        self.assertEqual(report["finals"], 1)
        self.assertEqual(report["duplicate_finals"], {})

    def test_the_request_is_the_callers_whole_utterance_not_the_last_speech_segment(self):
        # 11-20 20:55 call: the provider's delegation carries only its last segment ("Lane", "requirements, and
        # how far we got") and can beat the caller's turn.done by 0.2-0.4 s.
        rows = (turn(258.4, 268.0, "user", "Can you bring up the garden plan and tell me the progress on each one", "u1")
                + delegation(267.8, "d1", "the progress on each one") + hermes("d1", 10, "Two beds are planted.")
                + turn(268.0, 270.6, "assistant", "I'll lay it out.", "a1")
                + turn(300.0, 309.9, "user", "Um, can you give me an update on the bike repair, my major", "u2")
                + turn(309.9, 310.1, "assistant", "Mm-hm.", "a2")
                + turn(310.1, 312.6, "user", "requirements, and how far we got", "u3")
                + delegation(312.2, "d2", "requirements, and how far we got") + hermes("d2", 5, "The chain is fixed.")
                + turn(312.6, 315.4, "assistant", "Sure, pulling it up.", "a3"))
        report = run(rows)
        self.assertEqual(report["fragments"], [])
        sent = [text for _, _, text in self.last_submitted(rows)]
        self.assertIn("bring up the garden plan", sent[0])
        self.assertIn("update on the bike repair", sent[1])
        self.assertIn("how far we got", sent[1])

    def test_two_delegations_inside_one_utterance_are_one_request(self):
        # 11-21 real GPT-Live probe: delegations at 17.2 s and 20.7 s inside one caller turn that ended at 21.4 s.
        rows = (turn(15.5, 21.4, "user", "Can you look at my studio and tell me how much disk space is free right now",
                     "u1")
                + delegation(17.2, "d1", "Can you look at my studio")
                + delegation(20.7, "d2", "and tell me how much disk space is free right now")
                + hermes("d1", 10, "The Studio has 23 gigabytes free.") + hermes("d2", 10, "The Studio has 23 gigabytes free.")
                + turn(21.4, 24.7, "assistant", "Sure, I'll check that quickly.", "a1"))
        sent = self.last_submitted(rows)
        # A background agent's prompt carries the call's context ahead of the request (side_request).
        self.assertEqual([text.rsplit("Request: ", 1)[-1] for _, _, text in sent],
                         ["Can you look at my studio and tell me how much disk space is free right now"])

    def test_only_hermes_answers_the_request(self):
        # 11-20 15:17 call: three lane answers and Hermes landed within 4.4 s; the voice spoke a garbled merge
        # and the listener asked "can you repeat the question, you kinda cut off".
        rows = (turn(25.0, 33.6, "user", "He is an intern, ask him an easy first question about the dashboard", "u1")
                + turn(33.6, 33.8, "assistant", "Mm-hm.", "a1") + delegation(34.4, "d1", "ask him an easy question")
                + lane("d1", "medium", 1.9, "Vinay, how would you summarize a week of usage?")
                + lane("d1", "slow", 2.3, "Hey Vinay, start easy: what would you show first on the dashboard?")
                + lane("d1", "fast", 2.9, "Vinay, which number on the dashboard matters most to you?")
                + hermes("d1", 6.4, "Sure. Vinay, what is the first thing you would change in the summary page?")
                + turn(36.6, 56.85, "assistant", "Okay, hey Vinay, easy start.", "a2")
                + turn(60.0, 63.4, "user", "Thanks, that works", "u2"))
        report = run(rows)
        self.assertEqual(report["max_finals_per_delegation"], 1)
        self.assertIn("first thing you would change", report["answers"]["d1"])

    def test_a_long_hermes_turn_does_not_hold_a_later_request(self):
        # 11-20 10:42 call: a usage check ran 95 s in the chat. Requests made meanwhile joined that turn
        # (receipt "redirected") and heard nothing until it ended; the redirect also turned the long work aside.
        rows = (turn(5, 10, "user", "Check how much of my usage I have left across every account", "u1")
                + delegation(9.8, "d1", "usage left") + turn(10, 11, "assistant", "On it.", "a1")
                + hermes("d1", 95, "You have about forty percent left on the main account.")
                + turn(30, 34, "user", "Meanwhile, what time is the dentist tomorrow?", "u2")
                + delegation(33.8, "d2", "dentist tomorrow") + turn(34, 35, "assistant", "Checking.", "a2")
                + hermes("d2", 6, "The dentist is at nine thirty tomorrow morning."))
        report = run(rows)
        self.assertEqual(report["held"], [])
        self.assertLess(report["own_answer_s"]["d2"], 10)  # its own work (6 s), not the long turn's 95 s
        self.assertLess(report["own_answer_s"]["d1"], 100)  # the long work still lands, spoken when it does

    def test_a_long_hermes_request_stays_quiet_until_its_answer(self):
        # A0190: "On it", then minutes of silence (8 of 23 delegations ran over 60 s on 11-20). Task I (11-27): the
        # voice's ack is the call's first status line, so a receipt 8 s after it was a burst; a request the voice never
        # acked still hears the receipt within seconds, an acked one hears its first status line one gap after the ack.
        rows = (turn(5, 10, "user", "Check how much of my usage I have left across every account", "u1")
                + delegation(9.8, "d1", "usage left")
                + hermes("d1", 95, "You have about forty percent left on the main account."))
        report = run(rows)
        self.assertEqual(report["receipt_s"], {})
        self.assertIn("forty percent", report["answers"]["d1"])
        self.assertEqual(report["duplicate_finals"], {})
        import mobile_live
        r, report = replay_rows(rows[:2] + turn(10, 11, "assistant", "On it.", "a1") + rows[2:])
        status = [t for t, x in said_to(r, "d1") if mobile_live.status_line(x)]
        self.assertEqual(status, [])
        self.assertIn("forty percent", report["answers"]["d1"])

    def test_a_failed_background_agent_is_spoken_not_silent(self):
        rows = (turn(5, 10, "user", "Check every server we run", "u1") + delegation(9.8, "d1", "servers")
                + turn(10, 11, "assistant", "On it.", "a1") + hermes("d1", 60, "All servers are up.")
                + turn(15, 20, "user", "And the phone battery?", "u2") + delegation(19.8, "d2", "battery")
                + turn(20, 21, "assistant", "Checking.", "a2") + hermes("d2", 3, "error: provider timed out"))
        r = replay.Replay([{"t": 0.5, "src": "provider", "rx": {"type": "session.started"}}] + rows)
        import asyncio
        report = asyncio.run(r.run())
        said = [(e.get("delegation_item_id"), "".join(c.get("text", "") for c in e.get("content", []))) for _, e in r.sent]
        self.assertTrue(any(did == "d2" and "couldn't finish" in text for did, text in said))
        self.assertEqual(report["held"], [])

    def test_a_quick_hermes_answer_gets_no_receipt(self):
        rows = (turn(5, 10, "user", "What is on my calendar today?", "u1") + delegation(9.8, "d1", "calendar")
                + turn(10, 11, "assistant", "One sec.", "a1") + hermes("d1", 4, "Just the dentist at nine thirty."))
        self.assertEqual(run(rows)["receipt_s"], {})

    def test_a_background_agent_gets_the_chats_summary_and_where_to_search(self):
        # 11-27 13:00: background agents saw ~6,000 chars of chat ("0 context on any of the work"). Each now gets the
        # chat's summary + turns since (chat_memory) and the chat id to search.
        from unittest.mock import patch
        import chat_continuity
        rows = (turn(5, 10, "user", "What did we decide about the TV text layer?", "u1")
                + delegation(9.8, "d1", "What did we decide about the TV text layer?")
                + turn(10, 11, "assistant", "One sec.", "a1") + hermes("d1", 4, "Keep the PNG layer."))
        seen = []

        def memory(profile, sid, *a, **k):
            seen.append(sid)
            return "Summary of this chat so far (the project state):\nTV keeps the PNG text layer (11-27)."
        with patch.object(chat_continuity, "chat_memory", memory):
            sent = self.last_submitted(rows)
        self.assertTrue(seen and seen[0])
        prompt = sent[0][2]
        self.assertIn("TV keeps the PNG text layer", prompt)
        self.assertIn(f"session_id={seen[0]}", prompt)
        self.assertTrue(prompt.rstrip().endswith("Request: What did we decide about the TV text layer?"))

    def last_submitted(self, rows):
        import asyncio
        r = replay.Replay([{"t": 0.5, "src": "provider", "rx": {"type": "session.started"}}] + rows)
        asyncio.run(r.run())
        return r.submitted


def speech(t0, t1, text, tid, *, span=False):
    """A voice reply as the provider streams it: turn.created, one output_transcript.added per word, turn.done.
    `span`: turn.done carries the reply's start_ms/end_ms on the provider clock (heard()'s: t - 0.6 s)."""
    parts = text.split()
    step = (t1 - t0) / max(len(parts), 1)
    rows = [{"t": t0, "src": "provider", "rx": {"type": "turn.created", "turn": {"id": tid, "role": "assistant"}}}]
    rows += [{"t": round(t0 + i * step, 3), "src": "provider", "rx": {"type": "output_transcript.added",
                                                                     "item": {"text": " " + word}}}
             for i, word in enumerate(parts)]
    clock = {"start_ms": int((t0 - 0.6) * 1000), "end_ms": int((t1 - 0.6) * 1000)} if span else {}
    return rows + [{"t": t1, "src": "provider", "rx": {"type": "turn.done", "turn": {
        "id": tid, "role": "assistant", "transcript": text, **clock}}}]


GUEST = [{"t": 1.4, "src": "guest", "rx": {"type": "session.started"}}]  # a second voice (Tek) on the call


class TwoVoiceDelivery(unittest.TestCase):
    """The guest's floor path decides when an answer reached the caller (11-20 night calls 192702, 181920, 205504)."""

    def test_answer_folded_into_the_reply_playing_is_not_sent_again(self):
        # 192702: Hermes's answer landed 2 s into a 24 s reply, which spoke it; 15 s after the reply ended it was
        # sent again and the voice said "Quick correction, actually nothing new has started".
        rows = (GUEST + turn(670, 681.5, "user", "Did the garden jobs finish and did the shed get built?", "u1")
                + delegation(681.4, "d1", "garden jobs")
                + hermes("d1", 17.3, "Nothing new has started. I need your lumber budget and the shed permit first.")
                + speech(681.6, 682.4, "Checking.", "a0")
                + turn(690, 696.5, "user", "And how are the tomatoes?", "u2")
                + speech(696.8, 720.8, "Four of the five garden jobs are done. The tomatoes are fine. I need your "
                                       "lumber budget and the shed permit before the shed.", "a1")
                + turn(780, 782, "user", "Thanks.", "u3"))
        report = run(rows)
        self.assertEqual(report["repeats"], [])
        self.assertEqual(report["lost"], [])

    def test_answer_merged_mid_reply_is_not_resent_into_the_callers_next_turn(self):
        # 181920: the Android answer arrived while the OpenROAD reply played and that reply spoke it; the 463 s
        # resend went out as the caller started a new request.
        rows = (GUEST + turn(255, 260, "user", "Where are the bike and the boat repairs at?", "u1")
                + delegation(259.8, "d1", "bike and boat")
                + hermes("d1", 169.6, "The boat has a new hull patch, not painted yet, and the motor isn't fixed.")
                + speech(260.1, 261, "On it.", "a0")
                + turn(405, 413.7, "user", "So what happened with the bike?", "u2")
                + speech(413.8, 448.1, "The bike chain is fixed and the brakes need pads. The boat has a new hull "
                                       "patch, but it's not painted, and the motor isn't fixed yet.", "a1")
                + turn(453.2, 464.3, "user", "Can you start on all the high priority repairs now", "u3"))
        report = run(rows)
        self.assertEqual(report["repeats"], [])

    def test_answer_no_reply_said_is_sent_again_once_the_voice_is_quiet(self):
        # 205504 at 240.1 s: the answer went out as the caller spoke; the voice said "Not yet" (cut off) and
        # "Checking now" and never the answer, and nothing sent it again.
        rows = (GUEST + turn(170, 174, "user", "Can you install the new kettle firmware?", "u1")
                + delegation(173.8, "d1", "kettle firmware")
                + hermes("d1", 66.3, "I couldn't install it because the kettle is unplugged from the wifi.")
                + speech(174.1, 175, "Sure.", "a0")
                + turn(237.7, 241.3, "user", "So you have no firmware after all those changes", "u2")
                + speech(241.4, 242.1, "Not yet—since", "a1")
                + turn(242.1, 244.4, "user", "or even a photo", "u3")
                + speech(244.4, 246.6, "Checking now.", "a2")
                + turn(270, 272, "user", "Okay.", "u4"))
        report = run(rows)
        self.assertEqual(report["lost"], [])
        self.assertEqual(report["repeats"], [])


def heard(t0, t1, text, tid, src="provider", start_ms=None):
    """A caller turn as one leg hears it: turn.created, the words as one turn.delta, turn.done."""
    start = int((t0 - 0.6) * 1000) if start_ms is None else start_ms
    end = start + int((t1 - t0) * 1000)
    done = {"id": tid, "role": "user", "transcript": text, "start_ms": start, "end_ms": end}
    return [{"t": t0, "src": src, "rx": {"type": "turn.created", "turn": {**done, "transcript": "", "end_ms": start + 200}}},
            {"t": round(t1 - 0.3, 3), "src": src, "rx": {"type": "turn.delta", "turn_id": tid, "delta": text,
                                                       "start_ms": start + 200, "end_ms": end}},
            {"t": t1, "src": src, "rx": {"type": "turn.done", "turn": done}}]


def guest_delegation(t, did, text):
    return [{**row, "src": "guest"} for row in delegation(t, did, text)]


def guest_speech(t0, t1, text, tid):
    return [{**row, "src": "guest"} for row in speech(t0, t1, text, tid)]


# Two people at one phone (the owner and a friend) and two bots (Hermes, Tek). Take 7 of the 11-22 film call: timing and
# event order from its trace, words made up.
PEOPLE = [{"role": "user", "content": [{"type": "input_text", "text": "status on the laptop beta?"}]},
          {"role": "assistant", "content": [{"type": "output_text", "text": "This call has two people at the desk, "
                                             "The owner and his friend Sam, and two bots: Hermes and Tek. When the owner and "
                                             "Sam talk to each other, stay quiet."}]}]


def take7(handoff="Got it, I'll handle that and keep receipts."):
    """Take 7 of the 11-22 film call, both legs; `handoff` is the voice's own line as it hands line 3 to Hermes. Lines 0, 1 and 5 are the people talking to each other; 2 and 3 are
    to Hermes (by name, then the next request in that exchange); 4 is to Tek by name."""
    return (GUEST
                # 0. friend -> the owner
                + heard(6.2, 12.3, "Hey, wait, is the dark mode on your laptop yet? I don't see it on mine", "g0", "guest")
                + heard(6.8, 12.9, "Hey, wait, is the dark mode on your laptop yet? I don't see it on mine", "p0")
                + guest_delegation(11.75, "gd0", "Hey, wait, is the dark mode on your laptop yet?")
                + delegation(12.8, "d0", "Hey, wait, is the dark mode on your laptop yet?")
                + hermes("d0", 40, "Your laptop is on last night's build.")
                + guest_speech(12.0, 14.6, "Yeah, let me check that quickly.", "ga0")
                + speech(12.95, 14.7, "I'll check your laptop quickly.", "a0")
                # 1. The owner -> friend
                + heard(13.4, 17.8, "No. I think it's still last night's build", "p1")
                + heard(13.0, 19.0, "No. I think it's still last night's build", "g1", "guest")
                + guest_delegation(18.7, "gd1", ". I think it's still last night's build")
                + speech(17.9, 23.6, "Mm-hm. Yeah, it's still on the older build.", "a1")
                + guest_speech(19.1, 22.0, "Thanks, checking that now.", "ga1")
                # 2. The owner -> Hermes, by name
                + heard(23.2, 27.8, "Hermes, what's actually on my laptop right now versus the beta", "p2")
                + heard(22.6, 27.9, "Hermes, what's actually on my laptop right now versus the beta", "g2", "guest")
                + delegation(27.0, "d2", "Hermes, what's actually on my laptop right now versus the beta")
                + guest_delegation(27.5, "gd2", "Hermes, what's actually on my laptop right now versus the beta")
                + hermes("d2", 12, "Your laptop runs build 9. The beta has twenty newer changes.")
                + speech(28.0, 40.9, "I'll take a quick look. Your laptop runs build 9. The beta has twenty newer "
                                     "changes.", "a2")
                # 3. The owner -> Hermes, the next request in that exchange (no name)
                + heard(40.2, 52.6, "Yeah. Shipped isn't done. Get all of it onto my laptop, prove each one, and "
                                    "make it update itself. Take as long as you need, just send receipts", "p3")
                + heard(41.6, 52.7, "Yeah. Shipped isn't done. Get all of it onto my laptop, prove each one, and "
                                    "make it update itself. Take as long as you need, just send receipts", "g3", "guest")
                + guest_delegation(51.8, "gd3", "Yeah. Shipped isn't done. Get all of it onto my laptop")
                + delegation(52.2, "d3", "Yeah. Shipped isn't done. Get all of it onto my laptop")
                + hermes("d3", 30, "That run is already going as card 7; the last receipt is the signed build.")
                + speech(52.8, 56.0, handoff, "a3")
                # 4. friend -> Tek, by name
                + heard(65.0, 71.7, "Hey, Tek. While that runs, what actually caused the dark mode crash in PR twelve",
                        "g4", "guest")
                + heard(65.4, 72.0, "Hey, Tek. While that runs, what actually caused the dark mode crash in PR twelve",
                        "p4")
                + guest_delegation(70.8, "gd4", "Hey Tek, while that runs, what actually caused the crash in PR 12")
                + guest_speech(72.0, 75.2, "I'll pull that up.", "ga4")
                + guest_speech(87.2, 91.8, "PR twelve fixed a theme lookup that crashed on launch.", "ga5")
                # 5. friend -> Tek's answer, a reaction (no request)
                + heard(92.2, 96.7, "Okay, nice. That's the one I kept hitting", "g5", "guest")
                + heard(92.6, 97.2, "Okay, nice. That's the one I kept hitting", "p5")
                + guest_delegation(96.5, "gd5", "Okay, nice. That's the one I kept hitting")
                + delegation(97.0, "d5", ", nice. That's the one I kept hitting")
                + speech(97.3, 106.4, "Thanks, I'll check. Yeah, the crash is fixed in the beta.", "a5")
                + guest_speech(97.5, 100.6, "Thanks, I'll recheck with that in mind.", "ga6"))


def replayed(rows, history=PEOPLE):
    import asyncio
    r = replay.Replay([{"t": 0.5, "src": "provider", "rx": {"type": "session.started"}}] + rows, history=history)
    asyncio.run(r.run())
    return r


class PeopleOnTheCall(unittest.TestCase):
    def test_bots_stay_quiet_while_the_people_talk_to_each_other(self):
        # Take 7: a question from the friend to the owner ran a Hermes job that checked the
        # phone, Tek drafted a reply, and the owner's reply got bot speech too.
        r = replayed(take7())
        self.assertEqual([did for did, _ in r.requests], ["d2", "d3"], "Hermes runs only the two requests to it")
        self.assertEqual(len(r.guest_asked), 1, "Tek's Hermes runs only the question to Tek")
        self.assertIn("crash in PR twelve", r.guest_asked[0][1])
        before = "".join(text for t, text in r.heard if t < 27.8)
        self.assertEqual(before, "", "nothing the bots said while the people talked reached the phone")
        after_tek = "".join(text for t, text in r.heard if 96.5 <= t < 120 and "PR twelve" not in text)
        self.assertNotIn("I'll check", after_tek)

    def test_with_hermes_the_only_bot_it_stays_quiet_while_the_people_talk_to_each_other(self):
        # Take 7's lines with no second voice on the call (the owner, a friend and Hermes). The people gate lived only in
        # the two-voice path, so here Hermes still ran the friend's question to the owner and answered the owner's reply.
        r = replayed([row for row in take7() if row.get("src") != "guest"])
        self.assertEqual([did for did, _ in r.requests], ["d2", "d3"],
                         "Hermes runs its named request and the next request in that exchange, nothing else")
        self.assertNotIn("last night's build", r.requests[0][1], "words the people said to each other never join "
                         "Hermes's next request")
        before = "".join(text for t, text in r.heard if t < 27.8)
        self.assertEqual(before, "", "nothing Hermes said while the people talked reached the phone")
        after = "".join(text for t, text in r.heard if t >= 92.2)
        self.assertEqual(after, "", "the friend's reaction to Tek gets no reply from Hermes")

    def test_with_one_person_on_the_call_an_unnamed_question_still_goes_to_hermes(self):
        # Control: the gate is for calls with more than one person. Alone with Hermes, the owner never says its name.
        r = replayed([row for row in take7() if row.get("src") != "guest"], history=None)
        self.assertIn("d0", [did for did, _ in r.requests])
        self.assertTrue("".join(text for t, text in r.heard if t < 27.8), "Hermes answers out loud")

    def test_the_voice_hands_off_neutrally_and_hermes_says_what_happened(self):
        # Takes 7 and 9: handing line 3 to Hermes the voice said "Got it, I'll handle that and keep receipts" / "I'm
        # taking that on end-to-end. I'll be back with receipts", and Hermes answered with a report on work already
        # running. The replay flags a promise made before the request's own answer reached the voice.
        from unittest.mock import patch
        import mobile_live
        line = "Got it, I'm taking that on end-to-end. I'll be back with receipts once it's all buttoned up."
        self.assertEqual(replay.report(replayed(take7(line)))["promised"], [], "the floor mutes it at the promise")
        with patch.object(mobile_live, "opens_promise", lambda text: False):  # heard, it is caught
            promised = replayed(take7(line))
        # d2 too: its reply said "I'll" muted, and once unmuted the phone heard "take a quick look" (take 19).
        self.assertEqual([p["did"] for p in replay.report(promised)["promised"]], ["d2", "d3"])
        neutral = replayed(take7("Let me check."))
        report = replay.report(neutral)
        self.assertEqual(report["promised"], [])
        self.assertEqual([did for did, _ in neutral.requests], ["d2", "d3"], "line 3 still reaches Hermes")
        self.assertEqual("".join(text for t, text in neutral.heard if t < 27.8), "", "lines 0-1 stay quiet")
        # What happened reaches the voice from Hermes, as d3's own Agent Final Message, and the adapter's own words
        # about d3 never promise new work either.
        self.assertIn("d3", report["own_answer_s"])
        about = ["".join(c.get("text", "") for c in e.get("content", []))
                 for _, e in neutral.sent if e.get("delegation_item_id") == "d3" and e.get("channel") == "speakable"]
        answers = [text for text in about if mobile_live.RECEIPT not in text]  # the receipt: the run really runs
        self.assertTrue(answers[0].startswith(replay.FINAL) and "already going as card 7" in answers[0], about)
        self.assertFalse([text for text in about if mobile_live.promises_new_work(text)])

    def test_a_request_the_bot_talks_over_is_judged_on_the_whole_utterance(self):
        # Take 10: The owner began his long-run ask 12 ms after Hermes's answer ended; 1.4 s in, Hermes's voice said
        # "Right" over him. That output committed his turn as final at "Yeah, merged isn't" (no request in it yet), so
        # it was taken for people talk and the ask never reached Hermes. His turn.done came 8 s later with all of it.
        ask = "Yeah, merged isn't done. Get all of it onto my laptop, prove each one, and make it update itself"
        rows = (GUEST
                + heard(23.2, 27.8, "Hermes, what's actually on my laptop right now versus the beta", "p2")
                + heard(22.6, 27.9, "Hermes, what's actually on my laptop right now versus the beta", "g2", "guest")
                + delegation(27.0, "d2", "Hermes, what's actually on my laptop right now versus the beta")
                + hermes("d2", 12, "Your laptop runs build 9. The beta has twenty newer changes.")
                + speech(27.8, 42.6, "Comparing those now. Your laptop runs build 9. The beta has twenty newer "
                                     "changes.", "a2")
                + [{"t": 42.63, "src": "provider", "rx": {"type": "turn.created", "turn": {
                    "id": "p3", "role": "user", "transcript": " Yeah", "start_ms": 41800, "end_ms": 42000}}},
                   {"t": 43.35, "src": "provider", "rx": {"type": "turn.delta", "turn_id": "p3",
                                                          "delta": ", merged isn't", "start_ms": 42000,
                                                          "end_ms": 42700}}]
                + speech(44.0, 45.0, "Right.", "a3")
                + [{"t": 47.0, "src": "provider", "rx": {"type": "turn.delta", "turn_id": "p3",
                                                         "delta": " done. Get all of it onto my laptop",
                                                         "start_ms": 42700, "end_ms": 46000}}]
                + delegation(52.1, "d3", ask)
                + [{"t": 52.3, "src": "provider", "rx": {"type": "turn.done", "turn": {
                    "id": "p3", "role": "user", "transcript": ask, "start_ms": 41800, "end_ms": 51400}}}]
                + hermes("d3", 20, "That run is already going as card 7.")
                # The owner's mic stayed loud through his ask while its words trailed (the trace's input spans)
                + [{"t": 42.4, "input_loud": True}, {"t": 51.4, "input_loud": False}])
        r = replay.Replay([{"t": 0.5, "src": "provider", "rx": {"type": "session.started"}}] + rows, history=PEOPLE)
        import asyncio
        asyncio.run(r.run())
        # On the call the voice obeyed the people note sent at 44.0 s and never delegated; the replay's recorded voice
        # delegates anyway, so the contract is that no such note goes out while the ask is still being spoken.
        notes = [t for t, event in r.sent if "talking to each other" in json.dumps(event)]
        self.assertEqual(notes, [], "no people-talk note while the owner's request to Hermes is still being spoken")
        self.assertEqual([did for did, _ in r.requests], ["d2", "d3"], "the long-run ask reaches Hermes")

    def test_an_answer_waits_until_the_caller_has_finished_the_next_request(self):
        # Take 11: Hermes's answer to line 2 reached the voice at 51.0 s, 8 s into the owner's long-run ask (turn.done at
        # 52.1). The voice answered the ask from it and never handed the ask to Hermes.
        ask = "Yeah, merged isn't done. Get all of it onto my laptop, prove each one, and make it update itself"
        words = ask.split()
        rows = (GUEST
                + heard(23.2, 27.8, "Hermes, what's actually on my laptop right now versus the beta", "p2")
                + heard(22.6, 27.9, "Hermes, what's actually on my laptop right now versus the beta", "g2", "guest")
                + delegation(27.0, "d2", "Hermes, what's actually on my laptop right now versus the beta")
                + hermes("d2", 24, "Your laptop is on build 30812 from 3:15 this morning, per the card's receipts.")
                + speech(27.8, 40.9, "Comparing those now. Your laptop is still on last night's build.", "a2")
                + [{"t": 41.0, "src": "provider", "rx": {"type": "turn.created", "turn": {
                    "id": "p3", "role": "user", "transcript": "", "start_ms": 40400, "end_ms": 40600}}}]
                + [{"t": round(41.2 + i * 0.6, 3), "src": "provider", "rx": {
                    "type": "turn.delta", "turn_id": "p3", "delta": " " + word,
                    "start_ms": 40600 + i * 600, "end_ms": 41200 + i * 600}} for i, word in enumerate(words)]
                + delegation(52.0, "d3", ask)
                + [{"t": 52.1, "src": "provider", "rx": {"type": "turn.done", "turn": {
                    "id": "p3", "role": "user", "transcript": ask, "start_ms": 40400, "end_ms": 51400}}}]
                + hermes("d3", 20, "That run is already going as card 7."))
        r = replay.Replay([{"t": 0.5, "src": "provider", "rx": {"type": "session.started"}}] + rows, history=PEOPLE)
        import asyncio
        asyncio.run(r.run())
        handed = [t for t, event in r.sent if event.get("type") == "delegation.context.append"]
        self.assertTrue(handed, "the line-2 answer still reaches the voice")
        # Until the voice hands the ask on (its delegation at 52.0 s ends the caller's turn), nothing reaches it.
        self.assertEqual([t for t in handed if 41.0 <= t < 52.0], [], "nothing handed to the voice mid-request")
        self.assertEqual([did for did, _ in r.requests], ["d2", "d3"])

    def test_an_answer_handed_back_after_people_talk_reaches_the_phone(self):
        # Take 12, line 3: Hermes's answer came back while Tek spoke, and the friend's reaction to Tek gave the floor
        # to the people. The primary voice began reading the answer before answer_ready gave it the floor back, and
        # that reply stayed muted: the phone was silent from 95 s to the end and the answer was dropped as unspoken.
        answer = "That run is already going as card seven. Your laptop has been on build 30812 since 3:15 this morning."
        rows = (GUEST
                + heard(40.2, 52.6, "Hermes, get all of it onto my laptop, prove each one, and send receipts", "p3")
                + heard(41.6, 52.7, "Hermes, get all of it onto my laptop, prove each one, and send receipts", "g3",
                        "guest")
                + delegation(52.2, "d3", "Hermes, get all of it onto my laptop, prove each one, and send receipts")
                + hermes("d3", 40, answer)
                + speech(52.8, 56.0, "Let me look into that.", "a3")
                + heard(65.0, 71.7, "Hey, Tek. While that runs, what actually caused the crash in PR twelve", "g4",
                        "guest")
                + heard(65.4, 72.0, "Hey, Tek. While that runs, what actually caused the crash in PR twelve", "p4")
                + guest_delegation(70.8, "gd4", "Hey Tek, while that runs, what actually caused the crash in PR 12")
                + guest_speech(72.0, 75.2, "I'll pull that up.", "ga4")
                + guest_speech(87.2, 93.4, "PR twelve fixed a theme lookup that crashed on launch.", "ga5")
                # the friend's reaction to Tek; the primary leg's final for it trails by 2 s (take 12: 96.2, 99.0)
                + heard(93.5, 96.2, "Okay, nice. That's the one I kept hitting", "g5", "guest")
                + heard(93.6, 99.0, "Okay, nice. That's the one I kept hitting", "p5")
                + speech(98.98, 112.0, "That's already going as card seven. One correction: your laptop has been on "
                                       "build 30812 since 3:15 this morning.", "a6"))
        r = replay.Replay([{"t": 0.5, "src": "provider", "rx": {"type": "session.started"}}] + rows, history=PEOPLE)
        import asyncio
        report = asyncio.run(r.run())
        heard_after = "".join(text for t, text in r.heard if t >= 98.9)
        self.assertIn("30812", heard_after, "the answer the voice reads reaches the phone")
        self.assertEqual(report["lost"], [])

    LINE_3 = ("That run is already going as card seven, so I won't start a second one. The receipts so far are a "
              "signed build and passing screenshot tests. I can't install anything from this call.")

    def cut_line_3(self, *after, answer=LINE_3, line="Let me check."):
        """Take 13, line 3 (words changed): Hermes's answer had played one sentence when the friend's "Hey, Tek.
        While that runs, ..." talked over it; Tek answered, the friend reacted, and the primary voice said nothing
        more. `after` is what the primary voice says once the floor comes back."""
        rows = (GUEST
                + heard(40.2, 52.6, "Hermes, get all of it onto my laptop, prove each one, and send receipts", "p3")
                + heard(41.6, 52.7, "Hermes, get all of it onto my laptop, prove each one, and send receipts", "g3",
                        "guest")
                + delegation(52.2, "d3", "Hermes, get all of it onto my laptop, prove each one, and send receipts")
                + hermes("d3", 8.9, answer)
                + speech(52.8, 54.0, line, "a3")
                + [{"t": 61.9, "output_loud": True}, {"t": 66.7, "output_loud": False}]
                + speech(61.3, 66.6, "It's still going as card seven, so I won't start a second one.", "a4")
                + heard(64.4, 66.5, "Hey, Tek. While that runs, what caused the crash in PR twelve", "g4", "guest")
                + heard(64.8, 66.9, "Hey, Tek. While that runs, what caused the crash in PR twelve", "p4")
                + guest_delegation(66.8, "gd4", "Hey Tek, while that runs, what caused the crash in PR twelve")
                + guest_speech(72.0, 75.2, "I'll pull that up.", "ga4")
                + guest_speech(87.2, 93.4, "PR twelve fixed a theme lookup that crashed on launch.", "ga5")
                + heard(93.5, 96.2, "Okay, nice. That's the one I kept hitting", "g5", "guest")
                + heard(93.6, 99.0, "Okay, nice. That's the one I kept hitting", "p5")
                + list(after)
                + [{"t": 130.0, "src": "guest", "rx": {"type": "session.usage.updated"}}])
        r = replay.Replay([{"t": 0.5, "src": "provider", "rx": {"type": "session.started"}}] + rows, history=PEOPLE)
        import asyncio
        return r, asyncio.run(r.run())

    def test_an_answer_a_barge_in_cut_is_lost_unless_its_rest_comes_back(self):
        from unittest.mock import patch
        import mobile_live
        r, report = self.cut_line_3()
        self.assertIn("floor.barge_in", [ev for _, ev, _ in r.floor], "fixture: the friend's words cut the answer")
        resumed = [t for t, event in r.sent if "anything from this call" in json.dumps(event) and t > 99]
        self.assertTrue(resumed, "the rest goes back to the voice once the floor does")
        self.assertEqual(report["lost"], [], "handed back: the recorded voice never had that hand-back to say")
        with patch.object(mobile_live.GPTGuest, "cut", lambda g, leg: g.ledger.cut(leg)):  # drops the rest
            r, report = self.cut_line_3()
        self.assertEqual([(x["did"], x.get("cut")) for x in report["lost"]], [("d3", True)])
        r, report = self.cut_line_3(*speech(101.5, 108.0, "The receipts so far are a signed build and passing "
                                                          "screenshot tests. I can't install anything from this "
                                                          "call.", "a6"))
        self.assertIn("anything from this call", "".join(text for t, text in r.heard if t > 100))
        self.assertEqual(report["lost"], [])
        self.assertEqual(report["repeats"], [])

    def test_a_paragraph_a_reply_that_ran_its_course_skipped_is_lost_until_handed_again(self):
        # Take 16, line 3 (words changed): the resumed rest's reply said paragraph 2 and paragraph 3 and ran its
        # course; paragraph 1 and its card id were never said, and replay reported lost: [].
        from unittest.mock import patch
        import mobile_live
        answer = ("That run is already going as card seven, so I won't start a second one. It is card t_0b17, and it "
                  "updates the laptop from every green build.\n\nOne correction: your laptop is on build four, not "
                  "five.\n\nI can't install anything from this call.")
        after = speech(113.9, 119.5, "One correction, your laptop is on build four, not five. I can't install "
                                     "anything from this call.", "a6")  # reading the rest handed back at 113.4 s
        r, report = self.cut_line_3(*after, answer=answer)
        self.assertTrue([t for t, event in r.sent if "t_0b17" in json.dumps(event) and t > 119.4],
                        "the skipped paragraph goes back to the voice")
        self.assertEqual(report["lost"], [])
        with patch.object(mobile_live.GPTGuest, "retell", lambda g, leg: g.ledger.finished(leg)):  # never hands it
            r, report = self.cut_line_3(*after, answer=answer)
        self.assertEqual([(x["did"], x["unsaid"][:16]) for x in report["lost"]], [("d3", "It is card t_0b1")])

    def test_a_hand_off_line_is_muted_at_its_promise_and_judged_by_what_reached_the_phone(self):
        # Take 16, line 3: the reply opened "Okay, I'll take that"; replay listed it as promised although the floor
        # had muted it. Muted at "I'll", nothing promising reaches the phone (heard, it is still caught: take 7's
        # test_the_voice_hands_off_neutrally_and_hermes_says_what_happened).
        r, report = self.cut_line_3(line="Okay, I'll take that.")
        self.assertIn("floor.promise_muted", [ev for _, ev, _ in r.floor])
        self.assertNotIn("take that", "".join(text for t, text in r.heard if 52.8 <= t <= 55.0))
        self.assertEqual(report["promised"], [])

    def test_an_answer_the_provider_cut_under_the_callers_words_is_lost_until_handed_back(self):
        # Take 14, line 5 (words changed): the provider ended the reply reading line 3's answer when the friend said
        # "Okay, nice". No barge-in fired, that turn never closed, the rest was never handed back, and the replay credited
        # the answer as spoken (floor.answer_spoken) and reported lost: [].
        answer = ("That run is already going as card seven, so I won't start a second one. The receipts so far are a "
                  "signed build and passing screenshot tests. I can't install anything from this call.")
        ask = "Hermes, get all of it onto my laptop, prove each one, and send receipts"
        okay = {"id": "p5", "role": "user", "transcript": "Okay", "start_ms": 65800, "end_ms": 66000}
        rows = (GUEST + heard(40.2, 52.6, ask, "p3") + heard(41.6, 52.7, ask, "g3", "guest")
                + delegation(52.2, "d3", ask) + hermes("d3", 8.9, answer) + speech(52.8, 54.0, "Let me check.", "a3")
                + speech(61.3, 66.6, "It's still going as card seven, so I won't start a second one.", "a4", span=True)
                + [{"t": 66.65, "src": "provider", "rx": {"type": "turn.created", "turn": okay}},
                   {"t": 90.0, "src": "guest", "rx": {"type": "session.usage.updated"}}])
        r = replay.Replay([{"t": 0.5, "src": "provider", "rx": {"type": "session.started"}}] + rows, history=PEOPLE)
        import asyncio
        report = asyncio.run(r.run())
        self.assertNotIn("floor.barge_in", [ev for _, ev, d in r.floor if d.get("by") != "provider"],
                         "fixture: no barge-in of the adapter's own")
        resumed = [t for t, event in r.sent if "anything from this call" in json.dumps(event) and t > 66.6]
        self.assertTrue(resumed, "the rest goes back to the voice in the caller's pause")
        self.assertEqual(report["lost"], [])
        from unittest.mock import patch
        import mobile_live
        with patch.object(mobile_live.GPTGuest, "cut", lambda g, leg: g.ledger.cut(leg)):  # drops the rest
            report = asyncio.run(replay.Replay([{"t": 0.5, "src": "provider", "rx": {"type": "session.started"}}]
                                               + rows, history=PEOPLE).run())
        self.assertEqual([(x["did"], x.get("cut")) for x in report["lost"]], [("d3", True)])

    def test_a_question_to_tek_heard_as_tech_reaches_teks_hermes(self):
        # Takes 9 and 14: both legs transcribed "Hey, Tek" as "Hey, Tech", the floor took line 4 for people talk,
        # and Tek's Hermes was never asked about PR 28.
        rows = [json.loads(json.dumps(row).replace("Hey, Tek.", "Hey, Tech.").replace("Hey Tek,", "Hey Tech,"))
                for row in take7()]
        r = replayed(rows)
        report = replay.report(r)
        self.assertTrue(any("dark mode crash" in request for _, request in r.guest_asked), r.guest_asked)
        self.assertEqual(report["unasked"], [])

    def test_a_fixture_keeps_when_the_phone_heard_output_and_teks_answers(self):
        # Without the loud output a replay never sees a barge-in, and without Tek's answer it hears a made-up one.
        with tempfile.TemporaryDirectory() as tmp:
            trace = Path(tmp) / "call.jsonl"
            trace.write_text("".join(json.dumps(row) + "\n" for row in [
                {"t": 61.919, "ev": "audio.on", "dir": "output", "peak": 3628},
                {"t": 62.2, "ev": "audio.on", "dir": "input", "peak": 4138},
                {"t": 67.005, "ev": "audio.off", "dir": "output", "at": 66.704},
                {"t": 71.9, "ev": "guest.delegation.start", "did": "gd4"},
                {"t": 90.6, "ev": "guest.delegation.done", "did": "gd4", "answer": "A startup timing bug."}]))
            rows = replay.fixture(trace)
        self.assertEqual(rows, [{"t": 61.919, "output_loud": True}, {"t": 62.2, "input_loud": True},
                                {"t": 66.704, "output_loud": False},
                                {"t": 90.6, "cost": "guest", "work": 18.7, "answer": "A startup timing bug."}])

    def test_a_fixture_keeps_the_calls_people_count(self):
        # Take 12's people count came from the chat the call opened on; a fixture cut from its trace replayed it as a
        # call with one person, so the floor never went to the people and the muted answer was never seen.
        with tempfile.TemporaryDirectory() as tmp:
            trace = Path(tmp) / "call.jsonl"
            trace.write_text(json.dumps({"t": 0.7, "ev": "floor.people", "people": 2}) + "\n")
            rows = replay.fixture(trace)
        self.assertEqual(rows, [{"t": 0.7, "people": 2}])
        r = replay.Replay(rows + [{"t": 0.5, "src": "provider", "rx": {"type": "session.started"}}])
        import call_brief
        self.assertEqual(call_brief.people(r.history), 2)

    def test_a_question_named_to_tek_on_one_leg_stays_with_tek_when_the_other_leg_mishears_the_name(self):
        # Take 9: Hermes's leg heard "Hey Tek, while" and gave Tek the floor mid-line; Tek's own leg heard "Hey Tech,
        # while that runs ..." and its delegation (that leg's final) found no name in it, so the same utterance was
        # taken for people talk: the floor went to the people, Tek's Hermes was never asked and Tek stayed silent.
        rows = (GUEST
                + heard(23.2, 27.8, "Hermes, what's actually on my laptop right now versus the beta", "p2")
                + heard(22.6, 27.9, "Hermes, what's actually on my laptop right now versus the beta", "g2", "guest")
                + delegation(27.0, "d2", "Hermes, what's actually on my laptop right now versus the beta")
                + hermes("d2", 12, "Your laptop runs build 9. The beta has twenty newer changes.")
                + speech(28.0, 40.9, "Your laptop runs build 9. The beta has twenty newer changes.", "a2")
                + heard(65.0, 71.7, "Hey Tek, while that runs, what actually caused the dark mode crash in PR "
                                    "twelve", "p4")
                # Tek's leg kept the turn open: no turn.done, no reply of its own after its delegation (take 9).
                + heard(65.4, 72.0, "Hey Tech, while that runs, what actually caused the dark mode crash in PR "
                                    "twelve", "g4", "guest")[:2]
                + guest_delegation(71.6, "gd4", "Tech, while that runs, what actually caused the dark mode crash "
                                                "in PR twelve")
                + [{"t": 90.0, "src": "guest", "rx": {"type": "session.usage.updated"}}])
        r = replay.Replay([{"t": 0.5, "src": "provider", "rx": {"type": "session.started"}}] + rows, history=PEOPLE)
        import asyncio
        asyncio.run(r.run())
        self.assertEqual([did for did, _ in r.requests], ["d2"], "Hermes runs only the request to it")
        self.assertEqual(len(r.guest_asked), 1, "Tek's Hermes runs the question to Tek")
        self.assertIn("crash in PR twelve", r.guest_asked[0][1])


def card_lane(lid, model, summary):
    return {"id": lid, "title": "t", "model": model, "state": "done", "t1": 1.0,
            "card": {"title": "c", "summary": summary, "facts": [], "unknowns": [], "sources": []}}


def conductor(t, *asks):
    return [{"t": t, "conductor": {"v": 1, "asks": list(asks)}}]


BOATS = "How many boat sandboxes are live right now?"


def lane_card_call():
    """A request whose TV lanes finish while the owner talks and the voice answers, then one he moved on from."""
    ask = {"id": "a1", "call": "{call}", "text": BOATS, "state": "running", "lanes": []}
    sol = card_lane("a1-1", "sol 6.2", "9 boat sandboxes live, all idle.")
    haiku = card_lane("a1-2", "haiku 5.5", "The oldest boat is three days old.")
    return (turn(5, 9, "user", BOATS, "u1") + delegation(8.8, "d1", "boat sandboxes")
            + turn(9, 10, "assistant", "Let me check.", "a1") + lane("d1", "fast", 1.5, "Checking the boats.")
            + hermes("d1", 4, "The boat sandboxes are on the TV now.")
            + conductor(12, {**ask, "lanes": [{**sol, "state": "running", "card": {}}]})
            + turn(29, 34, "user", "Hmm, okay, give me a second", "u2")
            + conductor(30, {**ask, "lanes": [sol]}) + turn(34.2, 36, "assistant", "Sure.", "a2")
            + turn(50, 53, "user", "What's the weather like today?", "u3") + delegation(52.8, "d2", "weather")
            + hermes("d2", 3, "Sunny and mild.") + conductor(70, {**ask, "lanes": [sol, haiku]}))


class LaneCardsOnTheCall(unittest.TestCase):
    """Task E (11-27): the conductor's lane cards only reached the TV; none of them was heard on the call."""

    def test_a_lane_card_does_not_race_background_but_still_reaches_the_ledger(self):
        import asyncio
        with tempfile.TemporaryDirectory() as d:
            state = Path(d) / "state.json"
            state.write_text(json.dumps({"v": 1, "asks": []}))
            r = replay.Replay([{"t": 0.5, "src": "provider", "rx": {"type": "session.started"}}] + lane_card_call(),
                              conductor=state)
            asyncio.run(r.run())
        spoken = [(t, kw) for t, ev, kw in r.cards if ev == "lanes.card_spoken"]
        skipped = [(t, kw) for t, ev, kw in r.cards if ev == "lanes.card_skipped"]
        self.assertEqual(spoken, [], r.cards)
        self.assertEqual([(kw["reason"], kw["lanes"]) for _, kw in skipped],
                         [("background_owns", ["a1-1"]), ("background_owns", ["a1-2"])])
        # R34: d1's Hermes answer reached the voice (delegation.spoken) before either card was skipped, so the rubric
        # can credit both cards to it; d2's answer is a different ask.
        said = [(t, kw["did"]) for t, ev, kw in r.cards if ev == "delegation.spoken"]
        self.assertIn("d1", [d for _, d in said], r.cards)
        first = min(t for t, d in said if d == "d1")
        self.assertTrue(all(t >= first for t, _ in skipped), (first, skipped))
        self.assertEqual([kw.get("did") for _, kw in skipped], ["d1", "d1"], skipped)  # the rubric joins on this did
        earlier = [(t, kw) for t, ev, kw in r.cards if ev == "lanes.card_earlier_spoken"]
        self.assertEqual(earlier, [], r.cards)
        self.assertTrue(any(res["by"].startswith("lane:") for i in r.ledger_items for res in i["results"]),
                        "every finished card is a result on its request's item")


    def _run_conductor(self, rows):
        import asyncio
        with tempfile.TemporaryDirectory() as d:
            state = Path(d) / "state.json"
            state.write_text(json.dumps({"v": 1, "asks": []}))
            r = replay.Replay([{"t": 0.5, "src": "provider", "rx": {"type": "session.started"}}] + rows, conductor=state)
            asyncio.run(r.run())
        return r

    def test_r35_background_owns_skip_comes_before_the_slow_answers_delegation_spoken(self):
        # R35: background_owns is true while the delegation is "active", so a lane card that finishes during a slow
        # Hermes answer is skipped BEFORE delegation.spoken (live: 12 of 72). The rubric must still credit it.
        import sys
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "rubric"))
        import call_rubric
        ask = {"id": "a1", "call": "{call}", "text": BOATS, "state": "running", "lanes": []}
        sol = card_lane("a1-1", "sol 6.2", "9 boat sandboxes live, all idle.")
        rows = (turn(5, 9, "user", BOATS, "u1") + delegation(8.8, "d1", "boat sandboxes")
                + turn(9, 10, "assistant", "Let me check.", "a1") + hermes("d1", 60, "The boat sandboxes are on the TV.")
                + conductor(20, {**ask, "lanes": [sol]}))
        r = self._run_conductor(rows)
        skipped = [(t, kw) for t, ev, kw in r.cards if ev == "lanes.card_skipped"]
        said = [t for t, ev, kw in r.cards if ev == "delegation.spoken" and kw["did"] == "d1"]
        self.assertEqual([(kw["reason"], kw["did"]) for _, kw in skipped], [("background_owns", "d1")], r.cards)
        self.assertTrue(said and skipped[0][0] < said[0], (skipped, said))  # skip FIRST, answer later
        # score the emitter's own events through the real rubric scorer
        W = 1_800_000_000.0
        rows = ([{"ev": "call.created", "profile": "fixture", "rev": "r", "t": 0, "wall": W},
                 {"ev": "call.start", "t": 0.01, "wall": W + 0.01}]
                + [{"ev": e, "t": t, "wall": W + t, **kw} for t, e, kw in r.cards])
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "2026-01-01" / "call.jsonl"
            p.parent.mkdir()
            p.write_text("\n".join(json.dumps(x) for x in rows) + "\n")
            c = call_rubric.score_call(str(p))
        self.assertEqual((c["cards_covered"], c["cards_stale"]), (1, 0), c)

    def test_r35_a_lane_that_died_on_sigint_is_cancelled_not_failed(self):
        ask = {"id": "a1", "call": "{call}", "text": BOATS, "state": "running", "lanes": []}
        dead = {**card_lane("a1-1", "sol 6.2", ""), "state": "failed", "err": "exit 130", "card": {}}
        broke = {**card_lane("a1-2", "haiku 5.5", ""), "state": "failed", "err": "exit 1: boom", "card": {}}
        tmo = {**card_lane("a1-3", "haiku 5.5", ""), "state": "failed", "err": "timed out", "card": {}}
        nosum = card_lane("a1-4", "haiku 5.5", "")
        killed = {**card_lane("a1-5", "haiku 5.5", ""), "state": "failed", "err": "exit 137: Killed", "card": {}}
        tail = {**card_lane("a1-6", "sol 6.2", ""), "state": "failed", "err": "exit 130: interrupted", "card": {}}
        rows = (turn(5, 9, "user", BOATS, "u1") + delegation(8.8, "d1", "boat sandboxes")
                + hermes("d1", 4, "The boat sandboxes are on the TV.")
                + conductor(30, {**ask, "lanes": [dead, broke, tmo, nosum, killed, tail]}))
        r = self._run_conductor(rows)
        got = {kw["lanes"][0]: kw["reason"] for _, ev, kw in r.cards if ev == "lanes.card_skipped"}
        self.assertEqual(got, {"a1-1": "cancelled", "a1-2": "failed", "a1-3": "failed", "a1-4": "failed",
                               "a1-5": "failed", "a1-6": "cancelled"}, r.cards)


def said_to(r, did):
    """(t, words) of every line handed to the voice for one request, in order."""
    return [(t, "".join(c.get("text", "") for c in e.get("content", []))[len(replay.FINAL):].strip())
            for t, e in r.sent if e.get("delegation_item_id") == did]


def replay_rows(rows, **kw):
    import asyncio
    r = replay.Replay([{"t": 0.5, "src": "provider", "rx": {"type": "session.started"}}] + rows, **kw)
    return r, asyncio.run(r.run())


@patch("quiet_mode.enabled", lambda: False)
class HermesPathNeverSilent(unittest.TestCase):
    """Task H, 11-27: the deep-answer path was slow or silent. Chat turns took 24.9, 232 and 338 s with one receipt
    and then silence; background agents answered in 5.5-16 s (calls 120608 and 121336). Call 114034 folded its one
    request into a chat turn already running from outside the call: no receipt, then 184 s of silence."""

    def test_an_idle_chat_still_runs_the_request_as_a_background_agent(self):
        rows = (turn(5, 10, "user", "How are the garden sensors doing this week?", "u1")
                + delegation(9.8, "d1", "garden sensors") + turn(10, 11, "assistant", "Let me check.", "a1")
                + hermes("d1", 6, "Both sensors report and the soil is damp."))
        r, report = replay_rows(rows)
        self.assertEqual(r.backgrounded, ["d1"], "the fast path is the background agent")
        self.assertEqual([s for s in r.submitted if s[1] == "d1" and s[1] not in r.backgrounded], [])
        self.assertLess(report["own_answer_s"]["d1"], 10)

    def test_a_chat_busy_from_outside_the_call_is_never_submitted_into_even_with_chat_turns_on(self):
        # 114034: the chat's own turn was running (typed in the app); prompt.submit folded the request ("steered").
        rows = ([{"t": 0, "chat_busy_until": 300}]
                + turn(30, 35, "user", "How are the garden sensors doing this week?", "u1")
                + delegation(35.6, "d1", "garden sensors") + turn(36, 37, "assistant", "Let me look.", "a1")
                + hermes("d1", 7, "Both sensors report and the soil is damp."))
        import mobile_live
        with patch.object(mobile_live, "CHAT_TURNS", True, create=True):
            r, report = replay_rows(rows)
        self.assertEqual(r.chat_submits, [], "a busy chat never gets a prompt.submit (it redirects the owner's turn)")
        self.assertEqual(report["held"], [])
        self.assertLess(report["own_answer_s"]["d1"], 12)

    def test_a_submit_that_folds_anyway_still_gets_its_own_answer(self):
        # The race: the chat looked idle at resume, then a turn began before the submit landed.
        rows = ([{"t": 0, "chat_fold_submits": True}]
                + turn(30, 35, "user", "How full is the backup drive?", "u1")
                + delegation(35.6, "d1", "backup drive") + turn(36, 37, "assistant", "Let me look.", "a1")
                + hermes("d1", 5, "The backup drive has 210 gigabytes free."))
        import mobile_live
        with patch.object(mobile_live, "CHAT_TURNS", True, create=True):
            r, report = replay_rows(rows)
        self.assertIn("d1", r.backgrounded, "a folded request runs again as a background agent")
        self.assertEqual(report["held"], [])
        self.assertIn("210 gigabytes", report["answers"].get("d1", ""))

    def test_a_long_request_hears_no_stock_receipt_and_still_gets_its_answer(self):
        # 120608 at 84.9 s: one receipt at 8 s, then 224 s of silence before the chat turn answered. The owner, 11-27: after
        # the kickoff the voice does not have to say anything: one receipt line, no progress or cap lines after it.
        rows = (turn(80, 84.5, "user", "Sort every photo from the trip into albums by day", "u1")
                + delegation(84.9, "d1", "sort the trip photos") + turn(85, 86, "assistant", "Let me check.", "a1")
                + hermes("d1", 232, "The trip photos are sorted into six albums."))
        import mobile_live
        r, report = replay_rows(rows)
        lines = said_to(r, "d1")
        status = [(round(t - 84.9, 1), x) for t, x in lines if mobile_live.status_line(x)]
        self.assertEqual(status, [])
        self.assertFalse([x for _, x in lines if "seconds so far" in x or x.startswith("No answer")], lines)
        self.assertIn("sorted into six albums", report["answers"].get("d1", ""), "the late answer is still spoken")


    def test_no_progress_line_while_owner_is_talking(self):
        rows = (turn(5, 10, "user", "Check how much of my usage I have left across every account", "u1")
                + delegation(9.8, "d1", "usage left") + turn(10, 11, "assistant", "On it.", "a1")
                + hermes("d1", 120, "You have about forty percent left on the main account.")
                + [{"t": 14.0, "src": "provider", "rx": {"type": "turn.created", "turn": {"id": "u2", "role": "user",
                                                                                          "transcript": "And"}}},
                   {"t": 14.0, "input_loud": True}, {"t": 50.0, "input_loud": False},
                   {"t": 50.2, "src": "provider", "rx": {"type": "turn.done", "turn": {
                       "id": "u2", "role": "user", "transcript": "And a long story about the bike ride that keeps going"}}}])
        import mobile_live
        r, _ = replay_rows(rows)
        status = [t for t, x in said_to(r, "d1") if mobile_live.status_line(x)]
        self.assertFalse([t for t in status if 14.0 <= t < 50.2], status)
        self.assertEqual(status, [])  # no factual partial in this tape, even after speech ends

    def test_a_quick_background_answer_hears_no_status_line(self):
        rows = (turn(5, 10, "user", "What is on my calendar today?", "u1") + delegation(9.8, "d1", "calendar")
                + turn(10, 11, "assistant", "One sec.", "a1") + hermes("d1", 4, "Just the dentist at nine thirty."))
        import mobile_live
        r, _ = replay_rows(rows)
        self.assertEqual([x for _, x in said_to(r, "d1") if mobile_live.status_line(x)], [])


@patch("quiet_mode.enabled", lambda: False)
class OneStatusBudget(unittest.TestCase):
    """11-27 15:14 call: spoken status lines every few seconds. Each request ran its own receipt/progress/cap timer with
    only a 10 s progress-only guard, so concurrent requests each spoke (receipts 5 s apart), a deferred progress line
    landed seconds before the next mark, and a receipt played right after the voice's ack. One call-wide budget now:
    no status line within STATUS_GAP of any earlier status line or ack."""

    def status_times(self, r):
        import mobile_live
        return sorted(t for t, e in r.sent
                      if mobile_live.status_line("".join(c.get("text", "") for c in e.get("content", []))))

    def test_concurrent_requests_and_an_ack_never_burst_status_lines(self):
        # Shape of 151433 at 1362-1460 s (times shifted, words invented): two requests 8 s apart, a third 60 s later
        # with its ack; status lines then came at +10.5, +15.9, +30, +49.4, +70.9, +76.2 and +97.9 s.
        rows = (turn(8, 12, "user", "Restart the garden sensor hub please", "u1") + delegation(12.5, "dA", "restart hub")
                + turn(12.6, 14, "assistant", "Restarting it now.", "a1")
                + hermes("dA", 45.3, "The garden sensor hub is back up.")
                + turn(16, 20, "user", "And check the backup drive health too", "u2") + delegation(20.4, "dB", "backup")
                + turn(20.5, 22, "assistant", "Checking the drive.", "a2")
                + hermes("dB", 101.4, "The backup drive is healthy.")
                + turn(76, 80.5, "user", "Can you list the open bike repair tickets", "u3")
                + delegation(80.7, "dC", "bike tickets") + turn(80.8, 82.5, "assistant", "Let me look.", "a3")
                + hermes("dC", 42.9, "There are two open bike repair tickets."))
        import mobile_live
        r, report = replay_rows(rows)
        acks = [14, 22, 82.5]
        status = self.status_times(r)
        spoken = sorted([(t, "ack") for t in acks] + [(t, "status") for t in status])
        close = [(a, b) for a, b in zip(spoken, spoken[1:]) if b[1] == "status" and b[0] - a[0] < getattr(mobile_live, "STATUS_GAP", 45) - 1]
        self.assertEqual(close, [], ("a status line within the gap of an earlier ack/status line", spoken))
        self.assertEqual(status, [])  # no factual partial in this tape
        self.assertEqual(report["unanswered"], [])


    def test_concurrent_long_requests_hear_no_stock_receipts(self):
        rows = (turn(8, 12, "user", "Re-index the photo library", "u1") + delegation(12.2, "dA", "re-index photos")
                + turn(12.3, 14, "assistant", "Starting that.", "a1") + hermes("dA", 200, "The photo library is re-indexed.")
                + turn(14.5, 17, "user", "And defrag the old backup disk", "u2") + delegation(17.2, "dB", "defrag disk")
                + turn(17.3, 19, "assistant", "On it.", "a2") + hermes("dB", 200, "The old backup disk is defragmented."))
        import mobile_live
        r, report = replay_rows(rows)
        lines = sorted((t, did, x) for did in ("dA", "dB") for t, x in said_to(r, did) if mobile_live.status_line(x))
        self.assertEqual(lines, [])
        self.assertFalse([x for _, _, x in lines if "seconds" in x or x.startswith("No answer")], lines)
        self.assertEqual(report["unanswered"], [])

    def test_acks_of_new_requests_cannot_starve_or_repeat_a_long_requests_line(self):
        # 151433 replayed through the budget: a new request every 20-60 s, each acked, held one cap to 293 s. There is
        # no cap line now: the long request hears its one receipt and no more.
        rows = (turn(8, 12, "user", "Rebuild the whole media index", "u1") + delegation(12.2, "dA", "rebuild index")
                + turn(12.3, 14, "assistant", "Starting the rebuild.", "a1") + hermes("dA", 260, "The media index is rebuilt."))
        for i, t in enumerate(range(40, 260, 30)):
            rows += (turn(t - 3, t, "user", f"Quick question {i} about the lamps", f"q{i}")
                     + delegation(t + 0.2, f"q{i}", f"lamps {i}") + turn(t + 0.3, t + 2, "assistant", "One sec.", f"k{i}")
                     + hermes(f"q{i}", 4, f"Lamp answer {i}."))
        import mobile_live
        r, report = replay_rows(rows)
        status = [(t, x) for t, x in said_to(r, "dA") if mobile_live.status_line(x)]
        self.assertLessEqual(len(status), 1, status)
        self.assertFalse([x for t, x in status if x.startswith("No answer") or "seconds so far" in x], status)
        lines = sorted(t for t, e in r.sent
                       if mobile_live.status_line("".join(c.get("text", "") for c in e.get("content", []))))
        self.assertTrue(all(b - a >= mobile_live.STATUS_GAP - 1 for a, b in zip(lines, lines[1:])), lines)


class RequestLedgerOnTheCall(unittest.TestCase):
    """Task K (11-27 15:14 call): the voice said "I'll start the hill climbs" twice and nothing started; the next
    background agent had no memory of the promise. Every delegation is a ledger item; an action's answer that claims
    work started with no proof is not spoken as fact; the call's ledger goes into the next agent's prompt."""

    def test_an_unproven_start_claim_is_not_spoken_as_fact(self):
        rows = (turn(5, 9, "user", "Kick off the garden hill climb now", "u1") + delegation(9.0, "d1", "kick off the garden hill climb")
                + turn(9.1, 10, "assistant", "Okay.", "a1") + hermes("d1", 4, "Kicked it off, it is running now."))
        r, report = replay_rows(rows)
        said = report["answers"].get("d1", "")
        self.assertIn("haven't confirmed", said)
        self.assertIn("running now", said, "the agent's own words are never discarded")
        item = r.ledger_items[0]
        self.assertEqual((item["kind"], item["proven"], item["claimed_not_started"]), ("action", False, True))
        self.assertEqual(r.counts.get("unproven_claims"), 1)

    def test_a_start_claim_with_proof_is_spoken_and_the_proof_is_recorded(self):
        rows = (turn(5, 9, "user", "Kick off the garden hill climb now", "u1") + delegation(9.0, "d1", "kick off the garden hill climb")
                + turn(9.1, 10, "assistant", "Okay.", "a1")
                + hermes("d1", 4, "Kicked it off, it is running now.\nPROOF: kanban t_ab12 garden hill climb"))
        import mobile_live
        with patch.object(mobile_live, "proof_exists", return_value=True) as check:
            r, report = replay_rows(rows)
        check.assert_called_once()
        said = report["answers"].get("d1", "")
        self.assertIn("running now", said)
        self.assertNotIn("PROOF", said)
        self.assertNotIn("haven't confirmed", said)
        item = r.ledger_items[0]
        self.assertEqual((item["proven"], item["state"]), (True, "running"))
        self.assertEqual([(x["kind"], x["ref"]) for x in item["receipts"]], [("kanban", "t_ab12")])
        self.assertFalse(r.counts.get("unproven_claims"))

    def test_a_slow_proof_check_does_not_move_the_answer_on_the_replay_clock(self):
        # z0live#219: the 12:32 call's answers carry PROOF lines, and each check shells out (`hermes kanban show`,
        # ~2.9 s of real time) in a thread. The replay fed the next rows meanwhile, so the recorded clock ran ~300 s
        # ahead and the answer was "spoken" 100-440 s late, by a different amount on every run. Off-loop work must
        # take no time on the replay clock: the answer lands when Hermes answered.
        import time as real
        import mobile_live
        rows = (turn(5, 9, "user", "Kick off the garden hill climb now", "u1") + delegation(9.0, "d1", "kick off the garden hill climb")
                + turn(9.1, 10, "assistant", "Okay.", "a1")
                + hermes("d1", 4, "Kicked it off, it is running now.\nPROOF: kanban t_ab12 garden hill climb")
                + [{"t": 14.0 + i, "input_loud": i % 2 == 0} for i in range(400)])  # the call goes on meanwhile

        def slow_check(kind, ref, profile=""):
            real.sleep(0.4)  # what one real proof check costs, give or take
            return True

        with patch.object(mobile_live, "proof_exists", slow_check):
            _, report = replay_rows(rows)
        self.assertEqual(report["own_answer_s"].get("d1"), 4.0, "the proof check advanced the replay clock")

    def test_a_proof_line_that_does_not_check_out_is_not_proof(self):
        rows = (turn(5, 9, "user", "Kick off the garden hill climb now", "u1") + delegation(9.0, "d1", "kick off the garden hill climb")
                + turn(9.1, 10, "assistant", "Okay.", "a1") + hermes("d1", 4, "Started it.\nPROOF: kanban t_nope"))
        import mobile_live
        with patch.object(mobile_live, "proof_exists", return_value=False):
            r, report = replay_rows(rows)
        self.assertIn("haven't confirmed", report["answers"].get("d1", ""))
        self.assertEqual((r.ledger_items[0]["proven"], r.counts.get("ledger_proof_rejected")), (False, 1))

    def test_an_honest_no_is_spoken_as_it_is_and_blocks_the_item(self):
        rows = (turn(5, 9, "user", "Eject the blue drive", "u1") + delegation(9.0, "d1", "eject the blue drive")
                + turn(9.1, 10, "assistant", "Okay.", "a1")
                + hermes("d1", 4, "Nothing started: the drive is busy, close the photo app first."))
        r, report = replay_rows(rows)
        self.assertEqual(report["answers"].get("d1", ""), "Nothing started: the drive is busy, close the photo app first.")
        self.assertEqual((r.ledger_items[0]["state"], r.ledger_items[0]["claimed_not_started"]), ("blocked", False))

    def test_a_read_only_request_with_an_action_word_is_a_question(self):
        rows = (turn(5, 9, "user", "Tell me what the last run found", "u1") + delegation(9.0, "d1", "tell me what the last run found")
                + turn(9.1, 10, "assistant", "Okay.", "a1") + hermes("d1", 4, "The last run finished with two failures."))
        r, report = replay_rows(rows)
        self.assertEqual(report["answers"].get("d1", ""), "The last run finished with two failures.")
        self.assertEqual((r.ledger_items[0]["kind"], r.ledger_items[0]["state"]), ("question", "done"))

    def test_a_question_answer_is_a_result_and_the_next_agent_reads_it(self):
        rows = (turn(5, 9, "user", "How many ferns are in the greenhouse", "u1") + delegation(9.0, "d1", "how many ferns are in the greenhouse")
                + turn(9.1, 10, "assistant", "Let me look.", "a1") + hermes("d1", 3, "There are twelve ferns in the greenhouse.")
                + turn(30, 34, "user", "And how many of them are tall", "u2") + delegation(34.0, "d2", "how many of the ferns are tall")
                + turn(34.1, 35, "assistant", "One sec.", "a2") + hermes("d2", 3, "Five of them are tall."))
        r, _ = replay_rows(rows)
        first = next(i for i in r.ledger_items if "greenhouse" in i["text"])
        self.assertEqual((first["kind"], first["state"]), ("question", "done"))
        prompts = {did: text for _, did, text in r.submitted}
        self.assertNotIn("twelve ferns", prompts["d1"])
        self.assertIn("twelve ferns", prompts["d2"], "the earlier answer of this call is in the next agent's prompt")
        self.assertLess(prompts["d2"].index("twelve ferns"), prompts["d2"].index("Request: "))

    def test_an_unproven_action_hears_one_honest_line_after_120_s_and_no_other_progress(self):
        rows = (turn(5, 9, "user", "Please install the new garden sensor driver", "u1")
                + delegation(9.0, "d1", "install the new garden sensor driver") + turn(9.1, 10, "assistant", "On it.", "a1")
                + hermes("d1", 300, "The driver is installed."))
        import mobile_live
        with patch.object(mobile_live.quiet_mode, "enabled", return_value=False):
            r, _ = replay_rows(rows)
        status = [(round(t - 9, 1), x) for t, x in said_to(r, "d1") if mobile_live.status_line(x)]
        self.assertEqual(len(status), 1, status)
        self.assertIn("no proof that one started", status[0][1])
        self.assertTrue(120 <= status[0][0] <= 175, status)
        self.assertFalse(mobile_live.promises_new_work(status[0][1]))

    def test_quiet_slow_answer_has_only_the_cap_then_the_answer(self):
        rows = (turn(5, 9, "user", "Count the samples in the archive", "u1")
                + delegation(9.0, "d1", "count the samples in the archive")
                + turn(9.1, 10, "assistant", "I'll check.", "a1")
                + hermes("d1", 150, "The archive has twelve samples."))
        import mobile_live
        with patch.object(mobile_live.quiet_mode, "enabled", return_value=True):
            r, report = replay_rows(rows)
        status = [(round(t - 9, 1), x) for t, x in said_to(r, "d1") if mobile_live.status_line(x)]
        self.assertEqual(len(status), 1, status)
        self.assertEqual(status[0][0], 90)
        self.assertIn("No answer on that after 90 seconds", status[0][1])
        self.assertEqual(report["answers"]["d1"], "The archive has twelve samples.")



if __name__ == "__main__":
    unittest.main()
