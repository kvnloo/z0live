import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import rolling_restart


@unittest.skipUnless(sys.platform == "darwin", "macOS release uses BSD mv")
class MacOSReleaseLinksTest(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.home = Path(temp)
        self.repo = self.home / "repo"
        deploy = self.repo / "deploy/macos"
        deploy.mkdir(parents=True)
        adapter = self.repo / "voice-adapter"
        adapter.mkdir()
        source = Path(__file__).resolve().parent
        shutil.copy(source / "voice_slots.py", adapter)
        self.script = deploy / "release.sh"
        shutil.copy(source.parent / "deploy/macos/release.sh", self.script)
        self.restart = deploy / "rolling-restart.sh"
        self.restart.write_text("#!/bin/bash\nexit 0\n")
        self.restart.chmod(0o755)
        self.env = {**os.environ, "HOME": temp}
        git = ["git", "-C", str(self.repo)]
        subprocess.run([*git, "init", "-q"], check=True, env=self.env)
        subprocess.run(
            [*git, "-c", "user.name=Release Test", "-c", "user.email=test@example.com",
             "commit", "-qm", "Fixture", "--allow-empty"],
            check=True, env=self.env,
        )
        subprocess.run([*git, "update-ref", "refs/remotes/origin/main", "HEAD"], check=True, env=self.env)
        sha = subprocess.check_output([*git, "rev-parse", "--short", "HEAD"], text=True).strip()
        base = self.home / ".local/share/z0live"
        self.release = base / "releases" / sha
        self.old = base / "releases/old"
        self.old.mkdir(parents=True)
        python = self.release / "voice-adapter/.venv/bin/python"
        python.parent.mkdir(parents=True)
        # A launcher, not a symlink: a --copies venv python finds its stdlib only through its own pyvenv.cfg.
        python.write_text(f"#!/bin/sh\nexec {shlex.quote(sys.executable)} \"$@\"\n")
        python.chmod(0o755)
        self.release.chmod(0o555)
        self.addCleanup(self.release.chmod, 0o755)
        slots = base / "voice-slots"
        slots.mkdir()
        self.slots = slots
        (slots / "route.json").write_text('{"active": 9168, "phase": "steady"}')
        self.active = slots / "release-9168"
        self.active.symlink_to(self.release)

    def test_builds_read_only_archive(self):
        git = ["git", "-C", str(self.repo)]
        adapter = self.repo / "voice-adapter"
        (adapter / "requirements.lock").touch()
        source_python = adapter / ".venv/bin/python3"
        source_python.parent.mkdir(parents=True)
        source_python.symlink_to(sys.executable)
        subprocess.run([*git, "add", "voice-adapter/voice_slots.py", "voice-adapter/requirements.lock"], check=True)
        subprocess.run([*git, "-c", "user.name=Release Test", "-c", "user.email=test@example.com",
                        "commit", "-qm", "Track release inputs"], check=True)
        sha = subprocess.check_output([*git, "rev-parse", "--short", "HEAD"], text=True).strip()
        subprocess.run([*git, "update-ref", "refs/remotes/origin/main", "HEAD"], check=True)
        self.active.unlink()
        target = self.release.with_name(sha)
        self.active.symlink_to(self.old)
        old_adapter = self.old / "voice-adapter"
        old_adapter.mkdir()
        (old_adapter / "latency_gate.py").write_text('''
import json
from pathlib import Path
import sys

args = sys.argv[1:]
if "--help" in args:
    print("--axes speech_end_to_audio_p95_s")
else:
    def get(flag):
        return args[args.index(flag) + 1]
    Path(get("--receipt")).write_text(json.dumps({
        "verdict": "pass", "candidate_release": get("--candidate-rev"),
        "base_release": get("--base-rev"), "login": get("--login"),
    }))
''')
        self.restart.write_text('#!/bin/bash\n/bin/ln -sfn "$1" '
                                '"$HOME/.local/share/z0live/voice-slots/release-9168"\n')
        committed = (adapter / "voice_slots.py").read_bytes()
        (adapter / "voice_slots.py").write_bytes(committed + b"\n# Uncommitted edit\n")

        try:
            result = self.run_release()
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(self.active.readlink(), target)
            self.assertFalse((target / ".git").exists())
            self.assertEqual((target / "voice-adapter/voice_slots.py").read_bytes(), committed)
            self.assertFalse(any(p.stat().st_mode & 0o222 for p in [target, *target.rglob("*")]
                                 if not p.is_symlink()))
            escapes = [str(p.relative_to(target)) for p in target.rglob("*")
                       if p.is_symlink() and not p.resolve().is_relative_to(target.resolve())]
            self.assertEqual(escapes, [], "release symlinks must stay inside the export")
            receipts = self.slots.parent / "latency/receipts" / sha
            for login in ("stub", "real"):
                name = f".latency-gate-{login}.json"
                self.assertFalse(os.path.lexists(target / name))
                self.assertEqual(json.loads((receipts / name).read_text())["login"], login)
            self.assertEqual(self.run_release().returncode, 0)

            # Exercise the roller CLI against the same live base as the fixture gate, without launchd.
            self.active.unlink()
            self.active.symlink_to(self.old)
            real = receipts / ".latency-gate-real.json"
            passing = real.read_text()
            with patch.object(sys, "argv", ["rolling_restart.py", "roll", str(self.slots), str(target)]), \
                 patch.dict(os.environ, {"Z0LIVE_LATENCY_ROLLBACK": ""}), \
                 patch.object(rolling_restart, "roll") as roll:
                real.unlink()
                with self.assertRaisesRegex(RuntimeError, "no latency gate receipt"):
                    rolling_restart.main()
                real.write_text(json.dumps({**json.loads(passing), "verdict": "fail"}))
                with self.assertRaisesRegex(RuntimeError, r"failed the latency gate \(real\)"):
                    rolling_restart.main()
                roll.assert_not_called()
                real.write_text(passing)
                rolling_restart.main()
                roll.assert_called_once()
        finally:
            # TemporaryDirectory cleanup must be able to remove the frozen tree.
            if target.exists():
                for p in [target, *target.rglob("*")]:
                    if not p.is_symlink():
                        p.chmod(p.stat().st_mode | 0o200)

    def profile_link(self, profile, target):
        link = self.home / ".hermes/profiles" / profile / "plugins/z0live"
        link.parent.mkdir(parents=True)
        if target is None:
            link.mkdir()
        else:
            link.symlink_to(target)
        return link

    def run_release(self):
        return subprocess.run([str(self.script)], env=self.env, capture_output=True, text=True)

    def test_repoints_release_links_and_preserves_other_paths(self):
        first = self.profile_link("first", self.old)
        second = self.profile_link("second profile", "../../../../.local/share/z0live/releases/pruned")
        external = self.profile_link("external", self.old.parent.with_name("releases-other") / "old")
        directory = self.profile_link("directory", None)
        result = self.run_release()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(first.readlink(), self.release)
        self.assertEqual(second.readlink(), self.release)
        self.assertIn(f"Repointed {first}", result.stdout)
        self.assertIn(f"Repointed {second}", result.stdout)
        self.assertTrue(external.is_symlink())
        self.assertEqual(external.readlink(), self.old.parent.with_name("releases-other") / "old")
        self.assertTrue(directory.is_dir())
        self.assertFalse(directory.is_symlink())
        self.assertNotIn("Repointed", self.run_release().stdout)

    def test_failed_roll_or_drain_only_does_not_move_links(self):
        link = self.profile_link("first", self.old)
        self.active.unlink()
        self.active.symlink_to(self.old)
        self.assertNotEqual(self.run_release().returncode, 0)
        self.assertEqual(link.readlink(), self.old)
        self.active.unlink()
        self.active.symlink_to(self.release)
        self.restart.write_text("#!/bin/bash\nexit 1\n")
        self.assertNotEqual(self.run_release().returncode, 0)
        self.assertEqual(link.readlink(), self.old)

    def test_leaves_legacy_release_intact(self):
        self.release.chmod(0o755)
        git_file = self.release / ".git"
        git_file.write_text("gitdir: /legacy/worktree\n")
        result = self.run_release()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("leaving it untouched", result.stderr)
        self.assertEqual(git_file.read_text(), "gitdir: /legacy/worktree\n")
        self.assertEqual(self.active.readlink(), self.release)

    def unpushed_commit(self):
        git = ["git", "-C", str(self.repo), "-c", "user.name=Release Test", "-c", "user.email=test@example.com"]
        (self.repo / "unmerged.txt").write_text("x\n")
        subprocess.run([*git, "add", "unmerged.txt"], check=True, env=self.env)
        subprocess.run([*git, "commit", "-qm", "Unmerged change"], check=True, env=self.env)
        return subprocess.check_output([*git, "rev-parse", "--short", "HEAD"], text=True).strip()

    def test_refuses_a_commit_whose_tree_is_not_on_live_or_main(self):
        """11-30 18:14: b931c94 went live from a branch with no PR. Only a first-parent live or main tree may roll."""
        link = self.profile_link("first", self.old)
        self.unpushed_commit()
        result = self.run_release()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("not a live or main commit", result.stderr)
        self.assertEqual(link.readlink(), self.old)

    def test_accepts_a_commit_pushed_only_to_live(self):
        """12-04: services run the bleeding-edge live branch; main stays the reviewed branch."""
        self.unpushed_commit()
        subprocess.run(["git", "-C", str(self.repo), "update-ref", "refs/remotes/origin/live", "HEAD"], check=True)
        self.assertNotIn("its tree is on no first-parent", self.run_release().stderr)
