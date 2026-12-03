import unittest

import lane_count as C
import lane_layout as L


class LaneCount(unittest.TestCase):
    def test_explicit_25(self):
        d = C.decide("use 25 lanes on this", "research")
        self.assertEqual((d["workers"], d["source"], d["capped"]), (25, "kevin", False))
        self.assertTrue(all(v <= L.CAP_TIER for v in d["answer"].values()))

    def test_over_cap_trims_to_30(self):
        d = C.decide("spin up fifty agents", "research")
        self.assertEqual((d["workers"], d["capped"]), (30, True))
        self.assertEqual(sum(C.decide("100 lanes")["answer"].values()), 18)

    def test_words(self):
        self.assertEqual(C.named_count("twenty five lanes"), 25)
        self.assertEqual(C.named_count("three agents please"), 3)
        self.assertEqual(C.named_count("no lanes"), 0)
        self.assertIsNone(C.named_count("how is android going"))

    def test_none_defaults(self):
        self.assertEqual(C.decide("hi", "chat")["workers"], 0)
        self.assertEqual(C.decide("android and glide", "status", 2)["workers"], 2)
        self.assertEqual(C.decide("x", "status", 9)["workers"], 4)
        self.assertEqual(C.decide("make it", "build", 3)["workers"], 4)
        self.assertEqual(C.decide("make it", "build", 1)["workers"], 1)

    def test_answer_split_caps(self):
        self.assertEqual(C.answer_split(7), {"fast": 3, "medium": 2, "slow": 2})
        self.assertEqual(C.answer_split(99), {"fast": 6, "medium": 6, "slow": 6})


if __name__ == "__main__":
    unittest.main()
