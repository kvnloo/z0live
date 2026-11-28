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
    async def test_local_provider_receives_each_request_on_stdin(self):
        with tempfile.TemporaryDirectory() as root:
            script = Path(root) / 'probe.py'
            script.write_text('import sys, os\nassert "sandbox" not in sys.argv\n'
                              'print("<preflight at 10:00> " + os.environ["PREFLIGHT_PROFILE"] + " " + sys.stdin.read())\n'
                              'print("</preflight>")\n')
            with patch.dict(os.environ, {'Z0LIVE_PREFLIGHT_SCRIPT': str(script), 'PREFLIGHT': ''}):
                for ask in ('sandbox credit', 'sandbox skills'):
                    t0 = time.monotonic()
                    self.assertIn('test-profile ' + ask, await turn_preflight.read(ask, 'test-profile'))
                    self.assertLess(time.monotonic() - t0, 1.5)
            with patch.dict(os.environ, {'Z0LIVE_PREFLIGHT_SCRIPT': str(script), 'PREFLIGHT': 'off'}):
                self.assertEqual(await turn_preflight.read('sandbox quota', 'test-profile'), '')

    async def test_slow_provider_fails_open_in_budget(self):
        with tempfile.TemporaryDirectory() as root:
            script = Path(root) / 'probe.py'
            script.write_text('import time; time.sleep(5)\n')
            with patch.dict(os.environ, {'Z0LIVE_PREFLIGHT_SCRIPT': str(script), 'PREFLIGHT': ''}):
                t0 = time.monotonic()
                self.assertEqual(await turn_preflight.read('quota', 'test-profile'), '')
                self.assertLess(time.monotonic() - t0, 1.5)
