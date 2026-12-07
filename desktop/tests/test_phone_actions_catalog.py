import json
import pathlib
import unittest

from z0live_desktop import phone_actions_catalog as cat

FIXTURE = pathlib.Path(__file__).parent / "fixtures" / "phone_schemas_v1.json"


class CatalogParity(unittest.TestCase):
    def test_matches_live_device_export(self):
        # Captured from RFCTA1RZAQY: content call --uri content://com.z0.phoneutils.control --method schemas
        self.assertEqual(cat.check_device_catalog(FIXTURE.read_text()), [])

    def test_drift_is_reported(self):
        data = json.loads(FIXTURE.read_text())
        data["tools"] = [t for t in data["tools"] if t["name"] != "set_volume"]
        self.assertIn("phone lacks set_volume", cat.check_device_catalog(data))

    def test_required_actions_present(self):
        for name in ("open_app switch_app go_home go_back recents split_screen ui_tree_summary tap_node scroll "
                     "voice_type_focused read_screen list_notifications reply_notification dismiss_notification "
                     "toggle_sleep_mode set_volume media_control set_brightness toggle_dnd clipboard_get_set "
                     "capture_screenshot_to_z0").split():
            self.assertIn(name, cat.ACTIONS)


class Match(unittest.TestCase):
    CASES = {
        "open spotify": ("open_app", {"name": "spotify", "foreground": True}),
        "go home": ("go_home", {"foreground": True}),
        "go back": ("go_back", {"foreground": True}),
        "show recent apps": ("recents", {"foreground": True}),
        "put chrome in split screen": ("split_screen", {"name": "chrome", "foreground": True}),
        "scroll down": ("scroll", {"direction": "down", "foreground": True}),
        "tap the send button": ("tap_node", {"query": "send", "foreground": True}),
        "type hello world": ("voice_type_focused", {"text": "hello world", "foreground": True}),
        "what's on my screen": ("read_screen", {}),
        "read my notifications": ("list_notifications", {}),
        "volume to 30%": ("set_volume", {"level": 30}),
        "alarm volume 50": ("set_volume", {"level": 50, "stream": "alarm"}),
        "brightness 70 percent": ("set_brightness", {"level": 70}),
        "do not disturb on": ("toggle_dnd", {"enabled": True}),
        "dnd off": ("toggle_dnd", {"enabled": False}),
        "sleep mode on": ("toggle_sleep_mode", {"enabled": True, "foreground": True}),
        "pause the music": ("media_control", {"action": "pause"}),
        "next song": ("media_control", {"action": "next"}),
        "previous track": ("media_control", {"action": "prev"}),
        "what's on my clipboard": ("clipboard_get_set", {"op": "get"}),
        "take a screenshot": ("capture_screenshot_to_z0", {}),
    }

    def test_cases(self):
        for line, (name, args) in self.CASES.items():
            with self.subTest(line=line):
                call = cat.match(line)
                self.assertIsNotNone(call, line)
                self.assertEqual((call.name, call.args), (name, args))
                self.assertEqual(cat.validate(call.name, call.args), [])

    def test_consequential_actions_confirm(self):
        self.assertTrue(cat.match("tap the send button").confirm)
        self.assertTrue(cat.match("type hello").confirm)
        self.assertFalse(cat.match("scroll down").confirm)

    def test_unvoiced_foreground_is_not_forced(self):
        self.assertNotIn("foreground", cat.match("go home", voiced=False).args)

    def test_no_match(self):
        for line in ("", "how is the weather", "x" * 700, "clear that notification"):
            self.assertIsNone(cat.match(line), line)

    def test_validate_rejects(self):
        self.assertIn("level must be 0-100", cat.validate("set_volume", {"level": 300}))
        self.assertIn("unexpected foreground", cat.validate("set_volume", {"level": 3, "foreground": True}))
        self.assertTrue(cat.validate("nope", {}))
        self.assertIn("missing text", cat.validate("reply_notification", {"key": "k"}))

    def test_tool_call_shape(self):
        tc = cat.match("volume to 5").as_tool_call()
        self.assertEqual(tc, {"name": "set_volume", "arguments": '{"level":5}'})


if __name__ == "__main__":
    unittest.main()
