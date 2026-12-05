"""HOST_MAX (Hermes runs one call may have going on the host path) reads Z0LIVE_HOST_MAX: default 3, clamped to 1..12,
junk falls back to 3."""
import unittest

from call_limits import host_max


class HostMax(unittest.TestCase):
    def test_default_is_three(self):
        self.assertEqual(host_max({}), 3)

    def test_valid_values_are_used(self):
        self.assertEqual(host_max({"Z0LIVE_HOST_MAX": "1"}), 1)
        self.assertEqual(host_max({"Z0LIVE_HOST_MAX": "5"}), 5)
        self.assertEqual(host_max({"Z0LIVE_HOST_MAX": "12"}), 12)
        self.assertEqual(host_max({"Z0LIVE_HOST_MAX": " 7 "}), 7)

    def test_out_of_range_values_are_clamped_to_one_through_twelve(self):
        self.assertEqual(host_max({"Z0LIVE_HOST_MAX": "0"}), 1)
        self.assertEqual(host_max({"Z0LIVE_HOST_MAX": "-4"}), 1)
        self.assertEqual(host_max({"Z0LIVE_HOST_MAX": "13"}), 12)
        self.assertEqual(host_max({"Z0LIVE_HOST_MAX": "999"}), 12)

    def test_invalid_values_fall_back_to_three(self):
        for junk in ("", "lots", "2.5", "3x", "  "):
            with self.subTest(junk=junk):
                self.assertEqual(host_max({"Z0LIVE_HOST_MAX": junk}), 3)


if __name__ == "__main__":
    unittest.main()
