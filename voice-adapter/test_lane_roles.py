"""Each lane gets its own role, and the ask decides how many lanes race."""
import os
import re
import unittest
from unittest import mock

os.environ.setdefault("HERMES_VOICE_ENGINE", "gpt-live")
import game_facts  # noqa: E402
import lane_replies  # noqa: E402
import test_tiers  # noqa: E402
import tiers  # noqa: E402

FIVE = [{"provider": "p", "model": "haiku"}] * 5
ROLE = re.compile(r"^Your lane's role: ([^.]+)\.", re.M)


def recording_ask(answer):
    prompts = []

    async def ask(http, binding, system, user, timeout):
        prompts.append(system)
        return {"text": answer(system), "first_s": 0.1}
    return ask, prompts


def roles_in(prompts):
    return [m.group(1) for m in map(ROLE.search, prompts) if m]


class Sizing(unittest.TestCase):
    def test_a_general_ask_races_every_lane_on_one_prompt(self):
        self.assertEqual([role for _, role in tiers.plan("What's the boiling point on Everest?", FIVE)], [None] * 5)

    def test_each_facet_gets_one_lane_and_the_critic_checks_it(self):
        names = lambda ask: [role.name for _, role in tiers.plan(ask, FIVE)]
        self.assertEqual(names("Is my phone showing the game?"), ["live-state reader", "critic"])
        self.assertEqual(names("Why is work stalled? What did I ask for earlier?"),
                         ["diagnoser", "cards/lanes checker", "history recall", "critic"])
        self.assertEqual(len(names("Why do you keep saying zero lanes are running when the TV showed 10 before?")), 5)

    def test_a_tier_never_runs_more_lanes_than_it_has_and_router_lanes_get_no_role(self):
        router = {"provider": "custom", "model": "vllm-sr/turbo", "base_url": "http://router"}
        lanes = tiers.plan("Why is work stalled? What did I ask for earlier?", [FIVE[0], router, FIVE[0]])
        self.assertEqual([(b["model"], r and r.name) for b, r in lanes],
                         [("haiku", "diagnoser"), ("haiku", "cards/lanes checker"), ("vllm-sr/turbo", None)])


class Race(unittest.IsolatedAsyncioTestCase):
    async def test_every_lane_is_asked_with_a_different_role(self):
        ask, prompts = recording_ask(lambda system: "SKIP")
        with mock.patch.object(tiers, "ask", ask):
            _, _, _, errors = await tiers.race(None, "fast", FIVE, "", "Why is the game not following my body?")
        self.assertEqual(roles_in(prompts), ["live-state reader", "diagnoser", "critic"])
        self.assertEqual(set(errors), {"haiku (live-state reader)", "haiku (diagnoser)", "haiku (critic)"})

    async def test_a_general_ask_has_no_role_prefix(self):
        ask, prompts = recording_ask(lambda system: "About 70 C.")
        with mock.patch.object(tiers, "ask", ask):
            text, _, _, _ = await tiers.race(None, "fast", FIVE[:2], "", "Boiling point on Everest?")
        self.assertEqual((text, roles_in(prompts)), ("About 70 C.", []))


class OwnerCall(test_tiers.Call):
    read_lanes = test_tiers.live.Call.read_lanes

    def __init__(self):
        super().__init__()
        self.profile, self.findings, self.traced = "owner", {}, []

    def trace(self, ev, **kw):
        super().trace(ev, **kw)
        self.traced.append({"ev": ev, **kw})


class Routing(unittest.IsolatedAsyncioTestCase):
    async def test_an_owner_ask_about_live_state_is_answered_by_key_from_role_lanes(self):
        call = OwnerCall()
        ask, prompts = recording_ask(lambda system: "game_input" if "role: diagnoser" in system else "SKIP")
        cfg = {"fast": FIVE[:3], "medium": FIVE[:3]}
        with (mock.patch.object(tiers, "ask", ask), mock.patch.object(tiers, "load", lambda: cfg),
              mock.patch.object(game_facts, "read", mock.AsyncMock(return_value=({}, None)))):
            await call.tier_lanes("d1", "The bending in the avatar game is not working")
        self.assertEqual(call.spoke, [lane_replies.HANDOFFS["game_input"]])
        tier = next(e for e in call.traced if e["ev"] == "lanes.tier")
        self.assertEqual(tier["roles"], ["live-state reader", "diagnoser", "critic"])

    async def test_a_general_owner_ask_keeps_the_fast_answer_race(self):
        call = OwnerCall()
        with (mock.patch.object(tiers, "ask", test_tiers.fake_ask({"haiku": "About 70 C.", "sonnet": "SKIP",
                                                                    "opus": "SKIP"})),
              mock.patch.object(tiers, "load", lambda: test_tiers.CFG)):
            await call.tier_lanes("d1", "Boiling point on Everest?")
        self.assertEqual(call.spoke, ["About 70 C."])


