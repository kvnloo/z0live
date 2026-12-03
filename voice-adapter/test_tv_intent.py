"""The spoken TV router: owner words -> one /api/tvact press, or None (the agent answers)."""
import unittest

from tv_intent import Screen, decide

CATALOG = ("home", "ephemeral", "factory", "taste", "ask", "product", "retro", "timeline", "artifact", "lineage",
           "research", "needs", "finding", "stats")
PAGES = {
    "home": ("Z0 LANES · HOME · WHAT YOUR AGENTS DID IN THE LAST 24 HOURS", "BUBBLE = ONE WORKSTREAM, BIGGER = MORE CHATS",
             "OSS factory", "35 chats · 3,393 tools"),
    "factory": ("CONTENT FACTORY", "VIDEOS IN THE QUEUE", "SCRIPT · EDIT · PUBLISH"),
    "stats": ("TOKENS PER DAY", "BAR CHART OF CALLS BY HOUR"),
    "needs": ("BLOCKED CARDS WAITING ON KEVIN",),
}
HOME = Screen(view="home", catalog=CATALOG,
              words=("1 HOME", "2 EPHEMERAL", "3 FACTORY", "0 LINEAGE", "OSS factory", "35 chats · 3,393 tools"),
              pages=PAGES)


def intent(text, screen=HOME, partial=False):
    return decide(text, screen, partial=partial)


def act(text, screen=HOME, partial=False):
    hit = intent(text, screen, partial)
    return hit.act if hit else None


class PageNumbers(unittest.TestCase):
    def test_kevins_page_one_goes_home(self):
        self.assertEqual(act("Cool, um, let's test voice control over the TV dashboard. Um, can you go to page one"),
                         "view:home")

    def test_each_number_is_its_numbered_tab(self):
        self.assertEqual(act("go to page two"), "view:ephemeral")
        self.assertEqual(act("tab three"), "view:factory")
        self.assertEqual(act("show me page 4"), "view:taste")
        self.assertEqual(act("open page number nine"), "view:artifact")
        self.assertEqual(act("page fourteen"), "view:stats")

    def test_every_number_word_is_its_tab(self):
        tabs = {"one": "home", "two": "ephemeral", "three": "factory", "four": "taste", "five": "ask",
                "six": "product", "seven": "retro", "eight": "timeline", "nine": "artifact", "ten": "lineage",
                "eleven": "research", "twelve": "needs", "thirteen": "finding", "fourteen": "stats"}
        for word, view in tabs.items():
            with self.subTest(word=word):
                self.assertEqual(act(f"go to page {word}"), "view:" + view)

    def test_digits_are_tabs_too(self):
        self.assertEqual(act("go to page 12"), "view:needs")

    def test_zero_and_ten_are_the_tenth_tab(self):
        self.assertEqual(act("go to page zero"), "view:lineage")
        self.assertEqual(act("go to page ten"), "view:lineage")
        self.assertEqual(act("page 0"), "view:lineage")

    def test_a_page_past_the_last_tab_is_not_a_command(self):
        self.assertIsNone(act("go to page fifteen"))
        self.assertIsNone(act("go to page 15"))

    def test_the_last_number_said_wins(self):
        self.assertEqual(act("go to page one, no, page three"), "view:factory")

    def test_the_last_command_said_wins_across_kinds(self):
        self.assertEqual(act("next page, no, go to page three"), "view:factory")
        self.assertEqual(act("go to page three, no, next page"), "next")

    def test_a_page_of_something_else_is_not_the_tv(self):
        self.assertIsNone(act("what does page one of the report say"))

    def test_receipt_names_the_page(self):
        self.assertEqual(intent("go to page three").say, "Factory.")


class Talk(unittest.TestCase):
    """Without a verb, a command must open its own clause: talk about pages is not a press."""

    def test_talk_about_a_page_is_not_a_command(self):
        for text in ("I was reading page two", "I'll read the next page", "I like the stats page",
                     "she wrote page one"):
            with self.subTest(text=text):
                self.assertIsNone(act(text))
                self.assertIsNone(act(text, partial=True))

    def test_a_verb_inside_someone_elses_clause_is_not_a_command(self):
        # live call 2026-11-30 21:04 (trace 0988afa8, t=2849.9): this pressed view:home mid-sentence
        kevin = ("we can have a seamless transition. Uh, cause right now this call is running through the Hermes "
                 "Gateway through the Android app, right? So when I go home")
        for text in (kevin, kevin + ", it should just switch", "when I go to page two it should load",
                     "if you switch to the stats page you'll see it", "after I open the factory",
                     "I think we should go home", "they take me home"):
            with self.subTest(text=text):
                self.assertIsNone(act(text))
                self.assertIsNone(act(text, partial=True))

    def test_asking_for_a_command_still_opens_it(self):
        self.assertEqual(act("let's go to page two"), "view:ephemeral")
        self.assertEqual(act("I want you to go to page two"), "view:ephemeral")
        self.assertEqual(act("go ahead and go home", partial=True), "view:home")
        self.assertEqual(act("would you open the factory"), "view:factory")
        self.assertEqual(act("right? So go home", partial=True), "view:home")

    def test_a_command_opening_its_clause_needs_no_verb(self):
        self.assertEqual(act("page two"), "view:ephemeral")
        self.assertEqual(act("um, page two", partial=True), "view:ephemeral")
        self.assertEqual(act("okay next page"), "next")
        self.assertEqual(act("that's fine. Stats page", partial=True), "view:stats")


