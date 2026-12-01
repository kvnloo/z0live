import asyncio
import importlib.util
import json
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, Mock, patch
import os

import telegram_approvals as approvals

RID = "a123bc4567890def"
OTHER = "c234def567890abc"


def call():
    return NS(profile="tek", approval_owner=True, client="phone", closed=False, multi=None, people=1,
              guest=None, duplex=None, passthru=None, muted=False, input_loud_at=time.monotonic(),
              output_loud_at=float("-inf"), heard_user=False, mobile=NS(connectionState="connected"),
              protocol=NS(user_open=False), card_floor_free=lambda _: True, trace=Mock())


def row(rid, **changes):
    return dict({"id16": rid, "fields": {"KEVIN": "copy a fixture", "RISK": "no production changes"},
                 "expires": time.time() + 600, "message_id": 1}, **changes)


class Tests(unittest.IsolatedAsyncioTestCase):
    def test_literal_commands_only(self):
        self.assertEqual(approvals.decision("Approve A one 2 3 B C 4 five."), ("approve", "a123bc45"))
        self.assertEqual(approvals.decision("deny a123bc45"), ("deny", "a123bc45"))
        for text in ("approve", "approve a123bc45 always", "do not approve a123bc45",
                     "tell Hermes to approve a123bc45", "approve a123bc4"):
            self.assertIsNone(approvals.decision(text))

    def test_verified_identity_and_private_phone_only(self):
        with patch.multiple(approvals, OWNER_USER_ID="owner", OWNER_PROVIDER="oauth"):
            self.assertTrue(approvals.is_owner({"user_id": "owner", "provider": "oauth"}))
            self.assertFalse(approvals.is_owner({"user_id": "owner", "provider": "loopback"}))
            self.assertFalse(approvals.is_owner({"user_id": "guest", "provider": "oauth"}))
        self.assertTrue(approvals.private_phone(call()))
        for key, value in {"approval_owner": False, "client": "desktop", "profile": "guest", "closed": True,
                           "multi": True, "people": 2, "guest": True, "duplex": True,
                           "passthru": NS(active=True)}.items():
            c = call()
            setattr(c, key, value)
            self.assertFalse(approvals.private_phone(c), key)

    async def test_initial_and_midcall_readout_without_duplicate(self):
        c = call()
        initial = row(RID)
        new = row(OTHER)
        pending = row("f" * 16, message_id=None)
        async def speak(_call, line):
            if "c 2 3 4 d e f 5" in line:
                c.closed = True
            return True
        with patch.object(approvals, "POLL_S", 0), patch.object(approvals, "cli", AsyncMock(side_effect=[
            json.dumps([initial, pending]), json.dumps([initial, pending]), json.dumps([initial, pending, new])
        ])), patch.object(approvals.needs_voice, "speak", AsyncMock(side_effect=speak)) as speech:
            await asyncio.wait_for(approvals.watch(c), 1)
        self.assertEqual(speech.await_count, 2)
        text = speech.await_args_list[0].args[1]
        for part in ("copy a fixture", "no production changes", "minutes left", "a 1 2 3 b c 4 5"):
            self.assertIn(part, text)

    async def test_answer_is_bound_to_announced_full_id(self):
        c = call()
        c.telegram_approvals_announced = {RID}
        tasks = []
        c.spawn = tasks.append
        with patch.object(approvals, "cli", AsyncMock()) as cli, patch.object(approvals.needs_voice, "speak", AsyncMock()):
            self.assertTrue(approvals.handle(c, "approve a123bc45"))
            await tasks.pop()
            cli.assert_awaited_once_with("approve", RID)
            self.assertTrue(approvals.handle(c, "deny c234def5"))
            c.muted = True
            self.assertTrue(approvals.handle(c, "deny a123bc45"))
            self.assertEqual(tasks, [])

    @unittest.skipUnless(approvals.CLI.is_file(), "requires the approval-telegram CLI checkout")
    async def test_real_cli_resolves_only_isolated_fixture(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"APPROVAL_TG_DIR": directory}):
            pending = Path(directory) / "pending"
            pending.mkdir()
            request = dict(row(RID, pid=os.getpid(), choices=["once", "deny"]), rid=RID)
            (pending / f"{RID}.json").write_text(json.dumps(request))
            self.assertEqual(json.loads(await approvals.cli("--json"))[0]["id16"], RID)
            await approvals.cli("approve", RID)
            answer = Path(directory) / "answers" / f"{RID}.json"
            self.assertEqual(json.loads(answer.read_text())["choice"], "once")
            self.assertEqual(json.loads(await approvals.cli("--json")), [])

    @unittest.skipUnless(approvals.CLI.is_file(), "requires the approval-telegram checkout")
    async def test_transport_sends_then_edits_on_the_voice_cli_answer(self):
        spec = importlib.util.spec_from_file_location("test_transport", approvals.CLI.parents[1] / "__init__.py")
        assert spec and spec.loader
        tg = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(tg)
        request = NS(request_id=RID, timeout_seconds=30, allowed_choices=("once", "deny"),
                     command="# KEVIN: copy a fixture\n# RISK: no production changes\nprintf fixture",
                     description="fixture", respond=lambda choice: choice)
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"APPROVAL_TG_DIR": directory}):
            state = Path(directory)
            (state / "chat-id").write_text("42")
            api = Mock(return_value={"message_id": 12})
            with patch.multiple(tg, STATE=state, LEDGER=state / "ledger.jsonl", _try_hold=Mock(return_value=False),
                                _card=Mock(return_value=("", "")), _api=api,
                                _poll_once=lambda *_: time.sleep(.01)):
                wait = asyncio.create_task(asyncio.to_thread(tg.present, request))
                pending = {}
                for _ in range(100):
                    pending = tg._read_json(state / "pending" / f"{RID}.json") or {}
                    if pending.get("message_id") == 12:
                        break
                    await asyncio.sleep(.01)
                self.assertEqual(pending.get("message_id"), 12)
                c = call()
                c.telegram_approvals_announced = {RID}
                with patch.object(approvals.needs_voice, "speak", AsyncMock()):
                    await approvals.resolve(c, "approve", RID)
                self.assertEqual(await asyncio.wait_for(wait, 2), "once")
            self.assertEqual([entry.args[0] for entry in api.call_args_list], ["sendMessage", "editMessageText"])
            self.assertIn("Approved once", api.call_args_list[1].args[1]["text"])
