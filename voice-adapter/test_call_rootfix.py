import asyncio
import json
import threading
import unittest

from unittest.mock import patch

from aiohttp import ClientSession, web

import delegation_auth as auth
import mobile_live as live
import topic_sessions
from test_topic_sessions import Dashboard, GROK


class GatedDashboard(Dashboard):
    def __init__(self):
        super().__init__()
        self.allowed = {'phone-before', 'server-before'}
        self.dials = []


    async def handler(self, request):
        ticket = next((part.strip().removeprefix('hermes-gateway-ticket.')
                       for part in request.headers.get('Sec-WebSocket-Protocol', '').split(',')
                       if part.strip().startswith('hermes-gateway-ticket.')), '')
        token = ticket or request.query.get('token')
        self.dials.append(token)
        if token not in self.allowed:
            raise web.HTTPForbidden()
        if ticket:
            self.allowed.remove(token)
        return await super().handler(request)


class CredentialTests(unittest.IsolatedAsyncioTestCase):
    async def test_open_call_survives_phone_refresh_and_retries_a_refused_upgrade_once(self):
        async with GatedDashboard() as dash, ClientSession() as http:
            call = live.Call(live.Manager(http), profile='fixture')
            self.addAsyncCleanup(call.close, 'test')
            minted = iter(('ticket-before', 'expired-ticket', 'ticket-after'))

            def send(event):
                ticket = next(minted)
                if ticket != 'expired-ticket':
                    dash.allowed.add(ticket)
                reply = {'type': auth.REPLY, 'id': event['id'], 'ticket': 'wrong-peer'}
                call.message(json.dumps(reply), True)
                call.message(json.dumps({**reply, 'ticket': ticket}), False)

            call.delegation_credential = credential = auth.CallTickets(send)

            async def ask(text):
                return await topic_sessions.ask_topic(http, dash.url, credential, 'fixture', GROK, lambda _: text)

            self.assertIn('before', (await ask('before'))[0])
            dash.allowed = {'phone-after'}
            self.assertIn('after', (await ask('after'))[0])
            self.assertEqual(dash.dials, ['ticket-before', 'expired-ticket', 'ticket-after'])
            self.assertEqual([p['text'] for m, p in dash.seen if m == 'prompt.submit'], ['before', 'after'])
            self.assertEqual({p['profile'] for m, p in dash.seen if m == 'prompt.submit'}, {'fixture'})

    async def test_legacy_bearer_refusal_does_not_leak_credential(self):
        async with GatedDashboard() as dash, ClientSession() as http:
            with self.assertRaises(topic_sessions.NotStarted) as caught:
                await topic_sessions.ask_topic(http, dash.url, 'other-phone', 'fixture', GROK, lambda _: 'never submitted')
            self.assertNotIn('other-phone', str(caught.exception))
            self.assertEqual(dash.dials, ['other-phone'])
            self.assertEqual(dash.seen, [])


