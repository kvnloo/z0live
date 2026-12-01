"""mobile_live's partial-transcript TV prefilter never hides a press tv_intent.decide would make (t_844bd60f)."""
import json
import random
import unittest
from pathlib import Path

import mobile_live
import tv_intent
import tv_link

PHRASES = (
    "go to page one", "page two please", "um, page three", "next page", "the previous one", "go back to the last page",
    "show me the factory page", "open the stats tab", "go home", "take me home now", "flip to tab 4", "prior screen",
    "Go To PAGE ONE", "NEXT PAGE", "pull up the research view", "and then the next one", "head home",
    "show me the one that looks like a bar chart", "go back", "reopen the factory", "show me the research",
    "I was reading page two yesterday", "what's on the home page", "last one", "ok, view five",
)


def corpus():
    yield from PHRASES
    for p in sorted((Path(__file__).parent / "fixtures" / "takes").glob("take*.jsonl")):
        for raw in p.read_text().splitlines():
            row = json.loads(raw)
            item = (row.get("rx") or {}).get("item") or {}
            if isinstance(item.get("text"), str):
                yield item["text"]
    rng = random.Random(844)
    words = "go to the page tab screen view next previous prior last home back one two three show me open factory " \
            "stats research please now um and so the of a it".split()
    for _ in range(3000):
        yield " ".join(rng.choice(words) for _ in range(rng.randint(1, 8)))


class Prefilter(unittest.TestCase):
    def test_skipped_partials_never_press(self):
        screens = [tv_intent.Screen(view="home", catalog=tv_link.CATALOG),
                   tv_intent.Screen(view="home", catalog=tv_link.CATALOG,
                                    pages={"factory": ("bar chart",), "stats": ("numbers",)})]
        checked = skipped = 0
        for text in corpus():
            words = text.split()
            for i in range(1, len(words) + 1):  # every streaming prefix the adapter would see
                prefix = " ".join(words[:i])
                checked += 1
                if mobile_live._TV_PARTIAL_WORD.search(prefix):
                    continue
                skipped += 1
                for screen in screens:
                    self.assertIsNone(tv_intent.decide(prefix, screen, partial=True), prefix)
        self.assertGreater(skipped, 1000)
        self.assertGreater(checked, skipped)

    def test_commands_still_reach_decide(self):
        screen = tv_intent.Screen(view="home", catalog=tv_link.CATALOG)
        for text in ("go to page one", "next page", "go home", "show me the factory page"):
            self.assertIsNotNone(mobile_live._TV_PARTIAL_WORD.search(text))
            self.assertIsNotNone(tv_intent.decide(text, screen, partial=True), text)


if __name__ == "__main__":
    unittest.main()
