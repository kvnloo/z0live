"""running_host: host-path asks go to the profile's running Hermes host; any failure returns None so the caller
runs the per-ask process instead."""
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest import mock

import running_host


class _Host(BaseHTTPRequestHandler):
    status = 200
    answer = "It is noon."
    seen = []

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        type(self).seen.append((self.path, self.headers.get("Authorization"), self.headers.get("X-Hermes-Session-Id"),
                                body))
        self.send_response(type(self).status)
        self.send_header("X-Hermes-Session-Id", self.headers.get("X-Hermes-Session-Id"))
        self.end_headers()
        self.wfile.write(json.dumps({"choices": [{"message": {"content": type(self).answer}}]}).encode())

    def log_message(self, *a):
        pass


class RunningHost(unittest.TestCase):
    def setUp(self):
        _Host.status, _Host.answer, _Host.seen = 200, "It is noon.", []
        self.server = HTTPServer(("127.0.0.1", 0), _Host)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.tmp = tempfile.TemporaryDirectory()
        self.data = Path(self.tmp.name)
        (self.data / ".hermes-api-key").write_text("k1\n")
        self.env = {"Z0LIVE_PRIMARY_HOST_PROFILE": "poteto", "Z0LIVE_DATA": str(self.data),
                    "Z0LIVE_PRIMARY_HOST_PORT": str(self.server.server_port), "Z0LIVE_RUNNING_HOST": "on"}

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def test_primary_profile_asks_the_running_host_in_the_given_session(self):
        got = running_host.ask("what time is it", "poteto", "s-1", 5, self.env)
        self.assertEqual(got, ("It is noon.", "s-1"))
        path, auth, session, body = _Host.seen[0]
        self.assertEqual((path, auth, session), ("/v1/chat/completions", "Bearer k1", "s-1"))
        self.assertEqual(body["messages"][-1], {"role": "user", "content": "what time is it"})

    def test_new_ask_gets_a_fresh_session(self):
        answer, sid = running_host.ask("hi", "poteto", "", 5, self.env)
        self.assertTrue(sid.startswith("z0live-voice-poteto-"))

    def test_failures_return_none(self):
        _Host.status = 409
        self.assertIsNone(running_host.ask("hi", "poteto", "s", 5, self.env))
        _Host.status, _Host.answer = 200, "  "
        self.assertIsNone(running_host.ask("hi", "poteto", "s", 5, self.env))
        down = {**self.env, "Z0LIVE_PRIMARY_HOST_PORT": "1"}
        self.assertIsNone(running_host.ask("hi", "poteto", "s", 5, down))
        (self.data / ".hermes-api-key").unlink()
        self.assertIsNone(running_host.ask("hi", "poteto", "s", 5, self.env))

    def test_off_and_unserved_profiles_return_none(self):
        self.assertIsNone(running_host.ask("hi", "poteto", "s", 5, {**self.env, "Z0LIVE_RUNNING_HOST": "off"}))
        unset = {k: v for k, v in self.env.items() if k != "Z0LIVE_RUNNING_HOST"}
        self.assertIsNone(running_host.ask("hi", "poteto", "s", 5, unset))  # default off
        self.assertIsNone(running_host.ask("hi", "", "s", 5, self.env))
        with mock.patch("guest_join.port", return_value=None):
            self.assertIsNone(running_host.ask("hi", "nobody", "s", 5, self.env))
        self.assertEqual(_Host.seen, [])

    def test_guest_host_profile_uses_its_port_and_key(self):
        with tempfile.TemporaryDirectory() as home:
            keys = Path(home) / ".config/z0live/guest-hosts"
            keys.mkdir(parents=True)
            (keys / "tek.key").write_text("tk")
            with mock.patch.dict(os.environ, {"HOME": home}), \
                    mock.patch("guest_join.port", return_value=self.server.server_port):
                self.assertEqual(running_host.ask("hi", "tek", "s-2", 5, self.env), ("It is noon.", "s-2"))
        self.assertEqual(_Host.seen[0][1], "Bearer tk")


class HermesOnceUsesTheRunningHost(unittest.TestCase):
    def test_warm_answer_skips_the_process(self):
        import mobile_live as live
        with mock.patch.object(live.running_host, "ask", return_value=("warm", "s-9")), \
                mock.patch.object(live.subprocess, "run") as run:
            self.assertEqual(live._hermes_once("hi", "poteto", "s-9", True), ("warm", "s-9"))
        run.assert_not_called()

    def test_no_host_falls_back_to_the_process(self):
        import mobile_live as live
        done = mock.Mock(returncode=0, stdout="cold\n", stderr="session_id: s-3\n")
        with mock.patch.object(live.running_host, "ask", return_value=None), \
                mock.patch.object(live.subprocess, "run", return_value=done) as run:
            self.assertEqual(live._hermes_once("hi", "poteto", "", True), ("cold", "s-3"))
        run.assert_called_once()


if __name__ == "__main__":
    unittest.main()
