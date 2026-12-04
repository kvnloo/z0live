"""How many Hermes runs one call may have going, how many may wait, and what happens to the waiting ones at hang-up."""
import unittest

from call_limits import handoffs, host_max, queue_max, side_max


class Caps(unittest.TestCase):
    def test_defaults_run_twelve_agents_beside_the_chat_and_queue_eight(self):
        # The owner, 12:56: "Just run them in parallel": 4 runs per call queued asks #20-#24 on the 12:32 call
        self.assertEqual(side_max({}), 12)
        self.assertEqual(queue_max({}), 8)

    def test_env_overrides(self):
        self.assertEqual(side_max({"Z0LIVE_SIDE_MAX": "20"}), 20)
        self.assertEqual(queue_max({"Z0LIVE_QUEUE_MAX": "2"}), 2)

    def test_zero_is_allowed_and_negatives_floor_at_zero(self):
        self.assertEqual(side_max({"Z0LIVE_SIDE_MAX": "0"}), 0)
        self.assertEqual(queue_max({"Z0LIVE_QUEUE_MAX": "-4"}), 0)
        self.assertEqual(side_max({"Z0LIVE_SIDE_MAX": "-1"}), 0)

    def test_junk_falls_back_to_the_default(self):
        self.assertEqual(side_max({"Z0LIVE_SIDE_MAX": "lots"}), 12)
        self.assertEqual(queue_max({"Z0LIVE_QUEUE_MAX": ""}), 8)
        self.assertEqual(side_max({"Z0LIVE_SIDE_MAX": " 5 "}), 5)

    def test_host_max_defaults_overrides_bounds_and_junk(self):
        self.assertEqual(host_max({}), 3)
        self.assertEqual(host_max({"Z0LIVE_HOST_MAX": "6"}), 6)
        self.assertEqual(host_max({"Z0LIVE_HOST_MAX": " 4 "}), 4)
        self.assertEqual(host_max({"Z0LIVE_HOST_MAX": "0"}), 1)
        self.assertEqual(host_max({"Z0LIVE_HOST_MAX": "-5"}), 1)
        self.assertEqual(host_max({"Z0LIVE_HOST_MAX": "12"}), 12)
        self.assertEqual(host_max({"Z0LIVE_HOST_MAX": "99"}), 12)
        self.assertEqual(host_max({"Z0LIVE_HOST_MAX": "lots"}), 3)
        self.assertEqual(host_max({"Z0LIVE_HOST_MAX": ""}), 3)


class HostMax(unittest.TestCase):
    def test_default_is_three(self):
        self.assertEqual(host_max({}), 3)

    def test_reads_its_own_env_var(self):
        self.assertEqual(host_max({"Z0LIVE_HOST_MAX": "5"}), 5)
        self.assertEqual(host_max({"Z0LIVE_SIDE_MAX": "5"}), 3)

    def test_clamped_to_one_through_twelve(self):
        self.assertEqual(host_max({"Z0LIVE_HOST_MAX": "0"}), 1)
        self.assertEqual(host_max({"Z0LIVE_HOST_MAX": "1"}), 1)
        self.assertEqual(host_max({"Z0LIVE_HOST_MAX": "2"}), 2)
        self.assertEqual(host_max({"Z0LIVE_HOST_MAX": "12"}), 12)
        self.assertEqual(host_max({"Z0LIVE_HOST_MAX": "13"}), 12)

    def test_junk_falls_back_to_three(self):
        self.assertEqual(host_max({"Z0LIVE_HOST_MAX": "many"}), 3)


class Handoffs(unittest.TestCase):
    def test_every_queued_ask_is_handed_on_in_line_order(self):
        requests = {"d21": "run them in parallel", "d22": "why fifteen minutes", "d23": "ephemeral spec"}
        self.assertEqual(handoffs(["d22", "d21", "d23"], requests),
                         [("d22", "why fifteen minutes"), ("d21", "run them in parallel"), ("d23", "ephemeral spec")])

    def test_an_ask_waiting_in_two_lines_is_handed_on_once(self):
        self.assertEqual(handoffs(["d1", "d1"], {"d1": "x"}), [("d1", "x")])

    def test_an_ask_with_no_words_is_not_handed_on(self):
        self.assertEqual(handoffs(["d1", "d2", "d3"], {"d1": "  ", "d3": "real ask"}), [("d3", "real ask")])

    def test_nothing_waiting(self):
        self.assertEqual(handoffs([], {"d1": "x"}), [])


if __name__ == "__main__":
    unittest.main()
