"""Password-gate audit: fake /etc/pam.d trees and fake command output; nothing touches the real Mac."""
import os
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from z0live_desktop import password_gates as pg

STOCK_SUDO = """# sudo: auth account password session
auth       include        sudo_local
auth       sufficient     pam_smartcard.so
auth       required       pam_opendirectory.so
"""
TEMPLATE = """# sudo_local: local config file which survives system update and is included for sudo
# uncomment following line to enable Touch ID for sudo
#auth       sufficient     pam_tid.so
"""


def fake(enrolled=1):
    outputs = {
        ("bioutil", "-r"): "User Touch ID configuration:\n\tEffective biometrics for unlock: 1\n",
        ("bioutil", "-c"): f"User 501:\t{enrolled} biometric template(s)\n",
        ("security", "list-keychains"): '    "/Users/x/Library/Keychains/login.keychain-db"\n',
    }
    return lambda *argv, **_: outputs[argv[:2]]


class PasswordGateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR"))
        self.addCleanup(self.tmp.cleanup)
        self.pam = Path(self.tmp.name)
        (self.pam / "sudo").write_text(STOCK_SUDO)

    def test_stock_mac_has_no_touchid_sudo_and_gets_one_batched_fix(self):
        report = pg.audit(self.pam, fake(enrolled=0))
        self.assertFalse(report["ok"])
        self.assertFalse(report["touchid_sudo"]["pam_tid_enabled"])
        self.assertEqual(report["keychains"], ["login.keychain-db"])
        whats = [b["what"] for b in report["kevin_batch"]]
        self.assertTrue(whats[0].startswith("Touch ID for sudo"))
        self.assertIn("No Touch ID fingerprint", whats[1])
        self.assertTrue(all(b["undo"] for b in report["kevin_batch"]))

    def test_commented_template_is_not_enabled(self):
        (self.pam / "sudo_local").write_text(TEMPLATE)
        self.assertFalse(pg.touchid_sudo(self.pam)["pam_tid_enabled"])

    def test_enabled_sudo_local_passes_and_suggests_tmux_reattach(self):
        (self.pam / "sudo_local").write_text(TEMPLATE.replace("#auth", "auth"))
        report = pg.audit(self.pam, fake(enrolled=2))
        self.assertTrue(report["ok"])
        self.assertEqual([b["what"].split(" (")[0] for b in report["kevin_batch"]], ["Touch ID inside tmux/screen"])

    def test_only_ui_free_commands_may_run(self):
        for argv in (("security", "find-generic-password"), ("security", "unlock-keychain"), ("bioutil", "-p")):
            with self.subTest(argv=argv), self.assertRaises(ValueError):
                pg._run(*argv)


if __name__ == "__main__":
    unittest.main()
