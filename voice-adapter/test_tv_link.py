"""tv_link against a stub TV server over real loopback HTTP."""
import json
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import tv_link
from tv_intent import Screen

ACT = r"view:[a-z]{2,16}|prev|next|last"


class Stub(BaseHTTPRequestHandler):
    acts, slow = [], 0.0
    views = {"home": ["1 HOME", "2 FACTORY", "BUBBLE = ONE WORKSTREAM"], "factory": ["VIDEOS IN THE QUEUE"]}

    def log_message(self, *a):
        pass

    def answer(self, code, body):
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        time.sleep(self.slow)
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        if u.path == "/api/tvact":
            import re
            if not re.fullmatch(ACT, q.get("act", "")):
                return self.answer(400, {"ok": False, "error": "unknown act"})
            Stub.acts.append(q["act"])
            return self.answer(200, {"seq": len(Stub.acts), "act": q["act"]})
        if u.path == "/api/now":
            return self.answer(200, {"show": {"view": "home", "args": {}}})
        if u.path == "/api/view":
            words = Stub.views.get(q.get("name"), [])
            return self.answer(200, {"view": q.get("name"), "catalog": list(Stub.views),
                                     "items": [{"k": "text", "s": w} for w in words] + [{"k": "rect"}]})
        self.answer(404, {})


class TvLink(unittest.TestCase):
    def setUp(self):
        Stub.acts, Stub.slow = [], 0.0
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Stub)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{self.server.server_address[1]}"
        cache = {"screen": Screen(view="home", catalog=tv_link.CATALOG), "at": float("-inf"),
                 "pages_at": float("-inf"), "busy": False}
        for p in (patch.object(tv_link, "TV_URL", url), patch.dict(tv_link._cache, cache)):
            p.start()
            self.addCleanup(p.stop)

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def test_a_test_run_never_points_at_the_real_tv(self):
        import importlib
        fresh = importlib.reload(tv_link)
        self.assertEqual(fresh.TV_URL, "http://127.0.0.1:9")

    def test_press_reaches_the_tv(self):
        out = tv_link.press("view:home")
        self.assertTrue(out["ok"])
        self.assertEqual(Stub.acts, ["view:home"])
        self.assertLess(out["ms"], 500)

    def test_an_act_the_tv_refuses_is_not_ok(self):
        out = tv_link.press("view:Home!")
        self.assertFalse(out["ok"])
        self.assertIn("400", out["error"])

    def test_a_dead_tv_is_not_ok(self):
        with patch.object(tv_link, "TV_URL", "http://127.0.0.1:9"):
            self.assertFalse(tv_link.press("view:home")["ok"])

    def test_refresh_reads_the_catalog_and_every_pages_words(self):
        screen = tv_link.refresh()
        self.assertEqual(screen.catalog, ("home", "factory"))
        self.assertIn("2 FACTORY", screen.words)
        self.assertEqual(screen.pages["factory"], ("VIDEOS IN THE QUEUE",))

    def test_screen_never_waits_on_the_tv(self):
        Stub.slow = 0.3
        began = time.monotonic()
        first = tv_link.screen()
        self.assertLess(time.monotonic() - began, 0.1)
        self.assertEqual(first.catalog, tv_link.CATALOG)  # cold: the known page order
        deadline = time.monotonic() + 10
        while tv_link.screen().catalog == tv_link.CATALOG and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertEqual(tv_link.screen().catalog, ("home", "factory"))  # the background refresh landed


if __name__ == "__main__":
    unittest.main()