class DeferralOwner(OwnerCall):
    """An owner call that also takes Hermes's early FINDING and final answer."""
    offer_finding = test_tiers.live.Call.offer_finding
    finish_finding = test_tiers.live.Call.finish_finding

    async def lanes_pick(self, key, request, facts=None):
        ask, _ = recording_ask(lambda system: key if "exactly one key" in system else "SKIP")
        read = mock.AsyncMock(return_value=(facts or {}, "game bridge" if facts else None))
        with (mock.patch.object(tiers, "ask", ask), mock.patch.object(tiers, "load", lambda: {"fast": FIVE[:3]}),
              mock.patch.object(game_facts, "read", read)):
            await self.tier_lanes("d1", request)


BLOCKED_ASK = "Is the sample export task blocked?"
FINDING = "The sample export finished two of three steps."


class Deferral(unittest.IsolatedAsyncioTestCase):
    async def test_a_deferral_is_not_a_finding_so_the_early_finding_is_spoken(self):
        call = DeferralOwner()
        await call.lanes_pick("work_status", BLOCKED_ASK)
        self.assertEqual((call.spoke, call.findings), ([lane_replies.HANDOFFS["work_status"]], {}))
        await call.offer_finding("d1", f"FINDING: {FINDING} Checking", action=False)
        self.assertEqual(call.spoke[1:], [FINDING])
        self.assertEqual(call.finish_finding("d1", f"FINDING: {FINDING} One step remains."), "One step remains.")

    async def test_the_final_answer_after_a_deferral_is_not_called_a_correction(self):
        call = DeferralOwner()
        await call.lanes_pick("work_status", BLOCKED_ASK)
        self.assertEqual(call.finish_finding("d1", FINDING), FINDING)
        self.assertNotIn("delegation.correction", call.events)

    async def test_no_deferral_key_is_stored_as_a_finding(self):
        replies = lane_replies.choices({}, {}, None)
        for key in (k for k, reply in replies.items() if reply.kind == "deferral"):
            with self.subTest(key):
                call = DeferralOwner()
                await call.lanes_pick(key, BLOCKED_ASK)
                self.assertEqual((call.spoke, call.findings), ([replies[key].text], {}))

    async def test_a_sourced_reading_is_still_a_finding_that_a_different_final_corrects(self):
        call = DeferralOwner()
        reading = "The game reports mode: practice."
        await call.lanes_pick("mode", "Which game mode is this?", {"mode": reading})
        self.assertEqual(call.findings, {"d1": reading})
        self.assertEqual(call.finish_finding("d1", "The mode is free play."), "correction: The mode is free play.")


class WorkStatusScope(unittest.IsolatedAsyncioTestCase):
    def offered(self, request):
        return "work_status" in lane_replies.choices({}, {}, None, request=request)

    def test_only_a_blocker_or_timing_question_offers_it(self):
        for request in (BLOCKED_ASK, "What's the ETA on the export?", "How long until the sample build lands?",
                        "Why is the importer stuck?", "What are we waiting on?", "Is it done yet?",
                        "When will the docs task finish?", "Any blockers on the sample project?"):
            with self.subTest(request):
                self.assertTrue(self.offered(request))
        for request in ("Pull up all running work and recurring failures.", "Show me the status of every task.",
                        "List the agents that are working right now.", "Summarize research progress."):
            with self.subTest(request):
                self.assertFalse(self.offered(request))

    async def test_a_lane_cannot_pick_it_for_a_running_work_listing(self):
        call = DeferralOwner()
        await call.lanes_pick("work_status", "Pull up all running work and recurring failures.")
        self.assertEqual((call.spoke, call.findings), ([], {}))


if __name__ == "__main__":
    unittest.main()
