import asyncio
import os
import tempfile
import threading
import unittest
from collections.abc import Callable
from pathlib import Path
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
        self.refused: Callable[[], int] | None = None

    async def handler(self, request):
        token = request.query.get('token')
        self.dials.append(token)
        if token not in self.allowed:
            if self.refused is not None:
                self.refused()
            raise web.HTTPForbidden()
        return await super().handler(request)


class CredentialTests(unittest.IsolatedAsyncioTestCase):
    async def test_open_call_survives_phone_refresh_and_retries_a_refused_upgrade_once(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'token'
            path.write_text('server-before')
            credential = auth.Credential('phone-before', path)
            async with GatedDashboard() as dash, ClientSession() as http:
                async def ask(text):
                    return await topic_sessions.ask_topic(http, dash.url, credential, 'fixture', GROK, lambda _: text)

                self.assertIn('before', (await ask('before'))[0])
                dash.allowed = {'phone-after', 'server-after'}
                dash.refused = lambda: path.write_text('server-after')
                self.assertIn('after', (await ask('after'))[0])
                self.assertEqual(dash.dials, ['server-before', 'server-before', 'server-after'])
                self.assertEqual([p['text'] for m, p in dash.seen if m == 'prompt.submit'], ['before', 'after'])
                self.assertEqual({p['profile'] for m, p in dash.seen if m == 'prompt.submit'}, {'fixture'})

    async def test_another_identity_cannot_use_the_deployment_credential(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'token'
            path.write_text('server-before')
            with patch.dict(os.environ, {'Z0LIVE_DELEGATION_TOKEN_FILE': str(path),
                                         'Z0LIVE_DELEGATION_PROFILE': 'fixture',
                                         'Z0LIVE_DELEGATION_PROVIDER': 'idp',
                                         'Z0LIVE_DELEGATION_USER_ID': 'owner'}):
                credential = auth.Credential.for_call('other-phone', 'fixture', {'provider': 'idp', 'user_id': 'other'})
            async with GatedDashboard() as dash, ClientSession() as http:
                with self.assertRaises(topic_sessions.NotStarted) as caught:
                    await topic_sessions.ask_topic(http, dash.url, credential, 'fixture', GROK, lambda _: 'never submitted')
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
