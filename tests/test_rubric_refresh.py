import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

REPO = Path(__file__).resolve().parents[1]


class RubricRefreshTest(unittest.TestCase):
    def test_release_exports_only_main_and_survives_publisher_removal(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory).resolve()
            origin = base / "origin"
            origin.mkdir()
            publisher = base / "publisher"
            home = base / "home"
            root = home / ".local/share/z0live"
            data = root / "rubric"
            data.mkdir(parents=True)
            env = {**os.environ, "HOME": str(home)}

            def git(repo, *args):
                subprocess.run(["git", "-C", str(repo), "-c", "user.name=Rubric test",
                                "-c", "user.email=rubric@example.test", *args], env=env, check=True,
                               capture_output=True, text=True)

            shutil.copytree(REPO / "rubric", origin / "rubric", ignore=shutil.ignore_patterns("__pycache__"))
            for name in ("INTEL-PROGRAM.md", "call_rubric.py", "complaint_rx.py", "judge_releases.py",
                         "snapshot.py", "ttfw_anchor_probe.py"):
                (data / name).write_text("local original")
            (data / "profile").write_text("fixture\n")
            (data / "release-judgments.jsonl").write_text("local ledger")
            git(origin, "init", "-b", "main")
            git(origin, "add", "rubric")
            git(origin, "commit", "-m", "publish initial rubric")
            git(base, "clone", str(origin), str(publisher))
            scripts = publisher / "deploy/macos"
            scripts.mkdir(parents=True)
            for name in ("release.sh", "refresh-rubric.py"):
                shutil.copy2(REPO / "deploy/macos" / name, scripts)
            (publisher / "rubric/INTEL-PROGRAM.md").write_text("not on main")

            def release(*args):
                return subprocess.check_output(["bash", str(scripts / "release.sh"), "--rubric-only", *args],
                                               env=env, text=True)

            release("--install-links")
            entry = data / "INTEL-PROGRAM.md"
            self.assertEqual(entry.readlink(), root / "src/rubric/INTEL-PROGRAM.md")
            self.assertEqual(entry.read_bytes(), (origin / "rubric/INTEL-PROGRAM.md").read_bytes())
            initial = entry.resolve()
            self.assertEqual(initial.stat().st_mode & 0o222, 0)
            release("--install-links")
            self.assertEqual(entry.resolve(), initial)
            (origin / "rubric/INTEL-PROGRAM.md").write_text("new main")
            git(origin, "commit", "-am", "update rubric on main")
            release()
            shutil.rmtree(publisher)
            self.assertEqual(entry.read_text(), "new main")
            self.assertTrue(initial.is_file())
            self.assertEqual((data / "release-judgments.jsonl").read_text(), "local ledger")
            self.assertEqual((data / "pre-durable-source/INTEL-PROGRAM.md").read_text(), "local original")
