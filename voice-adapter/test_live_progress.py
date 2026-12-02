"""The plugin reaches only the matching live call and sends stock text to the voice leg."""
import asyncio
import importlib.util
import json
import os
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from aiohttp.test_utils import TestClient, TestServer

import live_progress
from mobile_live import Protocol, make_app

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("progress_plugin", ROOT / "__init__.py")
assert SPEC is not None and SPEC.loader is not None
plugin = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(plugin)
TOKEN = "synthetic-test-token"
LINE = "I'm still checking the details."


class ProgressTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.enterContext(patch.dict(os.environ, {plugin.PROGRESS_TOKEN_ENV: TOKEN, "Z0LIVE_QUIET": "0"}))
        # The plugin reads its copy through Hermes's profile-scoped get_secret, which only exists inside Hermes.
        self.enterContext(patch.object(plugin, "_secret", {plugin.PROGRESS_TOKEN_ENV: TOKEN}.get))
        app = make_app()
        app.cleanup_ctx.clear()
        self.call = SimpleNamespace(chat="test-chat", closed=False, provider_ready=True,
                                    provider_dc=SimpleNamespace(readyState="open"), leg=None,
                                    protocol=Protocol(), send=Mock(), trace=Mock(turn_id=1),
                                    take_status=Mock(return_value=True))
        self.calls = {"call": self.call}
        app["manager"] = SimpleNamespace(calls=self.calls)
        self.client = await self.enterAsyncContext(TestClient(TestServer(app, host="127.0.0.1")))
        self.enterContext(patch.object(plugin, "_progress_port", lambda: self.client.port))
        self.say = plugin.make_say([LINE])

    async def test_plugin_to_gpt_speakable_event(self):
        result = await asyncio.to_thread(self.say, {"text": LINE}, session_id="test-chat")
        self.assertEqual(json.loads(result), {"ok": True})
        self.call.send.assert_called_once_with(
            {"type": "session.context.append", "channel": "speakable",
             "content": [{"type": "input_text", "text": '"Agent Final Message":\n\n' + LINE}]},
            to_provider=True)

    async def test_quiet_ingress_accepts_a_burst_without_speaking(self):
        with patch.dict(os.environ):
            os.environ.pop("Z0LIVE_QUIET", None)
            for _ in range(3):
                self.assertEqual(json.loads(await asyncio.to_thread(self.say, {"text": LINE},
                                                                   session_id="test-chat")), {"ok": True})
        self.call.send.assert_not_called()
        self.assertEqual(self.call.trace.call_count, 3)
        self.call.trace.assert_called_with("status.dropped", source="ingress", reason="quiet", text=LINE)

    async def test_grok_progress_requests_response_without_completing_a_delegation(self):
        self.call.leg = SimpleNamespace(ready=True, ws=SimpleNamespace(closed=False), note=AsyncMock(), raw=AsyncMock())
        result = await asyncio.to_thread(self.say, {"text": LINE}, session_id="test-chat")
        self.assertEqual(json.loads(result), {"ok": True})
        self.call.leg.note.assert_awaited_once_with("Brief progress update from Hermes. Say this aloud: " + LINE, 1)
        self.call.leg.raw.assert_awaited_once_with({"type": "response.create"})
        self.call.send.assert_not_called()

    async def test_a_line_inside_the_calls_status_gap_is_dropped_quietly(self):
        # Task I: Hermes's lines had no share in the call's status budget, so they could land right on a receipt.
        self.call.take_status.return_value = False
        result = await asyncio.to_thread(self.say, {"text": LINE}, session_id="test-chat")
        self.assertEqual(json.loads(result), {"ok": True}, "a dropped line is no error to the agent (no retry)")
        self.call.take_status.assert_called_once_with("ingress")
        self.call.send.assert_not_called()

    async def test_ingress_and_request_lines_share_one_budget(self):
        from mobile_live import STATUS_GAP, Call
        traced = []
        call = SimpleNamespace(closed=False, duplex=None, status_at=float("-inf"), line_at=float("-inf"),
                               floor_busy=lambda: False, trace=lambda ev, **kw: traced.append(ev))
        call.status_gap_open = lambda now: Call.status_gap_open(call, now)
        call.stamp_status = lambda now: Call.stamp_status(call, now)
        # Synthetic clock: real monotonic fractions can round below the exact gap
        # when adding the boundary crosses into the next floating-point binade.
        now = 0.0
        self.assertTrue(Call.take_status(call, "ingress", now))
        self.assertFalse(Call.take_status(call, "ingress", now + STATUS_GAP - 1), "a second line inside the gap")
        call.status_at = now + 100  # a receipt or the voice's ack just played
        self.assertFalse(Call.take_status(call, "ingress", now + 101))
        self.assertTrue(Call.take_status(call, "ingress", now + 100 + STATUS_GAP))
        self.assertEqual(traced, ["status.dropped", "status.dropped"])

    async def test_rejects_unauthorized_unready_foreign_ambiguous_and_private_input(self):
        async def post(text=LINE, sid="test-chat", headers=None):
            async with self.client.post(live_progress.PATH, json={"session_id": sid, "text": text},
                                        headers=headers) as response:
                return response.status

        self.assertEqual(await post(), 401)
        auth = {"Authorization": f"Bearer {TOKEN}"}
        self.assertEqual(await post(headers=auth, text="private fixture"), 400)
        self.assertEqual(await post(headers=auth, sid="foreign-chat"), 409)
        self.call.provider_ready = False
        self.assertEqual(await post(headers=auth), 409)
        self.call.provider_ready = True
        self.calls["other"] = self.call
        self.assertEqual(await post(headers=auth), 409)
        self.call.send.assert_not_called()
