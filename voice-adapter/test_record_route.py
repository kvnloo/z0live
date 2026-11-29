"""Record questions on a call (t_47576421, choice 3): the classifier, the routing decision, and what the call does
with a routed request (holding line, no lane, no status shortcut, Hermes answers).

The recorded-call cases live in the owner's evidence dir, not this public repo: the recorded-words test runs when that
file is there and skips when it is not."""
import asyncio
import json
import os
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

import call_recall
import mobile_live
import record_route as rr

EVIDENCE = Path(os.environ.get("Z0LIVE_RECORD_EVAL", Path.home() / ".local/state/memory-hillclimb/recall-r3-20261128/r8/call"))

RECORD = [
    "Did I already approve restarting the dashboard backend?",
    "Didn't I ask for turbo mode earlier today?",
    "I already answered that question, didn't I",
    "Do I not have a fork of the react flow repository on GitHub?",
    "Does that already exist as a plugin?",
    "Oh no, that already exists, it's a plugin",
    "Is there already an issue for sending pen drawings into the call?",
    "Where is the list of open questions that only I can answer?",
    "Where's the config file for the tv pages?",
    "What's the status of the open source factory?",
    "Can you give me the status on the hill climbs?",
    "How far did we get on the local model hill climb?",
    "What happened to the voice benchmark we started?",
    "Which models did we try for the real time voice?",
    "What did we decide about the second voice on calls?",
    "Have we already built a second voice on the same call?",
    "What is running based on all of my asks?",
    "As we discussed last time, what did I ask you to build?",
]
ORDINARY = [
    "Delete the old release branch",
    "When is the boat inspection?",
    "What is the capital of Canada?",
    "Where's the start call button? There's no instant call.",
    "What is the Studio's address",
    "Wait, what is Excalidraw? What does that have to do with anything",
    "Can you repeat the question? I kind of cut off",
    "How many lanes are running right now? Can you see",
    "Can you give me a TLDR on all the work that's running right now?",
    "You keep giving me updates again, like every couple seconds. Spin up an agent to fix that",
    "Just do everything all at once. Build the dependency graph. Max parallelism",
    "Yeah, can you just talk in English? I don't like the accent",
    "Uh, do you have permission",
    "Will it distinguish and not confuse you",
    "How can we make sure there's no context rot across models",
    "Yeah, go ahead and make the changes for me",
    "Hey, what caused the glass crash in the second pull request?",
    "I think the glare is just from the light in the room",
    "Thank you",
    "Yeah",
]


class ClassifierTests(unittest.TestCase):
    def test_record_questions_are_caught(self):
        for text in RECORD:
            self.assertTrue(rr.is_record_question(text), text)

    def test_ordinary_requests_are_not(self):
        for text in ORDINARY:
            self.assertFalse(rr.is_record_question(text), text)

    def test_short_follow_up_counts_only_after_a_record_question(self):
        after = [{"role": "user", "text": "Did I already approve the restart?"}, {"role": "assistant", "text": "Checking."}]
        self.assertTrue(rr.is_record_question("And where is it?", after))
        self.assertFalse(rr.is_record_question("And where is it?", [{"role": "user", "text": "Delete the old branch"}]))
        self.assertFalse(rr.is_record_question("And where is it?"))

    def test_the_recorded_misses_and_ordinary_turns(self):
        file = EVIDENCE / "classifier_eval.json"
        if not file.exists():
            self.skipTest("no recorded-call evidence on this machine")
        data = json.loads(file.read_text())
        # Pin the measured numbers: a rule change that moves them must be a conscious one.
        self.assertEqual(sum(rr.is_record_question(x["text"]) for x in data["miss"]), 7)
        self.assertEqual(sum(rr.is_record_question(x["text"]) for x in data["ordinary"]), 0)
        self.assertEqual(len(data["ordinary"]), 24)


class RouteDecisionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="record-route-"))
        p = mock.patch.object(call_recall, "OFF", self.tmp / "seam-off")
        p.start()
        self.addCleanup(p.stop)
        self.env = mock.patch.dict(os.environ, {}, clear=False)
        self.env.start()
        os.environ.pop("Z0LIVE_RECORD_ROUTE", None)
        self.addCleanup(self.env.stop)

    def test_the_owner_call_routes_a_record_question(self):
        self.assertTrue(rr.routed("Did I already approve the restart?"))
        self.assertFalse(rr.routed("Delete the old release branch"))

    def test_a_guest_is_never_routed(self):
        self.assertFalse(rr.routed("Did I already approve the restart?", guest=True))

    def test_env_off_and_the_seam_off_file_turn_it_off(self):
        os.environ["Z0LIVE_RECORD_ROUTE"] = "off"
        self.assertFalse(rr.routed("Did I already approve the restart?"))
        os.environ.pop("Z0LIVE_RECORD_ROUTE")
        (self.tmp / "seam-off").write_text("")
        self.assertFalse(rr.routed("Did I already approve the restart?"))


