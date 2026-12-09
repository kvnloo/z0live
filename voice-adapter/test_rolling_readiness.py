"""Fresh-slot readiness: a slow healthy start is promoted, a dead slot never is. No launchd, no hosted model."""
import json
import os
import socket
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import rolling_restart
from rolling_restart import roll
from voice_slots import Route, Slots


class Jobs:
    """The active slot always serves; the other becomes ready `delay` s after start, or never when None."""

    def __init__(self, active, other, delay):
        self.active, self.other, self.delay = active, other, delay
        self.started = None
        self.stopped = False
        self.servers = []
        for port in (active, other):
            server = ThreadingHTTPServer(("127.0.0.1", port), self.handler(port))
            threading.Thread(target=server.serve_forever, daemon=True).start()
            self.servers.append(server)

    def handler(jobs, port):
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                pid = jobs.pid(port)
                up = port == jobs.active or (jobs.delay is not None and jobs.started is not None
                                             and time.monotonic() - jobs.started >= jobs.delay)
                if pid is None or not up:
                    self.send_response(503)
                    self.end_headers()
                    return
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps({"ready": True, "pid": pid}).encode())

            def log_message(self, *args):
                pass
        return Handler

    def pid(self, port):
        if port == self.active:
            return None if self.stopped else os.getpid()
        return os.getpid() if self.started is not None else None

    def start(self, port):
        self.started = time.monotonic()

    def stop(self, port):
        if port == self.active:
            self.stopped = True
        else:
            self.started = None

    def close(self):
        for server in self.servers:
            server.shutdown()
            server.server_close()


class ReadinessTests(unittest.TestCase):
    def setUp(self):
        ports = []
        for _ in range(2):
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                ports.append(sock.getsockname()[1])
        self.ports = tuple(ports)
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.slots = Slots(directory, self.ports)
        self.slots.write(Route(self.ports[0]))
        self.release = directory / "r"
        python = self.release / "voice-adapter/.venv/bin/python"
        python.parent.mkdir(parents=True)
        python.symlink_to(sys.executable)
        (self.release / "voice-adapter/mobile_live.py").touch()
        (self.release / "desktop").mkdir()
        self.enterContext(patch.object(rolling_restart, "proxy_routes_to"))
        self.trace = []

    def jobs(self, delay):
        jobs = Jobs(*self.ports, delay)
        self.addCleanup(jobs.close)
        return jobs

    def test_delayed_healthy_start_is_promoted(self):
        jobs = self.jobs(delay=1.5)
        roll(self.slots, jobs, self.release, ready_wait=10, trace=self.trace.append)
        self.assertEqual(self.slots.read(), Route(self.ports[1]))
        stamps = {event: float(stamp) for stamp, event in (line.split(" ", 1) for line in self.trace)}
        waited = stamps[f"slot {self.ports[1]} ready; promoting"] - stamps[f"slot {self.ports[1]} start"]
        self.assertGreaterEqual(waited, 1.5)
        print("readiness trace:", *self.trace, f"(cold start took {waited:.2f}s)", sep="\n  ")

    def test_dead_slot_is_not_promoted(self):
        jobs = self.jobs(delay=None)
        with self.assertRaisesRegex(RuntimeError, "not ready; route unchanged"):
            roll(self.slots, jobs, self.release, ready_wait=1, trace=self.trace.append)
        self.assertEqual(self.slots.read(), Route(self.ports[0], "staging"))
        self.assertFalse(any("promoting" in line for line in self.trace))
        self.assertFalse(jobs.stopped)

    def test_slot_that_dies_after_start_is_not_promoted(self):
        jobs = self.jobs(delay=0.5)
        original = jobs.start

        def start_then_die(port):
            original(port)
            threading.Timer(0.2, lambda: setattr(jobs, "started", None)).start()
        jobs.start = start_then_die
        with self.assertRaisesRegex(RuntimeError, "not ready"):
            roll(self.slots, jobs, self.release, ready_wait=1.5, trace=self.trace.append)
        self.assertEqual(self.slots.read().active, self.ports[0])


if __name__ == "__main__":
    unittest.main()
