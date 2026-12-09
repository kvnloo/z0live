"""Sparks feed contract (sparks.py): validation/redaction, states, interactions, and the HTTP round trip
with the device bearer. docs/SPARKS.md is the wire contract."""

import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from z0live_desktop.core import Store
from z0live_desktop.server import Server, Handler
from z0live_desktop import sparks as S

NOW = 1_800_000_000.0


def card(i, **kw):
    base = {"id": f"c{i}", "title": f"Idea {i}", "seed_prompt": f"Make something from idea {i}",
            "source": {"kind": "youtube", "label": "YouTube", "url": f"https://youtu.be/x{i}"},
            "thumbnail_url": f"https://img.example/{i}.jpg"}
    base.update(kw)
    return base


def feed(n=6, **kw):
    doc = {"schema": S.FEED_SCHEMA, "generated_at": NOW - 60, "sources_connected": ["youtube"],
           "hero": {"id": "h1", "hook": "That synth video", "source": {"kind": "youtube"}, "visual_cue": {"glyph": "🎹"}},
           "cards": [card(i) for i in range(n)]}
    doc.update(kw)
    return doc


class BuildRecentTests(unittest.TestCase):
    def test_unconnected_when_no_feed_or_wrong_schema_or_no_sources(self):
        for doc in (None, [], {"schema": "other"}, feed(sources_connected=[]), feed(sources_connected=["bogus"])):
            out = S.build_recent(doc, NOW)
            self.assertEqual(out["state"], "unconnected", doc)
            self.assertIsNone(out["hero"])
            self.assertEqual(out["cards"], [])
            self.assertIn("hint", out["setup"])

    def test_ready_returns_hero_and_capped_cards(self):
        out = S.build_recent(feed(12), NOW)
        self.assertEqual(out["state"], "ready")
        self.assertEqual(out["schema"], S.RECENT_SCHEMA)
        self.assertEqual(out["hero"]["id"], "h1")
        self.assertEqual([c["id"] for c in out["cards"]], [f"c{i}" for i in range(8)])
        self.assertEqual(len(S.build_recent(feed(12), NOW, limit=5)["cards"]), 5)
        self.assertEqual(len(S.build_recent(feed(12), NOW, limit=1)["cards"]), 4)  # clamps 4..8

    def test_order_is_the_producers_order(self):
        doc = feed(5)
        doc["cards"].reverse()
        self.assertEqual([c["id"] for c in S.build_recent(doc, NOW)["cards"]], ["c4", "c3", "c2", "c1", "c0"])

    def test_empty_when_connected_but_nothing_or_stale(self):
        self.assertEqual(S.build_recent(feed(0), NOW)["reason"], "no_items")
        old = S.build_recent(feed(generated_at=NOW - S.STALE_AFTER - 1), NOW)
        self.assertEqual((old["state"], old["reason"], old["cards"]), ("empty", "stale", []))
        self.assertEqual(S.build_recent(feed(generated_at=None), NOW)["reason"], "stale")

    def test_missing_hero_falls_back_to_first_card(self):
        doc = feed(5)
        del doc["hero"]
        out = S.build_recent(doc, NOW)
        self.assertEqual(out["hero"]["id"], "c0")
        self.assertEqual(out["hero"]["hook"], "Idea 0")

    def test_invalid_and_duplicate_cards_are_dropped_not_fatal(self):
        doc = feed(0)
        doc["cards"] = [card(1), card(1), {"id": "x"}, "junk", card(2, title=""), card(3, id="../etc"),
                        card(4, seed_prompt=None), card(5)]
        self.assertEqual([c["id"] for c in S.build_recent(doc, NOW)["cards"]], ["c1", "c5"])

    def test_card_without_visual_gets_default_cue(self):
        doc = feed(0)
        c = card(1)
        del c["thumbnail_url"]
        doc["cards"] = [c]
        self.assertEqual(S.build_recent(doc, NOW)["cards"][0]["visual_cue"], {"glyph": "✦"})

    def test_dismissed_ids_are_hidden(self):
        out = S.build_recent(feed(6), NOW, dismissed=frozenset({"c0", "h1"}))
        self.assertNotIn("c0", [c["id"] for c in out["cards"]])
        self.assertNotEqual(out["hero"]["id"], "h1")

    def test_secrets_never_reach_the_client(self):
        leaks = ["Bearer abcdefghijklmnop1234", "sk-abcdefghijklmnopqrstuv", "ghp_" + "a" * 24,
                 "token=supersecretvalue", "sentinel_abc12345", "-----BEGIN PRIVATE KEY-----",
                 "eyJhbGciOiJIUzI1.eyJzdWIiOiIxMjM0.sig"]
        doc = feed(0)
        doc["cards"] = [card(i, title="ok " + leak) for i, leak in enumerate(leaks)] + \
            [card(50, seed_prompt="x " + leaks[0]), card(51)]
        doc["hero"] = {"id": "h", "hook": leaks[1]}
        out = S.build_recent(doc, NOW)
        self.assertEqual([c["id"] for c in out["cards"]], ["c51"])
        self.assertEqual(out["hero"]["id"], "c51")  # poisoned hero replaced, not leaked
        blob = json.dumps(out)
        for leak in leaks:
            self.assertNotIn(leak, blob)

    def test_urls_are_sanitized(self):
        self.assertEqual(S.clean_url("https://u:p@host.example/a?token=1&v=2#frag"), "https://host.example/a")
        self.assertEqual(S.clean_url("https://h.example/a?token=1&v=2&sig=z#f", keep_query=True), "https://h.example/a?v=2")
        for bad in ("javascript:alert(1)", "file:///etc/passwd", "data:image/png;base64,AAAA", "ftp://x/y", "", None, 5,
                    "https://h.example/<x>", "https://h.example/" + "a" * 2100):
            self.assertIsNone(S.clean_url(bad), bad)
        c = S.clean_card(card(1, thumbnail_url="data:image/png;base64,AAAA", source={"kind": "evil", "url": "file:///x"}))
        self.assertNotIn("thumbnail_url", c)
        self.assertEqual(c["source"], {"kind": "other"})

    def test_text_is_capped_and_whitespace_normalised(self):
        c = S.clean_card(card(1, title="  a\n b  " + "z" * 200, seed_prompt="p" * 900))
        self.assertTrue(c["title"].startswith("a b zzz"))
        self.assertEqual((len(c["title"]), len(c["seed_prompt"])), (80, 600))

    def test_no_unexpected_keys_leak_through(self):
        out = S.build_recent(feed(4, cards=[card(i, access_token="x", cookie="y", raw_history=["a"]) for i in range(4)]), NOW)
        for c in out["cards"]:
            self.assertEqual(set(c) - {"thumbnail_url"}, {"id", "title", "source", "seed_prompt"})


class SparksStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR"))
        self.addCleanup(self.tmp.cleanup)
        env = patch.dict(os.environ, {}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("Z0LIVE_SPARKS_FEED", None)
        self.clock = [NOW]
        self.sp = S.Sparks(self.tmp.name, clock=lambda: self.clock[0])

    def write(self, doc):
        self.sp.feed_path.write_text(doc if isinstance(doc, str) else json.dumps(doc))

    def test_missing_or_corrupt_feed_degrades_to_unconnected(self):
        self.assertEqual(self.sp.recent("d")["state"], "unconnected")
        self.write("{half written")
        self.assertEqual(self.sp.recent("d")["state"], "unconnected")
        self.write(" " * (S.FEED_MAX_BYTES + 1))
        self.assertEqual(self.sp.recent("d")["state"], "unconnected")

    def test_recent_reads_feed_and_validates_limit(self):
        self.write(feed(8))
        self.assertEqual(len(self.sp.recent("d", {"limit": ["6"]})["cards"]), 6)
        with self.assertRaises(S.SparksError):
            self.sp.recent("d", {"limit": ["many"]})

    def test_interact_logs_stamped_private_record(self):
        self.write(feed(5))
        out = self.sp.interact("dev1", {"spark_id": "c2", "event": "seed", "position": 2, "event_id": "e1",
                                        "card_ids": ["c0", "c1"]})
        self.assertEqual(out, {"ok": True, "recorded": True, "duplicate": False})
        rec = json.loads(self.sp.log_path.read_text().splitlines()[0])
        self.assertEqual((rec["device"], rec["ts"], rec["known"], rec["surface"], rec["event"]),
                         ("dev1", NOW, True, "elements", "seed"))
        self.assertEqual(stat.S_IMODE(self.sp.log_path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.sp.dir.stat().st_mode), 0o700)

    def test_unknown_spark_is_flagged_not_rejected(self):
        self.write(feed(5))
        self.sp.interact("d", {"spark_id": "gone", "event": "tap"})
        self.assertFalse(json.loads(self.sp.log_path.read_text())["known"])

    def test_event_id_makes_retries_idempotent_per_device(self):
        body = {"spark_id": "c1", "event": "tap", "event_id": "e9"}
        self.assertTrue(self.sp.interact("d", body)["recorded"])
        self.assertTrue(self.sp.interact("d", body)["duplicate"])
        self.assertTrue(self.sp.interact("other", body)["recorded"])
        self.assertEqual(len(self.sp.log_path.read_text().splitlines()), 2)

    def test_invalid_interactions_refused_and_not_logged(self):
        for bad in ([], {"event": "tap"}, {"spark_id": "c1"}, {"spark_id": "c1", "event": "like"},
                    {"spark_id": "../x", "event": "tap"}, {"spark_id": "c1", "event": "tap", "token": "t"},
                    {"spark_id": "c1", "event": "tap", "position": True},
                    {"spark_id": "c1", "event": "tap", "position": 99},
                    {"spark_id": "c1", "event": "tap", "card_ids": ["a"] * 9},
                    {"spark_id": "c1", "event": "tap", "event_id": "bad id"}):
            with self.assertRaises(S.SparksError, msg=repr(bad)):
                self.sp.interact("d", bad)
        self.assertFalse(self.sp.log_path.exists())

    def test_dismiss_hides_per_device_and_survives_restart(self):
        self.write(feed(6))
        self.sp.interact("d1", {"spark_id": "c0", "event": "dismiss"})
        self.assertNotIn("c0", [c["id"] for c in self.sp.recent("d1")["cards"]])
        self.assertIn("c0", [c["id"] for c in self.sp.recent("d2")["cards"]])
        again = S.Sparks(self.tmp.name, clock=lambda: NOW)
        self.assertNotIn("c0", [c["id"] for c in again.recent("d1")["cards"]])

    def test_log_rotates(self):
        self.sp.log_path.write_text("x" * (S.LOG_MAX_BYTES + 1))
        self.sp.interact("d", {"spark_id": "c1", "event": "tap"})
        self.assertTrue(self.sp.log_path.with_suffix(".jsonl.1").exists())
        self.assertEqual(len(self.sp.log_path.read_text().splitlines()), 1)

    def test_feed_path_env_override(self):
        other = Path(self.tmp.name) / "elsewhere.json"
        other.write_text(json.dumps(feed(5)))
        with patch.dict(os.environ, {"Z0LIVE_SPARKS_FEED": str(other)}):
            sp = S.Sparks(self.tmp.name, clock=lambda: NOW)
        self.assertEqual(sp.recent("d")["state"], "ready")


class HttpTests(unittest.TestCase):
    def setUp(self):
        picked = patch("z0live_desktop.voice_runtime.load_plan", return_value=None)
        picked.start()
        self.addCleanup(picked.stop)
        self.tmp = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR"))
        self.addCleanup(self.tmp.cleanup)
        with patch.dict(os.environ):
            os.environ.pop("Z0LIVE_SPARKS_FEED", None)
            self.store = Store(self.tmp.name)
        self.store.sparks.clock = lambda: NOW
        self.token = self.store.pair("elements phone")
        server = Server(("127.0.0.1", 0), Handler)
        server.store = self.store
        server.origins = set()
        server.stop = threading.Event()
        server.sse_lock = threading.Lock()
        server.sse_clients = 0
        threading.Thread(target=server.serve_forever, daemon=True).start()

        def stop():
            server.shutdown()
            server.server_close()

        self.addCleanup(stop)
        self.base = f"http://127.0.0.1:{server.server_port}"

    def call(self, path, body=None, token="default"):
        token = self.token if token == "default" else token
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = "Bearer " + token
        request = urllib.request.Request(self.base + path, data=None if body is None else json.dumps(body).encode(),
                                         headers=headers)
        with urllib.request.urlopen(request, timeout=10) as r:
            return r.status, json.loads(r.read())

    def code(self, *args, **kw):
        with self.assertRaises(urllib.error.HTTPError) as caught:
            self.call(*args, **kw)
        return caught.exception.code

    def test_requires_device_bearer(self):
        for token in (None, "nope"):
            self.assertEqual(self.code("/v1/sparks/recent", token=token), 401)
            self.assertEqual(self.code("/v1/sparks/interact", {"spark_id": "a", "event": "tap"}, token=token), 401)
        self.assertFalse((Path(self.tmp.name) / "sparks" / "interactions.jsonl").exists())

    def test_revoked_device_loses_access(self):
        self.call("/v1/sparks/recent")
        self.store.revoke_token(self.token)
        self.assertEqual(self.code("/v1/sparks/recent"), 401)

    def test_voice_scope_cannot_reach_sparks(self):
        from z0live_desktop.identity_voice import voice_route
        self.assertFalse(voice_route("GET", "/v1/sparks/recent"))
        self.assertFalse(voice_route("POST", "/v1/sparks/interact"))

    def test_unconnected_then_ready_then_interact_roundtrip(self):
        status, out = self.call("/v1/sparks/recent")
        self.assertEqual((status, out["state"], out["cards"]), (200, "unconnected", []))
        self.store.sparks.feed_path.write_text(json.dumps(feed(6)))
        status, out = self.call("/v1/sparks/recent?limit=5")
        self.assertEqual((out["state"], len(out["cards"]), out["hero"]["id"]), ("ready", 5, "h1"))
        status, res = self.call("/v1/sparks/interact", {"spark_id": "c1", "event": "seed", "position": 1, "event_id": "e1"})
        self.assertEqual((status, res["recorded"]), (200, True))
        device = self.store.authenticate(self.token)
        rec = json.loads((Path(self.tmp.name) / "sparks" / "interactions.jsonl").read_text())
        self.assertEqual((rec["device"], rec["spark_id"], rec["event"]), (device, "c1", "seed"))
        self.call("/v1/sparks/interact", {"spark_id": "c0", "event": "dismiss"})
        _, out = self.call("/v1/sparks/recent")
        self.assertNotIn("c0", [c["id"] for c in out["cards"]])

    def test_bad_requests_are_400(self):
        self.assertEqual(self.code("/v1/sparks/interact", {"spark_id": "a", "event": "like"}), 400)
        self.assertEqual(self.code("/v1/sparks/recent?limit=x"), 400)

    def test_response_never_contains_bearer_or_device_token(self):
        self.store.sparks.feed_path.write_text(json.dumps(feed(5)))
        _, out = self.call("/v1/sparks/recent")
        self.assertNotIn(self.token, json.dumps(out))


if __name__ == "__main__":
    unittest.main()