class CallWorkerTests(unittest.IsolatedAsyncioTestCase):
    async def test_two_requests_reach_separate_host_slots_during_dashboard_403(self):
        async with GatedDashboard() as dash, ClientSession() as http:
            call = live.Call(live.Manager(http), profile='fixture')
            self.addAsyncCleanup(call.close, 'test')
            call.token, call.chat = 'expired', 'sample-chat'
            loop = asyncio.get_running_loop()
            entered, release = asyncio.Event(), threading.Event()
            requests = []

            def host(text, profile, own_lane):
                requests.append(text)
                if len(requests) >= 2:
                    loop.call_soon_threadsafe(entered.set)
                release.wait(3)
                return 'host answer'

            with patch.object(live.chat_continuity, 'WS', dash.url), \
                    patch.object(live.chat_continuity, 'chat_memory', return_value=''), \
                    patch.object(live.turn_preflight, 'read', return_value=''), \
                    patch.object(live, 'run_hermes', host):
                jobs = [asyncio.create_task(call.ask_hermes(did, 'Inspect ' + did)) for did in ('first', 'second')]
                try:
                    await asyncio.wait_for(entered.wait(), 2)
                    self.assertEqual(len(call.host_slots.running), 2)
                finally:
                    release.set()
                    answers = await asyncio.gather(*jobs)
            self.assertEqual(answers, ['host answer', 'host answer'])
            self.assertFalse(dash.seen)
            self.assertGreaterEqual(len(dash.dials), 2)

    async def test_layout_dispatches_two_overlapping_workers_and_reports_running_count(self):
        call = live.Call(live.Manager(None), profile='fixture')
        self.addAsyncCleanup(call.close, 'test')
        entered, release = asyncio.Event(), asyncio.Event()
        models = []

        async def worker(http, binding, system, request, timeout):
            models.append(binding['model'])
            if len(models) == 2:
                entered.set()
            await release.wait()
            return {'text': 'One candidate to verify.'}

        layout = {'voice': {}, 'research': {'haiku': 1, 'sonnet': 1, 'sr': 1}}
        with patch.object(live.lane_layout, 'current', return_value=(layout, True)), \
                patch.object(live.lane_layout, 'load', return_value=layout), patch.object(live.tiers, 'ask', worker):
            job = asyncio.create_task(call.call_workers('one', 'Inspect the example display.'))
            try:
                await asyncio.wait_for(entered.wait(), 1)
                self.assertEqual(call.lane_facts()['call_workers'], 2)
            finally:
                release.set()
                await job
            self.assertEqual(call.lane_facts()['call_workers'], 0)
            self.assertEqual(len(set(models)), 2)

    async def test_screen_ack_reaches_speech_once_without_claiming_work(self):
        call = live.Call(live.Manager(None), profile='fixture')
        self.addAsyncCleanup(call.close, 'test')
        spoken = []
        call.speak_for = lambda did, text, lane=False: spoken.append((did, text))
        call.latest_did = 'one'
        call.action_ack('one', 'Can you see my screen?')
        call.action_ack('one', 'Can you see my screen?')
        call.action_ack('older', 'Fix my sample')
        self.assertEqual(len(spoken), 1)
        self.assertEqual(spoken[0][0], 'one')
        self.assertIn('check what you', spoken[0][1])
        self.assertFalse(call.claims_work(spoken[0][1]))

    async def test_action_ask_speaks_the_lane_ack_in_time_else_the_fixed_one(self):
        for lane_text, delay, want in (("ACK: You want the TV switched; Hermes will report back.", 0, "You want the TV switched"),
                                       ("ACK: late line.", 3, "Got it. I'll let you know")):
            call = live.Call(live.Manager(None), profile='fixture')
            self.addAsyncCleanup(call.close, 'test')
            spoken = []
            call.speak_for = lambda did, text, lane=False: spoken.append(text)
            call.latest_did = 'one'

            async def race(http, tier, bindings, context, request, **kw):
                await asyncio.sleep(delay)
                return lane_text, 'haiku', 0.1, {}
            with patch.object(live, 'ACK_LANE_SECONDS', 0.05), patch.object(live.tiers, 'race', race):
                await call.tier_lanes('one', 'Switch the TV to HDMI 2', action=True)
            self.assertEqual(len(spoken), 1, spoken)
            self.assertIn(want, spoken[0])
            self.assertFalse(call.claims_work(spoken[0]))

    async def test_action_ask_gets_one_ack_and_never_spawns_swarm_side(self):
        # #275 on main: tier_race read an undefined `action` (NameError) and swarm_side still spawned on actions.
        for action, want_side in ((True, 0), (False, 1)):
            call = live.Call(live.Manager(None), profile='fixture')
            self.addAsyncCleanup(call.close, 'test')
            spoken, side = [], []
            call.speak_for = lambda did, text, lane=False: spoken.append(text)
            call.latest_did = 'one'

            async def swarm_side(did, request, context, began):
                side.append(request)
                return False

            async def race(http, tier, bindings, context, request, **kw):
                return "ACK: You want the TV switched; Hermes will report back.", 'haiku', 0.1, {}
            with (patch.object(live.Call, 'swarm_side', lambda self, *a: swarm_side(*a)),
                  patch.object(live, 'ACK_LANE_SECONDS', 2.0), patch.object(live.tiers, 'race', race)):
                await call.tier_lanes('one', 'Switch the TV to HDMI 2', action=action)
            self.assertEqual(len(side), want_side, (action, side))
            if action:
                self.assertEqual(len(spoken), 1, spoken)
                self.assertIn("You want the TV switched", spoken[0])  # the lane's own ACK, not the fixed fallback
