"""The intent loop's round page and its display proof. No live call, no TV: a stdlib server stands in for the TV
now-server's /artifacts/ and /api/tvlog (same log line), and headless Chrome is the display when one is installed."""
import http.server
import json
import os
import shutil
import subprocess
import tempfile
import threading
import unittest
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import intent_loop
import intent_loop_accept
import intent_loop_view

CALL = "hermes-subscription-0a1b2c3d4e5f"
CARDS = {"t_aaaa1111": ("running", "Gemma fast lane deploy"), "t_bbbb2222": ("done", "Morning digest: 15-minute list")}


def two_round_loop(trace_rows, root: Path, label: str) -> intent_loop.IntentLoop:
    """The real IntentLoop through two rounds. guest.said and primary_read are the voice events mobile_live adds."""
    def trace(ev, **kw):
        trace_rows.append({"ev": ev, **kw})

    def verify(card):
        status, title = CARDS[card]
        return {"card": card, "verified": True, "status": status, "title": title, "read_at": 0}

    loop = intent_loop.IntentLoop(CALL, trace, verify, intent_loop.file_publisher(CALL, root), label=label)

    def grok(text):
        trace("guest.said", text=text)
        loop.grok_said(text)

    loop.owner_said("Grok, run the intent loop with Hermes.")
    grok("Priority one: close one money loop <first>.")
    loop.hermes_answered("Card t_aaaa1111 is running: the Gemma fast lane deploy.")
    trace("intent_loop.primary_read", round_id=loop.current.id)
    grok("Accept. That keeps the money loop first.")
    grok("Priority two: a morning digest.")
    loop.hermes_answered("Card t_bbbb2222 is done: the morning digest lists what needs fifteen minutes.")
    trace("intent_loop.primary_read", round_id=loop.current.id)
    grok("Redirect: show that digest on the TV before calling it done.")
    trace("call.closed")
    return loop


def chrome() -> str | None:
    mac = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
    return next((c for c in (os.environ.get("CHROME"), shutil.which("google-chrome"), shutil.which("chromium"), mac)
                 if c and Path(c).is_file()), None)


class FakeTvServer(http.server.ThreadingHTTPServer):
    """/artifacts/<slug>/ from a directory and /api/tvlog appended to a log, as the TV now-server writes it."""
    def __init__(self, artifacts: Path, log: Path):
        self.artifacts, self.log = artifacts, log
        super().__init__(("127.0.0.1", 0), Handler)


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        u = urlparse(self.path)
        if u.path == "/api/tvlog":
            msg = (parse_qs(u.query).get("m") or [""])[0][:2000]
            with open(self.server.log, "a") as f:
                f.write(f"{datetime.now().strftime('%H:%M:%S')} {self.client_address[0]} {msg}\n")
            body, kind = b"ok", "text/plain"
        else:
            f = self.server.artifacts / u.path.removeprefix("/artifacts/") / "index.html"
            if not f.is_file():
                self.send_response(404); self.end_headers(); return
            body, kind = f.read_bytes(), "text/html"
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class PageTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.rows = []
        self.loop = two_round_loop(self.rows, self.tmp / "intent-loop", "isolated-harness")
        self.page = self.tmp / "tv-artifacts" / "intent-loop-0a1b2c3d" / "index.html"

    def test_publisher_writes_one_panel_per_round_with_all_four_voices(self):
        html = self.page.read_text()
        for r in self.loop.rounds:
            self.assertIn(f'data-round-id="{r.id}"', html)
        self.assertEqual([r.id for r in self.loop.rounds], ["il-0a1b2c3d-r1", "il-0a1b2c3d-r2"])
        for text in ("Priority one: close one money loop &lt;first&gt;.", "t_aaaa1111", "Gemma fast lane deploy",
                     "the morning digest lists what needs fifteen minutes", "ACCEPT", "REDIRECT"):
            self.assertIn(text, html)
        self.assertNotIn("<first>", html)  # model text is escaped
        self.assertIn("isolated-harness, not a live call", html)
        self.assertNotIn("http-equiv=\"refresh\"", html)  # a finished loop stops reloading

    def test_an_open_loop_reloads_and_a_live_one_is_not_labelled(self):
        rec = {**self.loop.record(), "state": "verdict", "label": "live"}
        html = intent_loop_view.page(rec)
        self.assertIn('http-equiv="refresh"', html)
        self.assertNotIn("not a live call", html)

    def test_proof_keeps_one_channel_and_one_call(self):
        lines = ["05:00:01 127.0.0.1 intent_loop shown channel=tv call=a rounds=il-a-r1,il-a-r2",
                 "05:00:02 127.0.0.1 intent_loop shown channel=dash call=a rounds=il-a-r1",
                 "05:00:03 127.0.0.1 intent_loop shown channel=tv call=b rounds=il-b-r1",
                 "05:00:04 127.0.0.1 perf fps_now=2 view=factory"]
        self.assertEqual(intent_loop_view.proof(lines, "tv", "a"), [lines[0]])
        self.assertEqual(intent_loop_view.proof(lines, "dash"), [lines[1]])
        self.assertEqual(len(intent_loop_view.proof(lines, "tv")), 2)


class DisplayProofTest(unittest.TestCase):
    """Both displays render the same two-round record; each one's own report is its proof file."""
    def test_tv_and_dash_proof_pass_the_acceptance_check_and_the_harness_trace_still_fails(self):
        exe = chrome()
        if not exe:
            self.skipTest("no Chrome to act as the display")
        tmp = Path(tempfile.mkdtemp())
        rows = []
        two_round_loop(rows, tmp / "intent-loop", "isolated-harness")
        log = tmp / "tv-app.log"
        server = FakeTvServer(tmp / "tv-artifacts", log)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            base = f"http://127.0.0.1:{server.server_address[1]}/artifacts/intent-loop-0a1b2c3d/"
            for url in (base, base + "?channel=dash"):
                subprocess.run([exe, "--headless=new", "--disable-gpu", "--no-first-run", "--virtual-time-budget=5000",
                                f"--user-data-dir={tmp / 'chrome'}", "--dump-dom", url],
                               capture_output=True, timeout=60, check=True)
        finally:
            server.shutdown()
        lines = log.read_text().splitlines()
        proofs = []
        for channel in ("tv", "dash"):
            shown = intent_loop_view.proof(lines, channel, CALL)
            self.assertEqual(len(shown), 1, lines)
            self.assertTrue(shown[0].endswith("rounds=il-0a1b2c3d-r1,il-0a1b2c3d-r2"), shown)
            p = tmp / f"{channel}.log"
            p.write_text("\n".join(shown))
            proofs.append(p)
        trace = tmp / "harness.jsonl"
        trace.write_text("\n".join(json.dumps(r) for r in rows))
        harness = intent_loop_accept.check(trace, proofs)
        self.assertEqual(harness["problems"], ["trace is an isolated harness, not a live call"])  # proof half passes
        live = tmp / "live.jsonl"
        live.write_text("\n".join(json.dumps({**r, "label": "live"} if "label" in r else r) for r in rows))
        self.assertTrue(intent_loop_accept.check(live, proofs)["pass"])
        background = tmp / "cards.log"  # card ids alone are not round ids
        background.write_text("t_aaaa1111 t_bbbb2222")
        self.assertFalse(intent_loop_accept.check(live, [proofs[0], background])["pass"])


if __name__ == "__main__":
    unittest.main()
