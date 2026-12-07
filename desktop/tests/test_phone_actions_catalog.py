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

    def test_display_zero_never_agent_selectable(self):
        self.assertTrue(cat.validate("open_app", {"name": "Maps", "display": 0}))
        self.assertTrue(cat.validate("capture_screenshot_to_z0", {"display": 0}))
        self.assertTrue(cat.validate("open_app", {"name": "Maps", "display": True}))
        self.assertEqual(cat.validate("open_app", {"name": "Maps", "display": 2}), [])
        self.assertEqual(cat.validate("capture_screenshot_to_z0", {}), [])

    def test_drift_flags_display_minimum_zero(self):
        data = json.loads(FIXTURE.read_text())
        for tool in data["tools"]:
            if "display" in tool["parameters"]["properties"]:
                tool["parameters"]["properties"]["display"]["minimum"] = 0
        problems = cat.check_device_catalog(data)
        self.assertEqual(len([p for p in problems if "display minimum" in p]), 2, problems)


class FastRouteTest(unittest.TestCase):
    """PhoneRouter's zero-LLM path into the z0 Controls plane."""

    names = {t["name"] for t in json.loads(FIXTURE.read_text())["tools"]}

    def route(self, text, names=None):
        from z0live_desktop.delegation import PhoneRouter

        class NoLLM:
            def __call__(self, *a, **k):
                raise AssertionError("the LLM must not be called on the fast path")

        return PhoneRouter(store=None, small=NoLLM()).route("d-1", text, [{"name": n} for n in (names or self.names)])

    def test_obvious_commands_skip_the_llm(self):
        self.assertEqual(self.route("go home"), {"tool": "go_home", "arguments": {"foreground": True}})
        self.assertEqual(self.route("scroll down"), {"tool": "scroll", "arguments": {"direction": "down", "foreground": True}})
        self.assertEqual(self.route("open the settings app"),
                         {"tool": "open_app", "arguments": {"name": "settings", "foreground": True}})
        self.assertEqual(self.route("take a screenshot"), {"tool": "capture_screenshot_to_z0", "arguments": {}})

    def test_needs_declared_tool(self):
        from z0live_desktop.delegation import fast_route
        self.assertIsNone(fast_route("go home", {"phone_do"}))

    def test_ambiguous_desktop_phrasing_not_fast_routed(self):
        from z0live_desktop.delegation import fast_route
        # open_app matches the grammar, but nothing says "phone/app/screen": leave it to the agent.
        self.assertIsNone(fast_route("open the pull request", self.names))

    def test_fast_route_args_pass_validation(self):
        from z0live_desktop.delegation import fast_route
        for line in ("go back", "recent apps", "volume to 30", "brightness 40", "dnd on", "pause the music",
                     "sleep mode off", "read the screen", "list my notifications"):
            r = fast_route(line, self.names)
            self.assertIsNotNone(r, line)
            self.assertEqual(cat.validate(r["tool"], r["arguments"]), [], line)

    def test_tool_call_shape(self):
        tc = cat.match("volume to 5").as_tool_call()
        self.assertEqual(tc, {"name": "set_volume", "arguments": '{"level":5}'})


if __name__ == "__main__":
    unittest.main()
