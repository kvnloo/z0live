"""Tests for immutable `t3_target` attachment, conversation readback, and T3 CLI relay."""

import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from test_bidi import StoreCase  # noqa: E402
from z0live_desktop.attached_lanes import conversation  # noqa: E402
from z0live_desktop.attached_voice import (  # noqa: E402
    attached_instructions,
    bind,
    target_for,
    validate_t3_target,
)
from z0live_desktop import core, relay  # noqa: E402
from z0live_desktop.delegation import Delegator  # noqa: E402


class FakeProc:
    def __init__(self, stdout="", stderr="", returncode=0):
        self.stdout = stdout
        self.stderr = stderr
        self.returncode = returncode


THREAD_ID = "919cb724-3d89-4089-a5c6-19a8fd283678"


def show_payload(thread_id=THREAD_ID, title="Debug T3 call attach", messages=None):
    return json.dumps({
        "thread": {"threadId": thread_id, "title": title},
        "messages": messages if messages is not None else [],
    })


class T3AttachedVoiceTests(StoreCase):
    def setUp(self):
        super().setUp()
        self.addCleanup(self.store.live.close_all)
        env = patch.dict(os.environ, {"Z0LIVE_T3_BIN": "/fixture/t3"})
        env.start()
        self.addCleanup(env.stop)

    def test_validate_t3_target_accepts_valid_and_rejects_invalid(self):
        calls = []

        def ok_runner(cmd, **kwargs):
            calls.append((cmd, kwargs))
            return FakeProc(stdout=show_payload(title="Fix   T3   Thread"))

        pinned = validate_t3_target(
            {"thread_id": THREAD_ID, "environment_id": "env-local"},
            runner=ok_runner,
        )
        self.assertEqual(pinned, {
            "kind": "t3",
            "thread_id": THREAD_ID,
            "title": "Fix T3 Thread",
            "environment_id": "env-local",
        })
        self.assertEqual(calls[0][0], ["/fixture/t3", "thread", "show", "--json", "--messages", "0", THREAD_ID])

        for bad in (
            None,
            [],
            {},
            {"thread_id": ""},
            {"thread_id": "bad space"},
            {"thread_id": "../evil"},
            {"thread_id": THREAD_ID, "environment_id": "bad env!"},
        ):
            with self.assertRaises(ValueError):
                validate_t3_target(bad, runner=ok_runner)

        with self.assertRaises(ValueError):
            validate_t3_target({"thread_id": THREAD_ID}, runner=lambda *a, **k: FakeProc(returncode=1))
        with self.assertRaises(ValueError):
            validate_t3_target({"thread_id": THREAD_ID}, runner=lambda *a, **k: FakeProc(stdout="not-json"))
        with self.assertRaises(ValueError):
            validate_t3_target({"thread_id": THREAD_ID}, runner=lambda *a, **k: FakeProc(stdout=show_payload(thread_id="other")))

    def test_new_session_binds_t3_target_and_keeps_unattached_working(self):
        mint_contexts = []

        def fake_mint(context, tools, display_tools=()):
            mint_contexts.append(context)
            return {"value": "ephemeral", "expires_at": 123}

        def fake_run(cmd, **kwargs):
            return FakeProc(stdout=show_payload(messages=[
                {"role": "user", "runId": "r1", "text": "hello thread"},
                {"role": "assistant", "runId": "r2", "text": "ready"},
            ]))

        with (
            patch.object(core, "mint", side_effect=fake_mint),
            patch.object(subprocess, "run", side_effect=fake_run),
        ):
            res = self.store.new_session(
                self.device,
                {
                    "client": "t3code",
                    "transports": ["realtime"],
                    "tools": [],
                    "context": {
                        "app": "com.t3tools.t3code",
                        "t3_target": {"thread_id": THREAD_ID, "environment_id": "env-local"},
                    },
                },
            )
        sid = res["session_id"]
        self.assertEqual(
            target_for(self.store, sid),
            {"kind": "t3", "thread_id": THREAD_ID, "title": "Debug T3 call attach", "environment_id": "env-local"},
        )
        self.assertEqual(len(mint_contexts), 1)
        self.assertEqual(
            mint_contexts[0]["t3_conversation"],
            [{"id": "r1", "role": "user", "text": "hello thread"}, {"id": "r2", "role": "assistant", "text": "ready"}],
        )

        # Invalid t3_target fails loudly instead of silently minting unattached
        with patch.object(core, "mint", side_effect=AssertionError("must not mint on invalid t3_target")):
            with self.assertRaises(ValueError):
                self.store.new_session(
                    self.device,
                    {
                        "client": "t3code",
                        "transports": ["realtime"],
                        "tools": [],
                        "context": {"app": "com.t3tools.t3code", "t3_target": {"thread_id": "not valid!"}},
                    },
                )

        # Unattached t3code session without t3_target continues working unchanged
        with patch.object(core, "mint", return_value={"value": "ephemeral", "expires_at": 123}):
            plain = self.store.new_session(
                self.device,
                {"client": "t3code", "transports": ["realtime"], "tools": [], "context": {"app": "com.t3tools.t3code"}},
            )
        self.assertIsNone(target_for(self.store, plain["session_id"]))

    def test_conversation_reads_bounded_t3_messages_and_handles_errors(self):
        target = {"kind": "t3", "thread_id": THREAD_ID, "title": "Thread"}
        msgs = [
            {"role": "system", "runId": "s0", "text": "ignored"},
            {"role": "user", "runId": "r1", "text": "u" * 900},
            {"role": "assistant", "runId": "r2", "text": "   "},
            {"role": "assistant", "runId": "r3", "text": "last reply"},
        ]
        got = conversation(target, limit=1, runner=lambda *a, **k: FakeProc(stdout=show_payload(messages=msgs)))
        self.assertEqual(got, [{"id": "r3", "role": "assistant", "text": "last reply"}])

        got2 = conversation(target, limit=5, runner=lambda *a, **k: FakeProc(stdout=show_payload(messages=msgs)))
        self.assertEqual(len(got2), 2)
        self.assertEqual(len(got2[0]["text"]), 700)

        self.assertEqual(conversation(target, runner=lambda *a, **k: FakeProc(returncode=1)), [])

        def broken(*a, **k):
            raise subprocess.TimeoutExpired("t3", 5)

        self.assertEqual(conversation(target, runner=broken), [])

    def test_relay_to_pinned_t3_thread(self):
        with self.store.connect() as db:
            db.execute(
                "INSERT OR REPLACE INTO sessions(id,device,client,created,updated,context,tools,transport) "
                "VALUES(?,?,?,?,?,?,?,?)",
                ("t3-sid", self.device, "t3code", 1.0, 1.0, "{}", "[]", "realtime"),
            )
            bind(db, "t3-sid", {"kind": "t3", "thread_id": THREAD_ID, "title": "Fix Call Mode"})

        # Rejects explicit override of pinned thread
        bad = relay.relay("hello", to="other", store=self.store, sid="t3-sid")
        self.assertEqual(bad["error"], "attached_target_is_immutable")

        seen = []

        def completed_runner(cmd, **kwargs):
            seen.append((cmd, kwargs))
            return FakeProc(stdout=json.dumps({
                "threadId": THREAD_ID,
                "runId": "run-1",
                "status": "completed",
                "reply": "Tests are now passing.",
                "error": "",
            }) + "\n")

        ok = relay.relay("Check tests", store=self.store, sid="t3-sid", wait=30, runner=completed_runner)
        self.assertTrue(ok["ok"])
        self.assertEqual(ok["reply_state"], "completed")
        self.assertEqual(ok["final_reply"], "Tests are now passing.")
        self.assertEqual(ok["say"], "Tests are now passing.")
        self.assertEqual(ok["speech"], "final")
        self.assertEqual(seen[0][0], ["/fixture/t3", "thread", "send", "--wait", "--json", THREAD_ID, "-"])
        self.assertIn("Check tests", seen[0][1]["input"])

        with self.store.connect() as db:
            row = db.execute("SELECT status, request FROM jobs WHERE session_id='t3-sid' ORDER BY id DESC LIMIT 1").fetchone()
        self.assertEqual(row["status"], "relay_accepted")
        self.assertEqual(json.loads(row["request"]), {"target_thread_id": THREAD_ID})

        # Waiting / exit 2 remains silent
        waiting = relay.relay(
            "Still running?",
            store=self.store,
            sid="t3-sid",
            wait=30,
            runner=lambda *a, **k: FakeProc(
                returncode=2,
                stdout=json.dumps({"threadId": THREAD_ID, "runId": "run-2", "status": "waiting", "reply": "", "error": ""}),
            ),
        )
        self.assertTrue(waiting["ok"])
        self.assertEqual(waiting["speech"], "silent")
        self.assertEqual(waiting["say"], "")

        # Failed turn gives accurate failure say (not "nothing was sent")
        failed = relay.relay(
            "Retry",
            store=self.store,
            sid="t3-sid",
            wait=30,
            runner=lambda *a, **k: FakeProc(
                returncode=1,
                stdout=json.dumps({"threadId": THREAD_ID, "runId": "run-3", "status": "failed", "reply": "", "error": "boom"}),
            ),
        )
        self.assertFalse(failed["ok"])
        self.assertEqual(failed["error"], "boom")

        failed_rc1 = relay.relay(
            "Retry 2",
            store=self.store,
            sid="t3-sid",
            wait=30,
            runner=lambda *a, **k: FakeProc(
                returncode=1,
                stdout=json.dumps({"threadId": THREAD_ID, "runId": "run-4", "status": "failed", "reply": "", "error": ""}),
            ),
        )
        self.assertFalse(failed_rc1["ok"])
        self.assertEqual(failed_rc1["error"], "t3_run_failed")
        self.assertEqual(failed_rc1["say"], "The attached thread (Fix Call Mode) failed to finish that turn.")

    def test_delegator_handle_routes_pinned_t3_session_and_instructions(self):
        class NoHermes:
            def __getattr__(self, name):
                raise AssertionError("attached T3 calls must not start a Hermes delegate run")

        class NoRouter:
            def route(self, *args):
                raise AssertionError("attached T3 calls must not route heuristically")

        class Call:
            sid = "t3-call-sid"
            closed = threading.Event()
            spoken = []

            def append(self, did, message):
                self.spoken.append(message)
                return True

        with self.store.connect() as db:
            db.execute(
                "INSERT INTO sessions(id,device,client,created,updated,context,tools) VALUES(?,?,?,?,?,?,?)",
                ("t3-call-sid", self.device, "t3code", 1.0, 1.0, "{}", "[]"),
            )
            bind(db, "t3-call-sid", {"kind": "t3", "thread_id": THREAD_ID, "title": "Target Thread"})

        instr = attached_instructions(self.store, "t3-call-sid", "did-t3")
        self.assertIn("T3 ATTACHED THREAD OVERRIDE", instr)
        self.assertIn("Target Thread", instr)

        delegator = Delegator(self.store, hermes=NoHermes(), router=NoRouter())
        with (
            patch("z0live_desktop.attached_lanes.small_answer", return_value=(None, {})),
            patch.object(
                subprocess,
                "run",
                return_value=FakeProc(stdout=json.dumps({
                    "threadId": THREAD_ID,
                    "runId": "run-9",
                    "status": "completed",
                    "reply": "Real T3 reply",
                    "error": "",
                }) + "\n"),
            ),
        ):
            delegator.handle(Call(), "did-t3", "What changed?")
        self.assertIn("Real T3 reply", json.dumps(Call.spoken))

    def test_bidi_open_includes_attached_t3_context_and_driving_mode(self):
        captured = {}

        def fake_signaler(offer, instructions, voice_name, access, scoped, realtime):
            captured["instructions"] = instructions
            return "v=0 answer", "rtc_test_123"

        def fake_run(cmd, **kwargs):
            return FakeProc(stdout=show_payload(
                title="Fix z0live inside Elements",
                messages=[
                    {"role": "user", "runId": "r1", "text": "get z0live working inside elements"},
                    {"role": "assistant", "runId": "r2", "text": "wiring frameless bidi now"},
                ],
            ))

        with patch.object(subprocess, "run", side_effect=fake_run):
            res = self.store.new_session(
                self.device,
                {
                    "client": "t3code",
                    "transports": ["bidi", "realtime"],
                    "tools": [],
                    "context": {
                        "app": "com.t3tools.t3code",
                        "project": "elements",
                        "thread_title": "Fix z0live inside Elements",
                        "branch": "staging",
                        "driving": True,
                        "t3_target": {"thread_id": THREAD_ID, "environment_id": "env-local"},
                    },
                },
            )
        self.assertEqual(res["transport"], "bidi")
        sid = res["session_id"]

        class DummyWs:
            def __iter__(self):
                return iter(())
            def send(self, msg):
                pass
            def close(self):
                pass

        with (
            patch.object(self.store.live, "signaler", side_effect=fake_signaler),
            patch.object(self.store.live, "access", return_value="tok"),
            patch.object(self.store.live, "connector", return_value=DummyWs()),
        ):
            opened = self.store.live.open(self.device, {"session_id": sid, "sdp": "v=0 offer"})
            self.store.live.close(sid)

        self.assertEqual(opened["sdp"], "v=0 answer")
        instr = captured["instructions"]
        self.assertIn("Fix z0live inside Elements", instr)
        self.assertIn("Driving mode is active", instr)
        self.assertIn("wiring frameless bidi now", instr)


class SidebandDependencyTests(unittest.TestCase):
    def test_release_lock_pins_the_sideband_client(self):
        # live.websocket_connect imports websockets lazily, so a lock without it ships a core whose
        # bidi sideband fails every call (ModuleNotFoundError): no delegation, phone tools or results.
        import inspect

        from z0live_desktop import live

        self.assertIn("from websockets.", inspect.getsource(live.websocket_connect))
        lock = Path(__file__).resolve().parents[2] / "voice-adapter" / "requirements.lock"
        pins = {line.split("==")[0].strip().lower() for line in lock.read_text().splitlines() if "==" in line}
        self.assertIn("websockets", pins)


if __name__ == "__main__":
    unittest.main()
