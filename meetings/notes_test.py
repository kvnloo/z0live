from pathlib import Path
from tempfile import TemporaryDirectory
import unittest


class StoreTests(unittest.TestCase):
    def setUp(self):
        from meetings.notes import NotesStore

        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "notes"
        self.store = NotesStore(self.root)
        self.meeting = self.store.create()

    def test_record_is_durable_diarized_and_idempotent(self):
        from meetings.notes import NotesStore

        def write(text, start, speaker, key):
            return self.store.append(self.meeting, speaker=speaker, text=text,
                                     start_ms=start, end_ms=start + 10, event_id=key)

        second = write("Later", 50, "guest-fixture", "track-b-1")
        first = write("Earlier", 0, "owner-fixture", "track-a-1")
        self.assertEqual(first, write("Earlier", 0, "owner-fixture", "track-a-1"))
        with self.assertRaises(ValueError):
            write("Collision", 0, "owner-fixture", "track-a-1")
        record = NotesStore(self.root).record(self.meeting)
        self.assertEqual([x["id"] for x in record["transcript"]], [first, second])
        self.assertEqual([x["speaker"] for x in record["transcript"]], ["owner-fixture", "guest-fixture"])
        self.assertEqual(self.root.stat().st_mode & 0o777, 0o700)
        self.assertEqual((self.root / "records.sqlite3").stat().st_mode & 0o777, 0o600)
        other = self.store.create()
        self.assertEqual(self.store.record(other)["transcript"], [])

    def test_rolling_notes_and_actions_cite_sources_without_guessing_owners(self):
        def add(text):
            return self.store.append(self.meeting, speaker="rtc-fixture", text=text,
                                     start_ms=0, end_ms=10)

        self.assertEqual(self.store.record(self.meeting)["action_items"], [])
        proposed = add("Maybe Lee should rotate the fixture.")
        picked = add("Decision: Use the square fixture.")
        unassigned = add("Action: Check the fixture.")
        named = add("Action (Lee): Measure the fixture.")
        committed = add("I’ll label the fixture.")
        add("I will not rotate the fixture.")
        add("I will rotate the fixture if it rains.")
        record = self.store.record(self.meeting)
        self.assertEqual(record["notes"], [{"kind": "decision", "text": "Use the square fixture.",
                                            "source_ids": [picked]}])
        self.assertEqual(record["summary"][0]["source_ids"], [picked])
        self.assertEqual([(a["owner"], a["source_ids"]) for a in record["action_items"]],
                         [(None, [unassigned]), ("Lee", [named]), ("rtc-fixture", [committed])])
        self.assertNotIn(proposed, [s for a in record["action_items"] for s in a["source_ids"]])

    def test_owner_route_checks_auth_before_reading_either_format(self):
        import json
        from meetings.notes.web import meeting_response

        class NoRead:
            def record(self, _):
                raise AssertionError("unauthorized request read the store")

        for fmt in ("html", "json"):
            for authorize in (None, lambda: False, lambda: "owner"):
                code, headers, body = meeting_response(NoRead(), self.meeting, authorize=authorize, format=fmt)
                self.assertEqual(code, 404)
                self.assertNotIn(self.meeting.encode(), body)
                self.assertIn("no-store", headers["Cache-Control"])

        self.store.append(self.meeting, speaker="<tag>", text="Action: <script>alert(1)</script>",
                          start_ms=3000, end_ms=4000)
        for fmt in ("html", "json"):
            code, headers, body = meeting_response(self.store, self.meeting, authorize=lambda: True, format=fmt)
            self.assertEqual(code, 200)
            self.assertIn("no-store", headers["Cache-Control"])
            self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
            if fmt == "html":
                self.assertIn(b"&lt;script&gt;", body)
                self.assertNotIn(b"<script>", body)
                self.assertIn(b'href="#segment-1"', body)
                self.assertIn(b'id="segment-1"', body)
                self.assertIn(b"Unassigned", body)
            else:
                self.assertEqual(json.loads(body)["transcript"][0]["speaker"], "<tag>")
        self.assertEqual(meeting_response(self.store, "../bad", authorize=lambda: True)[0], 404)

    def test_hermes_recall_returns_links_but_no_meeting_content(self):
        import importlib.util
        import json
        import sys

        # Load the package as a standalone plugin, without its meetings parent.
        path = Path(__file__).parent / "notes" / "__init__.py"
        spec = importlib.util.spec_from_file_location("fixture_meetings_notes_plugin", path)
        assert spec is not None and spec.loader is not None
        plugin = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = plugin
        self.addCleanup(sys.modules.pop, spec.name, None)
        spec.loader.exec_module(plugin)

        handlers, checks = {}, {}

        class Context:
            def get_config(_, key, default=None):
                return {"state_dir": str(self.root), "owner_only": True}.get(key, default)

            def register_tool(_, name, handler, check_fn, **kwargs):
                handlers[name] = handler
                checks[name] = check_fn

        plugin.register(Context())
        self.assertEqual(set(handlers), {"meetings_notes", "meetings_recall"})
        self.assertTrue(all(check() for check in checks.values()))
        self.store.append(self.meeting, speaker="private-speaker", text="Action: Purple% fixture",
                          start_ms=0, end_ms=10)
        other = self.store.create()
        self.store.append(other, speaker="public-fixture", text="PurpleX fixture", start_ms=0, end_ms=10)
        result = handlers["meetings_recall"]({"query": "purple%"})
        self.assertEqual([r["id"] for r in json.loads(result)["meetings"]], [self.meeting])
        for secret in ("private-speaker", "Purple% fixture", str(self.root)):
            self.assertNotIn(secret, result)
        opened = json.loads(handlers["meetings_notes"]({"meeting_id": self.meeting}))
        self.assertEqual(opened["meeting"]["page"], f"/owner/meetings/{self.meeting}")
        self.assertNotIn("transcript", opened["meeting"])

        class DefaultContext(Context):
            def get_config(_, key, default=None):
                return default

        handlers.clear()
        plugin.register(DefaultContext())
        self.assertFalse(any(check() for check in checks.values()))
        self.assertFalse(json.loads(handlers["meetings_recall"]({}, owner=True))["ok"])
