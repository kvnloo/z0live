"""The plugin's pre_llm_call hook tells only the bound chat, once per phase, that a voice call started/ended."""
import importlib.util
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("z0live_plugin_hook", ROOT / "__init__.py")
assert _spec is not None and _spec.loader is not None
z = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(z)
sys.path.insert(0, str(ROOT / "voice-adapter"))
import chat_notes  # noqa: E402


class HookTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        env = patch.dict(os.environ, {"Z0LIVE_CHAT_NOTES_DIR": str(self.base),
                                      "HERMES_HOME": str(self.base / "home" / "profiles" / "fixture-profile")})
        env.start()
        self.addCleanup(env.stop)
        self.hooks = {}
        z.register(self)

    def get_config(self, key, default=None):
        return str(ROOT) if key == "z0live_repo" else default

    def register_tool(self, name, **kw):
        pass

    def register_command(self, name, **kw):
        pass

    def register_hook(self, name, callback, **kw):
        self.hooks.setdefault(name, []).append(callback)

    def fire(self, sid, parent=""):
        (hook,) = self.hooks["pre_llm_call"]
        return hook(session_id=sid, task_id="t", turn_id="1", user_message="hi", conversation_history=[],
                    is_first_turn=False, model="fixture-chat-model", platform="tui", parent_session_id=parent,
                    sender_id="")

    def test_declared_and_registered(self):
        self.assertIn("pre_llm_call", self.hooks)
        self.assertIn("pre_llm_call", (ROOT / "plugin.yaml").read_text())

    def test_bound_chat_hears_the_start_once_and_others_never(self):
        chat_notes.call_started("fixture-profile", "gui1", "c1", "grok", base=self.base)
        self.assertIsNone(self.fire("other"))
        got = self.fire("gui1")
        self.assertIn("Voice call started", got["context"])
        self.assertIn("via Grok Voice", got["context"])
        self.assertIsNone(self.fire("gui1"))
        chat_notes.call_ended("fixture-profile", "gui1", "c1", summary="/x/c1.md", base=self.base)
        self.assertIn("Call summary: /x/c1.md", self.fire("gui1")["context"])

    def test_unrelated_turns_get_zero_bytes(self):
        """Re-enable gate: only the chat bound to a call hears a note, and only inside the call's own window."""
        chat_notes.call_started("fixture-profile", "voice1", "c1", "grok", base=self.base)
        for sid, parent in (("gui-other", ""), ("", ""), ("gui-other", "gui-parent"), ("voice10", "")):
            self.assertIsNone(self.fire(sid, parent), (sid, parent))
        chat_notes.call_ended("fixture-profile", "voice1", "c1", base=self.base)
        rec = chat_notes._read(chat_notes._path("fixture-profile", "voice1", base=self.base))
        later = rec["end"] + chat_notes.ENDED_STALE_S + 1  # hours after the call: an unrelated turn in that chat
        self.assertEqual(chat_notes.take("fixture-profile", "voice1", base=self.base, now=later), "")
        self.assertIn("Voice call started", chat_notes.take("fixture-profile", "voice1", base=self.base, now=rec["end"] + 5))

    def test_another_profile_never_hears_it(self):
        chat_notes.call_started("other-profile", "gui1", "c1", "gpt-live", base=self.base)
        self.assertIsNone(self.fire("gui1"))

    def test_a_broken_store_never_breaks_a_turn(self):
        (self.base / "fixture-profile").mkdir()
        (self.base / "fixture-profile" / "gui1.json").write_text("{not json")
        self.assertIsNone(self.fire("gui1"))
        self.assertIsNone(self.fire("../../etc/passwd"))


if __name__ == "__main__":
    unittest.main()
