import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import turn_preflight


class VoicePreflightTests(unittest.IsolatedAsyncioTestCase):
    def test_resource_question_does_not_claim_plain_job_counts(self):
        self.assertTrue(turn_preflight.resource_question('How much credit is there to spin up jobs?'))
        self.assertTrue(turn_preflight.resource_question('Is bot.dev in use?'))
        self.assertFalse(turn_preflight.resource_question('How many jobs are running?'))

    def test_resource_question_hears_spoken_sandbox_names(self):
        # ASR renders the sandbox service several ways; each must route to the preflight, not the job counter.
        for heard in ('Is bot dev in use?', 'is Bot Dev busy right now', 'how much bot.dev credit',
                      'check boat dev', 'Boat.dev status'):
            self.assertTrue(turn_preflight.resource_question(heard), heard)
        # Controls: "bot" or "dev" alone, or inside other words, is not the sandbox service.
        for heard in ('ask the bot to deploy dev', 'how many bots are running?', 'robot developer docs',
                      'bot developers', 'the dev bot is fine', 'abbot dev', 'How many jobs are running?'):
            self.assertFalse(turn_preflight.resource_question(heard), heard)

    def test_only_opted_in_private_profiles_get_the_preflight(self):
        env = {'Z0LIVE_PREFLIGHT_SCRIPT': '/nonexistent/preflight.py', 'PREFLIGHT': ''}
        with patch.dict(os.environ, {**env, 'Z0LIVE_PREFLIGHT_PROFILES': 'alpha, beta'}):
            self.assertTrue(turn_preflight.allowed('alpha'))
            self.assertTrue(turn_preflight.allowed('beta'))
            self.assertFalse(turn_preflight.allowed('gamma'))
            self.assertFalse(turn_preflight.allowed(''))
        # A shared/guest call never gets private quota, skills or infra, even when listed.
        with patch.dict(os.environ, {**env, 'Z0LIVE_PREFLIGHT_PROFILES': 'guest,alpha'}):
            self.assertFalse(turn_preflight.allowed('guest'))
        # A configured script alone is not an opt-in.
        with patch.dict(os.environ, env):
            os.environ.pop('Z0LIVE_PREFLIGHT_PROFILES', None)
            self.assertFalse(turn_preflight.allowed('alpha'))
        with patch.dict(os.environ, {**env, 'Z0LIVE_PREFLIGHT_PROFILES': 'alpha', 'PREFLIGHT': 'off'}):
            self.assertFalse(turn_preflight.allowed('alpha'))

    async def test_read_returns_nothing_for_a_profile_that_did_not_opt_in(self):
        with tempfile.TemporaryDirectory() as root:
            script = Path(root) / 'probe.py'
            script.write_text('print("<preflight at 10:00> private </preflight>")\n')
            with patch.dict(os.environ, {'Z0LIVE_PREFLIGHT_SCRIPT': str(script), 'PREFLIGHT': '',
                                         'Z0LIVE_PREFLIGHT_PROFILES': 'alpha'}):
                self.assertIn('private', await turn_preflight.read('credit?', 'alpha'))
                self.assertEqual(await turn_preflight.read('credit?', 'guest'), '')
                self.assertEqual(await turn_preflight.read('credit?', 'gamma'), '')

    def test_call_opening_names_the_preflight_only_for_opted_in_profiles(self):
        import mobile_live

        def opening(profile):
            call = mobile_live.Call.__new__(mobile_live.Call)
            call.profile, call.guest, call.multi = profile, None, None
            return ' '.join(part['text'] for event in call.gpt_opening_events() for part in event['content'])

        env = {'Z0LIVE_PREFLIGHT_SCRIPT': '/nonexistent/preflight.py', 'PREFLIGHT': '',
               'Z0LIVE_PREFLIGHT_PROFILES': 'alpha'}
        with patch.dict(os.environ, env):
            self.assertIn(turn_preflight.OPENING, opening('alpha'))
            self.assertNotIn(turn_preflight.OPENING, opening('guest'))
            self.assertNotIn(turn_preflight.OPENING, opening('gamma'))

    async def test_local_provider_receives_each_request_on_stdin(self):
        with tempfile.TemporaryDirectory() as root:
            script = Path(root) / 'probe.py'
            script.write_text('import sys, os\nassert "sandbox" not in sys.argv\n'
                              'print("<preflight at 10:00> " + os.environ["PREFLIGHT_PROFILE"] + " " + sys.stdin.read())\n'
                              'print("</preflight>")\n')
            with patch.dict(os.environ, {'Z0LIVE_PREFLIGHT_SCRIPT': str(script), 'PREFLIGHT': '', 'Z0LIVE_PREFLIGHT_PROFILES': 'test-profile'}):
                for ask in ('sandbox credit', 'sandbox skills'):
                    t0 = time.monotonic()
                    self.assertIn('test-profile ' + ask, await turn_preflight.read(ask, 'test-profile'))
                    self.assertLess(time.monotonic() - t0, 1.5)
            with patch.dict(os.environ, {'Z0LIVE_PREFLIGHT_SCRIPT': str(script), 'PREFLIGHT': 'off', 'Z0LIVE_PREFLIGHT_PROFILES': 'test-profile'}):
                self.assertEqual(await turn_preflight.read('sandbox quota', 'test-profile'), '')

    async def test_slow_provider_fails_open_in_budget(self):
        with tempfile.TemporaryDirectory() as root:
            script = Path(root) / 'probe.py'
            script.write_text('import time; time.sleep(5)\n')
            with patch.dict(os.environ, {'Z0LIVE_PREFLIGHT_SCRIPT': str(script), 'PREFLIGHT': '', 'Z0LIVE_PREFLIGHT_PROFILES': 'test-profile'}):
                t0 = time.monotonic()
                self.assertEqual(await turn_preflight.read('quota', 'test-profile'), '')
                self.assertLess(time.monotonic() - t0, 1.5)
