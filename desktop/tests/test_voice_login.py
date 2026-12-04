"""Exercise both broker paths with a fake Hermes process and upstream."""
import json
import os
import subprocess
from pathlib import Path
from unittest.mock import patch

from test_bidi import StoreCase, fake_token
from z0live_desktop import core, live


class VoiceLoginTests(StoreCase):
    def setUp(self):
        lanes = patch.dict(os.environ, {"Z0LIVE_LANES": "/nonexistent/z0live-test-lanes.json"})
        lanes.start()
        self.addCleanup(lanes.stop)
        super().setUp()
        self.addCleanup(self.store.live.close_all)
        self.token = fake_token()
        env = patch.dict(os.environ, {
            "Z0LIVE_HERMES_BIN": "/fixture/hermes",
            "Z0LIVE_PRIMARY_HOST_PROFILE": "voice-primary",
            "Z0LIVE_OPENAI_HERMES_PROFILE": " ",
            "Z0LIVE_CODEX_AUTH": str(Path(self.tmp.name) / "never-read.json"),
            "Z0LIVE_CODEX_CLI_FALLBACK": "1",
        })
        env.start()
        self.addCleanup(env.stop)
        fake_process = patch.object(subprocess, "check_output", side_effect=[
            json.dumps(["/fixture/python"]),
            json.dumps({"access_token": self.token, "account_id": "acct-unit"}),
        ])
        self.process = fake_process.start()
        self.addCleanup(fake_process.stop)

    def assert_profile(self, profile):
        commands = [c.args[0] for c in self.process.call_args_list]
        self.assertEqual(commands, [
            ["/fixture/hermes", "--print-runtime-command"],
            ["/fixture/python", "-I", str(core.ROOT / "voice-adapter/openai_login.py"), profile],
        ])
        for invocation in self.process.call_args_list:
            self.assertEqual(invocation.kwargs["stderr"], subprocess.DEVNULL)

    def test_legacy_client_mints_with_primary_hermes_login(self):
        with patch.object(core, "request_json", return_value={"value": "ephemeral", "expires_at": 123}) as upstream:
            result = self.store.new_session(self.device, {"client": "lawnchair"})
        self.assert_profile("voice-primary")
        self.assertEqual(result["transport"], "realtime")
        self.assertEqual(result["value"], "ephemeral")
        _, body, headers = upstream.call_args.args
        self.assertEqual(headers["Authorization"], "Bearer " + self.token)
        self.assertEqual(headers["ChatGPT-Account-ID"], "acct-unit")
        self.assertNotIn(self.token, json.dumps([body, result]))

    def test_t3code_client_mints_like_legacy_clients(self):
        with patch.object(core, "request_json", return_value={"value": "ephemeral", "expires_at": 123}):
            result = self.store.new_session(
                self.device,
                {"client": "t3code", "transports": ["realtime"], "tools": [], "context": {"app": "com.t3tools.t3code"}},
            )
        self.assertEqual(result["transport"], "realtime")
        self.assertEqual(result["value"], "ephemeral")
        self.assertTrue(result["session_id"])

    def test_unknown_client_is_still_rejected(self):
        with self.assertRaisesRegex(ValueError, "t3code"):
            self.store.new_session(self.device, {"client": "nope"})

    def test_bidi_signaling_uses_explicit_host_override(self):
        with (patch.dict(os.environ, {"Z0LIVE_OPENAI_HERMES_PROFILE": " voice-override "}),
              patch.object(self.store.live, "signaler", return_value=("v=0", "rtc_unit")) as signal,
              patch.object(live, "handoff_context", return_value=""),
              patch.object(live.LiveCall, "start")):
            answer = self.store.live.open(self.device, {"session_id": self.sid, "sdp": "v=0"})
        self.assert_profile("voice-override")
        self.assertEqual(signal.call_args.args[3], self.token)
        self.assertEqual(answer["call_id"], "rtc_unit")
        self.assertNotIn(self.token, json.dumps(answer))

    def test_unconfigured_or_default_profile_never_launches_resolver(self):
        for override, primary in [("", ""), ("default", "voice-primary"), ("", "default")]:
            with self.subTest(override=override, primary=primary), patch.dict(os.environ, {
                "Z0LIVE_OPENAI_HERMES_PROFILE": override, "Z0LIVE_PRIMARY_HOST_PROFILE": primary,
            }), self.assertRaisesRegex(RuntimeError, "named Hermes profile"):
                live.codex_access()
        self.process.assert_not_called()

    def test_failed_resolver_does_not_leak_output_or_contact_upstream(self):
        self.process.side_effect = [
            json.dumps(["/fixture/python"]),
            subprocess.CalledProcessError(1, "/fixture/python", output=self.token),
        ]
        with patch.object(core, "request_json") as upstream, self.assertNoLogs():
            with self.assertRaisesRegex(RuntimeError, "login unavailable for profile 'voice-primary'") as error:
                self.store.new_session(self.device, {"client": "lawnchair"})
        self.assertNotIn(self.token, str(error.exception))
        upstream.assert_not_called()