class Only(unittest.TestCase):
    def test_a_bare_command_needs_no_agent(self):
        self.assertTrue(intent("go to page one").only)
        self.assertTrue(intent("go to page one please.").only)
        self.assertTrue(intent("can you go to page one on the TV").only)

    def test_more_words_after_the_command_still_reach_the_agent(self):
        hit = intent("go to page one and tell me what is there")
        self.assertEqual(hit.act, "view:home")
        self.assertFalse(hit.only)


class Steps(unittest.TestCase):
    def test_next_and_previous_page(self):
        self.assertEqual(act("next page"), "next")
        self.assertEqual(act("go to the next tab"), "next")
        self.assertEqual(act("previous page"), "prev")
        self.assertEqual(act("um, last page"), "prev")

    def test_step_receipts(self):
        self.assertEqual(intent("next page").say, "Next page.")
        self.assertEqual(intent("previous page").say, "Previous page.")
        self.assertTrue(intent("next page").only)

    def test_go_back_returns_to_the_page_before(self):
        self.assertEqual(act("go back"), "last")
        self.assertEqual(act("back"), "last")
        self.assertEqual(act("okay, go back"), "last")
        hit = intent("um go back please")
        self.assertEqual((hit.act, hit.say, hit.only), ("last", "Back.", True))

    def test_back_inside_a_sentence_is_not_a_command(self):
        self.assertIsNone(act("go back to what we were saying about the factory"))
        self.assertIsNone(act("I'll get back to you"))
        self.assertIsNone(act("I'll be right back"))

    def test_home(self):
        self.assertEqual(act("go home"), "view:home")
        self.assertEqual(act("take me home"), "view:home")
        self.assertEqual(act("home page"), "view:home")
        self.assertIsNone(act("go home", Screen(view="ask", catalog=("ask",))))


class ViewNames(unittest.TestCase):
    def test_open_a_page_by_its_name(self):
        self.assertEqual(act("open the factory"), "view:factory")
        self.assertEqual(act("show me the stats page"), "view:stats")
        self.assertEqual(act("switch to needs"), "view:needs")
        self.assertEqual(act("research tab"), "view:research")

    def test_the_final_words_by_default(self):
        self.assertEqual(decide("show me the research", HOME).act, "view:research")

    def test_a_name_inside_another_word_is_not_a_page(self):
        self.assertIsNone(act("the flask tab"))

    def test_a_name_inside_a_bigger_ask_is_not_a_command(self):
        self.assertIsNone(act("show me the research on mutation testing"))
        self.assertIsNone(act("what's the weather"))
        self.assertIsNone(act("ask pc to list the drive"))

    def test_only_names_the_tv_actually_has(self):
        self.assertIsNone(act("open the garage"))
        small = Screen(view="home", catalog=("home", "ask"))
        self.assertIsNone(act("open the factory", small))
        self.assertIsNone(act("go to page three", small))


class LooksLike(unittest.TestCase):
    def test_the_one_that_looks_like_matches_a_pages_words(self):
        self.assertEqual(act("the one that looks like a bar chart"), "view:stats")
        self.assertEqual(act("go to the one with the videos"), "view:factory")
        self.assertEqual(act("show me the one with all the bubbles"), "view:home")
        self.assertEqual(act("the page with the blocked cards"), "view:needs")

    def test_a_tab_label_on_screen_matches(self):
        self.assertEqual(act("the one that says lineage"), "view:lineage")

    def test_a_pages_own_name_outranks_its_word_on_another_page(self):
        # the real home page has an "OSS factory" bubble; "looks like a factory" still means the factory page
        self.assertEqual(act("the one that looks like a factory"), "view:factory")

    def test_plurals_and_short_words_match(self):
        self.assertEqual(act("the one with the bars"), "view:stats")
        self.assertEqual(act("the one with a bar"), "view:stats")

    def test_filler_words_never_decide_the_match(self):
        noisy = Screen(view="home", catalog=CATALOG, pages={"retro": ("THE ONE WITH ALL OF THAT",),
                                                            "stats": ("CHART",)})
        self.assertEqual(act("the one with all of the charts", noisy), "view:stats")

    def test_no_match_falls_through(self):
        self.assertIsNone(act("the one that looks like a giraffe"))

    def test_a_tie_is_not_a_guess(self):
        tie = Screen(view="home", catalog=CATALOG, pages={"stats": ("CHART",), "retro": ("CHART",)})
        self.assertIsNone(act("the one with the chart", tie))


class Partial(unittest.TestCase):
    """Streaming words: act only on a command the next word cannot change."""

    def test_page_numbers_act_mid_utterance(self):
        self.assertEqual(act("can you go to page one", partial=True), "view:home")
        self.assertEqual(act("next page", partial=True), "next")
        self.assertEqual(act("show me the stats page", partial=True), "view:stats")

    def test_loose_forms_wait_for_the_final(self):
        self.assertIsNone(act("show me the research", partial=True))  # "... on X" may follow
        self.assertIsNone(act("go back", partial=True))  # "... to what we said" may follow
        self.assertIsNone(act("the one that looks like a bar chart", partial=True))
        self.assertIsNone(act("go to page one and", partial=True))

    def test_unfinished_numbers_wait(self):
        self.assertIsNone(act("go to page", partial=True))


class Empty(unittest.TestCase):
    def test_nothing_said(self):
        self.assertIsNone(act(""))
        self.assertIsNone(act("   "))
        self.assertIsNone(act(None))


if __name__ == "__main__":
    unittest.main()
