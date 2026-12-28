"""Hardening regression tests for subscription_leg, rolling_restart, and apply-when-idle.sh."""
import asyncio
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import rolling_restart
import subscription_leg


class SubscriptionLegHardeningTests(unittest.IsolatedAsyncioTestCase):
    async def test_close_still_closes_peer_when_channel_send_raises(self):
        leg = subscription_leg.SubscriptionLeg(
            trace=lambda *a, **kw: None,
            received_event=lambda raw: None,
            failed=lambda reason: None,
            output=lambda track: None,
            active=True,
        )
        fake_channel = MagicMock()
        fake_channel.readyState = "open"
        fake_channel.send.side_effect = RuntimeError("sctp transport already closed")
        peer_close = AsyncMock()
        real_peer = leg.peer
        leg.channel = fake_channel
        leg.peer = MagicMock(close=peer_close)
        self.addAsyncCleanup(real_peer.close)

        await leg.close()
        peer_close.assert_awaited_once()


class RollingRestartHardeningTests(unittest.TestCase):
    def test_launch_agents_sets_explicit_subprocess_timeouts(self):
        agents = rolling_restart.LaunchAgents()
        with patch("rolling_restart.subprocess.check_output", return_value="    pid = 1234\n") as co:
            self.assertEqual(agents.pid(9168), 1234)
            self.assertIn("timeout", co.call_args.kwargs)
            self.assertGreater(co.call_args.kwargs["timeout"], 0)
        with patch("rolling_restart.subprocess.run", return_value=subprocess.CompletedProcess([], 0)) as sr:
            agents.start(9168)
            self.assertIn("timeout", sr.call_args.kwargs)
            self.assertGreater(sr.call_args.kwargs["timeout"], 0)
        with patch("rolling_restart.subprocess.run", return_value=subprocess.CompletedProcess([], 0)) as sr:
            agents.stop(9168)
            self.assertIn("timeout", sr.call_args.kwargs)
            self.assertGreater(sr.call_args.kwargs["timeout"], 0)


class ApplyWhenIdleHardeningTests(unittest.TestCase):
    SCRIPT = Path(__file__).resolve().parent.parent / "deploy/macos/apply-when-idle.sh"

    def test_bash_syntax_valid(self):
        res = subprocess.run(["bash", "-n", str(self.SCRIPT)], capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, res.stderr)

    def test_wait_idle_has_bounded_timeout_when_call_stays_open(self):
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            traces = td_path / "traces"
            traces.mkdir()
            route = td_path / "route.json"
            route.write_text(json.dumps({"active": 9168, "phase": "draining"}))
            (td_path / ".local/share/z0live").mkdir(parents=True, exist_ok=True)
            env = {
                **os.environ,
                "HOME": td,
                "HERMES_MOBILE_VOICE_TRACE_DIR": str(traces),
                "Z0LIVE_ROUTE_FILE": str(route),
                "MAX_IDLE_WAIT_SECONDS": "1",
                "IDLE_POLL_SECONDS": "1",
                "IDLE_CONFIRM_SECONDS": "0",
            }
            try:
                res = subprocess.run(
                    ["bash", str(self.SCRIPT)],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
            except subprocess.TimeoutExpired:
                self.fail("apply-when-idle.sh hung past MAX_IDLE_WAIT_SECONDS (missing stop condition)")
            self.assertNotEqual(res.returncode, 0, f"expected timeout failure, got 0: {res.stdout} {res.stderr}")
            combined = res.stdout + res.stderr
            self.assertIn("timed out", combined.lower())

    def test_script_verifies_lane_port_and_writes_tiers_atomically(self):
        text = self.SCRIPT.read_text()
        self.assertIn("MAX_IDLE_WAIT_SECONDS", text)
        self.assertIn("mktemp", text, "tiers.json update must be atomic via temp file + mv")
        self.assertRegex(text, r"8646.*FAILED|FAILED.*8646")


if __name__ == "__main__":
    unittest.main()
