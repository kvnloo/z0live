import importlib.machinery
import importlib.util
import json
import os
import subprocess
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


def _load(path, name):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


md = _load(ROOT / "voice-adapter/meal_draft.py", "meal_draft")
with tempfile.TemporaryDirectory() as _cfg, patch.dict(os.environ, {
        "PHONE_ADB_IP": "192.0.2.2", "PHONE_ADB_SERIAL": "TESTSERIAL1", "XDG_CONFIG_HOME": _cfg}):
    pa = _load(ROOT / "bin/phone-adb", "phone_adb_meal")

GOOD = f"{md.INBOX}/20261205T120000-ab12.json"


class MealDraftTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name)
        patcher = patch.dict(os.environ, {"XDG_STATE_HOME": tmp.name})
        patcher.start()
        self.addCleanup(patcher.stop)

    def ok(self, code=0):
        return lambda *a, **k: subprocess.CompletedProcess(a, code, "", "")

    def test_draft_is_words_only_and_never_logged(self):
        now = datetime(2026, 12, 5, 12, 0, 0, tzinfo=timezone.utc)
        d = md.make_draft("  two eggs, toast with butter ", "Lunch", now=now)
        self.assertEqual((d["v"], d["status"], d["source"], d["meal"]), (1, "draft", "z0live", "lunch"))
        self.assertEqual(d["text"], "two eggs, toast with butter")
        self.assertRegex(d["id"], r"^20261205T120000-[0-9a-f]{4}$")
        self.assertFalse({"kcal", "energy", "calories"} & set(d))
        self.assertNotIn("meal", md.make_draft("rice"))

    def test_refuses_empty_long_secret_and_bad_meal(self):
        for text, meal in [("", ""), ("  ", ""), ("x" * 2001, ""), ("rice sk-" + "a" * 20, ""), ("rice", "brunch")]:
            with self.subTest(text=text[:12], meal=meal):
                out = md.log_meal(text, meal, run=self.ok())
                self.assertFalse(out["ok"])
        self.assertEqual(list(self.state.rglob("*.json")), [])

    def test_delivered_draft_leaves_the_outbox(self):
        calls = []

        def run(cmd, **kw):
            calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, "", "")
        out = md.log_meal("two eggs", "lunch", run=run)
        self.assertTrue(out["ok"] and out["delivered"])
        self.assertEqual(calls[0][2:4], ["exec", "push"])
        self.assertTrue(calls[0][-1].startswith(md.INBOX + "/") and calls[0][-1].endswith(".json"))
        self.assertEqual(list(md.outbox_dir().glob("*.json")), [])

    def test_unreachable_phone_keeps_the_draft_and_flush_resends_it(self):
        out = md.log_meal("two eggs", run=self.ok(1))
        self.assertTrue(out["ok"])
        self.assertFalse(out["delivered"])
        self.assertIn("not reachable", out["say"])
        staged = list(md.outbox_dir().glob("*.json"))
        self.assertEqual(len(staged), 1)
        self.assertEqual(staged[0].stat().st_mode & 0o777, 0o600)
        self.assertEqual(json.loads(staged[0].read_text())["text"], "two eggs")
        self.assertEqual(md.flush(run=self.ok(1)), {"delivered": 0, "waiting": 1})
        self.assertEqual(md.flush(run=self.ok(0)), {"delivered": 1, "waiting": 0})
        self.assertEqual(list(md.outbox_dir().glob("*.json")), [])

    def test_phone_adb_push_is_limited_to_the_meal_inbox(self):
        self.assertIn("push", pa.DEVICE_COMMANDS)
        self.assertTrue(pa.MEAL_INBOX.fullmatch(GOOD))
        for dest in [f"{md.INBOX}/../x.json", f"{md.INBOX}/a/b.json", f"{md.INBOX}/x.apk",
                     "/sdcard/Download/x.json", "/data/local/tmp/x.json",
                     f"/sdcard/Android/data/com.evil.app/files/meal-inbox/x.json", f"{md.INBOX}/.json"]:
            with self.subTest(dest=dest):
                self.assertIsNone(pa.MEAL_INBOX.fullmatch(dest))

    def test_phone_adb_exec_rejects_other_pushes_before_adb(self):
        argv_ok = ["exec", "push", "/tmp/a.json", GOOD]
        for argv in (["exec", "push", "/tmp/a.json", "/sdcard/Download/a.json"],
                     ["exec", "push", "--sync", "/tmp/a.json", GOOD],
                     ["exec", "push", GOOD]):
            with self.subTest(argv=argv), \
                    patch.object(pa, "load", return_value={"port": 1}), patch.object(pa, "verify", return_value=True), \
                    patch.object(pa, "adb") as adb, patch("sys.argv", ["phone-adb", *argv]):
                with self.assertRaisesRegex(RuntimeError, "push is only allowed"):
                    pa.main()
                adb.assert_not_called()
        with patch.object(pa, "load", return_value={"port": 1}), patch.object(pa, "verify", return_value=True), \
                patch.object(pa, "target", return_value="t"), \
                patch.object(pa, "adb", return_value=subprocess.CompletedProcess([], 0)) as adb, \
                patch("sys.argv", ["phone-adb", *argv_ok]):
            self.assertEqual(pa.main(), 0)
            self.assertEqual(adb.call_args.args[:4], ("-s", "t", "push", "/tmp/a.json"))


if __name__ == "__main__":
    unittest.main()