class CallRoutingTests(unittest.IsolatedAsyncioTestCase):
    def call(self, user="", exchanges=()):
        call = mobile_live.Call.__new__(mobile_live.Call)
        call.protocol = types.SimpleNamespace(exchanges=list(exchanges), turn_text={"user": user}, seen=set(),
                                              last_request="")
        call.manager = types.SimpleNamespace(http=None)
        call.profile, call.closed, call.latest_did, call.context_text = "tek", False, "d1", ""
        call.counts, call.traces, call.spoken, call.events = mobile_live.Counter(), [], [], []
        call.approvals, call.approval_quiet_until, call.relay = [], float("-inf"), None
        call.trace = lambda event, **kw: call.traces.append((event, kw))
        call.say_first = lambda did, text: call.spoken.append(text) or True
        call.speak_for = lambda did, text, **kw: call.spoken.append("HERMES:" + text)
        call.lane_command = lambda did, request: False
        call.bot_ask = lambda did, request: False
        call.ledger_open = lambda did, request: None
        call.ledger_answer = lambda did, answer: asyncio.sleep(0, answer)
        call.watch_lane_cards = lambda did, request: None
        call.receipt = lambda did, job: asyncio.sleep(0)
        call.spawn = lambda coro: asyncio.ensure_future(coro)
        call.pending_delegations = set()
        call.ack_due, call.passthru, call.hermes_path = False, None, {}

        async def status_answer(did, request):
            call.events.append("status")
            return False

        async def tier_lanes(did, request):
            call.events.append("lanes")

        async def ask_hermes(did, request):
            call.events.append("hermes")
            return "It is in the ledger."
        call.status_answer, call.tier_lanes, call.ask_hermes = status_answer, tier_lanes, ask_hermes
        return call

    async def run_delegate(self, call, request):
        with mock.patch.object(mobile_live, "TIERS_ON", True), mock.patch.object(call_recall, "OFF", Path("/nonexistent/seam-off")), \
                mock.patch.dict(os.environ, {"Z0LIVE_RECORD_ROUTE": "on"}):
            await call.host_delegate("d1", request)
            await asyncio.sleep(0)

    async def test_a_record_question_gets_a_holding_line_and_hermes_with_no_lane_and_no_status_read(self):
        call = self.call()
        await self.run_delegate(call, "Did I already approve restarting the backend?")
        self.assertEqual(call.spoken[0], rr.HOLDING)
        self.assertEqual(call.spoken[-1], "HERMES:It is in the ledger.")
        self.assertIn("hermes", call.events)
        self.assertNotIn("lanes", call.events)
        self.assertNotIn("status", call.events)
        self.assertEqual(call.counts["record_routed"], 1)

    async def test_an_ordinary_request_keeps_the_lanes_and_the_status_check(self):
        call = self.call()
        await self.run_delegate(call, "What is the capital of Canada?")
        self.assertEqual(sorted(call.events), ["hermes", "lanes", "status"])
        self.assertNotIn(rr.HOLDING, call.spoken)
        self.assertEqual(call.counts["record_routed"], 0)

    async def test_kevins_own_words_route_a_paraphrased_request(self):
        call = self.call(user="Did I not already answer that?")
        await self.run_delegate(call, "Check the restart answer")
        self.assertNotIn("lanes", call.events)

    async def test_a_guest_call_is_untouched(self):
        call = self.call()
        call.profile = "guest"
        await self.run_delegate(call, "Did I already approve restarting the backend?")
        self.assertIn("lanes", call.events)

    async def test_the_hermes_prompt_says_to_look_it_up_only_for_a_routed_request(self):
        call = self.call()
        call.host_context = lambda did=None, ledger=True: "CALL CONTEXT"
        call.ledger_brief = lambda did, *a, **kw: ""
        self.assertNotIn("Look it up", call.side_request("did it land", did="d1"))
        call.record_dids = {"d1"}
        self.assertIn("Look it up", call.side_request("did it land", did="d1"))


if __name__ == "__main__":
    unittest.main()
