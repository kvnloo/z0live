"""Exercise the offline core release builder; never touch launchd or host data."""
import os
from pathlib import Path
import plistlib
import subprocess
import sys
import tempfile
import unittest

BUILDER = Path(__file__).resolve().parents[1] / 'deploy/macos/core-release.py'
LABEL = 'com.zer0.z0live.core'


class CoreRelease(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        self.git('init', '-q')
        for name in ('bin/z0live', 'desktop/z0live_desktop/core.py', 'voice-adapter/openai_login.py', 'deploy/macos/run.sh'):
            path = self.repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('committed\n')
        (self.repo / 'deploy/macos/run.sh').chmod(0o755)
        self.git('add', '.')
        self.git('-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid', 'commit', '-qm', 'fixture')
        self.sha = self.git('rev-parse', 'HEAD').strip()
        self.old = self.root / 'live.plist'
        self.new = self.root / 'candidate.plist'
        self.template = dict(Label=LABEL, ProgramArguments=['/old/run.sh', '../bin/z0live', 'serve'],
                             WorkingDirectory='/old/voice-adapter', KeepAlive=True,
                             EnvironmentVariables=dict(Z0LIVE_DATA='/existing/data', Z0LIVE_PORT='8791'))
        self.old.write_bytes(plistlib.dumps(self.template))
        self.releases = self.root / 'core releases'

    def git(self, *args):
        return subprocess.check_output(['git', *args], cwd=self.repo, text=True)

    def stage(self, *, revision='HEAD', profile='example'):
        return subprocess.run([sys.executable, str(BUILDER), revision, '--releases', str(self.releases),
                               '--from-plist', str(self.old), '--output-plist', str(self.new),
                               '--python', sys.executable, '--profile', profile],
                              cwd=self.repo, capture_output=True, text=True)

    def test_stages_committed_bytes_and_repoints_only_candidate_plist(self):
        (self.repo / 'bin/z0live').write_text('uncommitted\n')
        result = self.stage()
        self.assertEqual(result.returncode, 0, result.stderr)
        release = self.releases / self.sha
        self.assertEqual((release / 'bin/z0live').read_text(), 'committed\n')
        self.assertTrue(os.access(release / 'deploy/macos/run.sh', os.X_OK))
        self.assertEqual(plistlib.loads(self.old.read_bytes()), self.template)
        candidate = plistlib.loads(self.new.read_bytes())
        self.assertEqual(candidate['ProgramArguments'], [str(release / 'deploy/macos/run.sh'), '../bin/z0live', 'serve'])
        self.assertEqual(candidate['WorkingDirectory'], str(release / 'voice-adapter'))
        self.assertEqual(candidate['EnvironmentVariables']['Z0LIVE_DATA'], '/existing/data')
        self.assertEqual(candidate['EnvironmentVariables']['Z0LIVE_PORT'], '8791')
        self.assertEqual(candidate['EnvironmentVariables']['Z0LIVE_PRIMARY_HOST_PROFILE'], 'example')
        self.assertTrue(candidate['KeepAlive'])
        inode = release.stat().st_ino
        self.assertNotEqual(self.stage().returncode, 0)  # refuse to overwrite a candidate plist
        self.new.unlink()
        self.assertEqual(self.stage().returncode, 0)
        self.assertEqual(release.stat().st_ino, inode)

    def test_invalid_profile_and_unknown_commit_do_not_stage(self):
        for result in (self.stage(profile='default'), self.stage(revision='no-such-ref')):
            self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.new.exists())
        self.assertFalse(self.releases.exists())

    def test_refuses_non_core_template_or_unmarked_release(self):
        self.old.write_bytes(plistlib.dumps(dict(self.template, Label='other')))
        self.assertNotEqual(self.stage().returncode, 0)
        self.assertFalse(self.releases.exists())
        self.old.write_bytes(plistlib.dumps(self.template))
        (self.releases / self.sha).mkdir(parents=True)
        self.assertNotEqual(self.stage().returncode, 0)
        self.assertFalse(self.new.exists())
