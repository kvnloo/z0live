"""scrub_speech: internal ids become plain names, the sentence stays a sentence, other prose is untouched.
Every id below is made up."""
import re
import unittest

from speech_scrub import NO_IDS, scrub_speech

ID = re.compile(r"t_[0-9a-f]{6,}|\bN\d{2,4}\b|#\d+|\b(?=[0-9a-f]*\d)[0-9a-f]{7,40}\b|\d{9,}")


class Cases(unittest.TestCase):
    def check(self, cases):
        for text, expected in cases:
            with self.subTest(text=text):
                got = scrub_speech(text)
                self.assertEqual(got, expected)
                self.assertEqual(scrub_speech(got), got, "scrubbing twice is scrubbing once")


class KanbanIds(Cases):
    def test_a_card_id_becomes_the_card(self):
        self.check([
            ("Card t_ab12cd34 is running.", "The card is running."),
            ("That is already running as card t_ab12cd34, so I won't start a second one.",
             "That is already running as a card, so I won't start a second one."),
            ("It's still running in card t_ab12cd34.", "It's still running in the card."),
            ("t_ab12cd34 is blocked on your sudo.", "The card is blocked on your sudo."),
            ("I created t_ab12cd34 for the PC bot.", "I created the card for the PC bot."),
            ("I sent it to t_ab12cd34.", "I sent it to the card."),
            ("The blocked card t_ab12cd34 needs a yes or no.", "The blocked card needs a yes or no."),
            ("Your kanban task t_ab12cd34 finished.", "Your kanban task finished."),
            ("Task id t_ab12cd34 finished.", "The task finished."),
            ("kanban t_ab12cd34's status is done", "The card's status is done"),
            ("New blocker for you: t_ab12cd34.", "New blocker for you: the card."),
        ])

    def test_an_aside_of_ids_goes_with_its_brackets(self):
        self.check([
            ("1 kanban card running (t_ab12cd34).", "1 kanban card running."),
            ("The install finished (card t_ab12cd34) and the phone restarted.",
             "The install finished and the phone restarted."),
            ("Done [t_ab12cd34, t_cd34ef56].", "Done."),
            ("(t_ab12cd34) is done.", "The card is done."),
        ])

    def test_a_list_of_ids_is_one_plural_and_a_titled_card_is_its_title(self):
        self.check([
            ("Cards t_ab12cd34, t_cd34ef56 and t_ef56ab78 are blocked.", "The cards are blocked."),
            ("t_ab12cd34 and t_cd34ef56 are blocked.", "The cards are blocked."),
            ("2 kanban cards blocked: t_ab12cd34 (drive handoff), t_cd34ef56 (guest install).",
             "2 kanban cards blocked: drive handoff, guest install."),
        ])


class OtherIds(Cases):
    def test_ask_ids(self):
        self.check([
            ("That is ask N731.", "That is the ask."),
            ("N731 is still open and N4022 closed.", "The ask is still open and the ask closed."),
            ("For N73, see the TV.", "For the ask, see the TV."),
        ])

    def test_pull_request_numbers_become_the_pr_without_a_doubled_noun(self):
        self.check([
            ("I merged #482.", "I merged the PR."),
            ("I merged PR #482.", "I merged the PR."),
            ("PR #482 merged.", "The PR merged."),
            ("PR#482 merged.", "The PR merged."),
            ("The fix is in the PR #482.", "The fix is in the PR."),
            ("The z0live PR #482 is green.", "The z0live PR is green."),
            ("Pull request #482 is green.", "The pull request is green."),
            ("PRs #482 and #483 merged.", "The PRs merged."),
            ("#482, #483 and #5 merged.", "The PRs merged."),
            ("Issue #7 is closed.", "The issue is closed."),
            ("Merged PR #482 is live.", "Merged PR is live."),
        ])

    def test_git_shas(self):
        self.check([
            ("Main is at 3fa9c1e.", "Main is at the commit."),
            ("Commit 3fa9c1e fixed it.", "The commit fixed it."),
            ("Worktree at baseline 3fa9c1e, clean.", "Worktree at the baseline, clean."),
            ("I pushed 3fa9c1e04b7d2a6c8e1f3fa9c1e04b7d2a6c8e1f to main.", "I pushed the commit to main."),
            ("The PR merged (3fa9c1e).", "The PR merged."),
            ("sha: 3fa9c1e", "The commit"),
            ("It landed in commit 1234567.", "It landed in the commit."),
        ])

    def test_run_and_session_ids(self):
        self.check([
            ("Run 918273645510 failed.", "The run failed."),
            ("The workflow run 918273645510 is green.", "The workflow run is green."),
            ("CI is at 918273645510.", "CI is at the run."),
            ("Session 20261128_161745_26a214 is waiting.", "The session is waiting."),
            ("It is in 0f8a2c4e-1b3d-4f5a-9c7e-2d4f6a8b0c1e.", "It is in the session."),
        ])

    def test_one_line_with_every_kind(self):
        line = "Card t_ab12cd34 is running for ask N731. The fix is in #482 at commit 3fa9c1e, run 918273645510."
        got = scrub_speech(line)
        self.assertEqual(got, "The card is running for the ask. The fix is in the PR at the commit, the run.")
        self.assertIsNone(ID.search(got))


class OrdinaryProse(Cases):
    def test_text_without_ids_comes_back_unchanged(self):
        for text in [
            "",
            "Dentist at 3pm, then the gym at 6.",
            "He defaced the facade a decade ago; the cafe added 2500000 seats.",   # hex letters, no digit
            "We are #1 in the  list ,  with 1,234,567,890 views and $1250000000 raised.",
            "Wear an N95 mask. The S25 has 12 GB and the build took 1234567 ms.",
            "Call +15551234567 or 555-123-4567 by 12:30 on 20261130.",
            "Pi is 3.141592653589 and the ratio is 0.123456789.",
            "It is 1920x1080 at 60 Hz, color #ff00aa, version 1.2.3-rc1.",
            "Paragraph one.\n\n  Paragraph two keeps   its spacing.",
        ]:
            with self.subTest(text=text):
                self.assertEqual(scrub_speech(text), text)

    def test_ids_inside_names_paths_and_links_stay_whole(self):
        for text in [
            "See https://example.test/pull/482#issuecomment-918273645510 for more.",
            "The file is 3fa9c1e.patch.",
        ]:
            with self.subTest(text=text):
                self.assertEqual(scrub_speech(text), text)

    def test_card_ids_in_names_paths_and_links_are_not_spoken(self):
        for text in ("The log is at /tmp/runs/t_ab12cd34/out.json.",
                     "A first-reply-t_ab12cd34 branch is pushed.",
                     "See https://example.test/cards/t_ab12cd34."):
            self.assertNotIn("t_ab12cd34", scrub_speech(text))
        self.assertEqual(scrub_speech("At commit deadbee."), "At the commit.")

    def test_the_words_around_an_id_are_kept_exactly(self):
        text = "First,  note the  spacing.\n\nThen t_ab12cd34 moved;  nothing else  changed."
        self.assertEqual(scrub_speech(text), "First,  note the  spacing.\n\nThen the card moved;  nothing else  changed.")

    def test_no_dangling_punctuation_or_empty_brackets(self):
        for text in ["Done (t_ab12cd34).", "Merged: #482 (3fa9c1e), then run 918273645510 — green.",
                     "Blocked: t_ab12cd34, t_cd34ef56.", "It is t_ab12cd34, N731, #482."]:
            with self.subTest(text=text):
                got = scrub_speech(text)
                self.assertIsNone(ID.search(got), got)
                self.assertIsNone(re.search(r"\(\s*\)|\[\s*\]|\s[,.;:!?]|[,;:]\s*[.,;:!?]|\b(\w+) \1\b", got), got)

    def test_not_a_string_is_no_words(self):
        self.assertEqual(scrub_speech(None), "")

    def test_the_prompt_line_names_no_real_id(self):
        self.assertIsNone(ID.search(NO_IDS))
        self.assertEqual(scrub_speech(NO_IDS), NO_IDS)



class KeepCommits(unittest.TestCase):
    """An ask for a commit, version, SHA or branch keeps the hashes it asked for; every other id still goes."""

    def test_commit_hashes_stay_when_asked_for(self):
        for text in ("The fix landed in commits aaa1111 and bbb2222.",
                     "main is at commit 3fa9c1e, two ahead of the release."):
            with self.subTest(text):
                self.assertEqual(scrub_speech(text, keep_commits=True), text)

    def test_a_kept_hash_is_said_in_its_short_form(self):
        self.assertEqual(scrub_speech("The deployed SHA is 0123abcd4567ef89.", keep_commits=True),
                         "The deployed SHA is 0123abc.")
        full = "c0ffee1" + "0" * 32 + "9"
        got = scrub_speech(f"main is at {full}, release at commit 1234567890abcdef.", keep_commits=True)
        self.assertEqual(got, "main is at c0ffee1, release at commit 1234567.")
        self.assertEqual(scrub_speech(got, keep_commits=True), got)

    def test_hashes_go_by_default_long_or_short(self):
        full = "c0ffee1" + "0" * 32 + "9"
        for text in (f"main is at {full}.", "main is at c0ffee1.", "The deployed SHA is 0123abcd4567ef89."):
            with self.subTest(text):
                got = scrub_speech(text)
                self.assertNotRegex(got, r"[0-9a-f]{7,}")

    def test_without_the_flag_hashes_are_still_named(self):
        self.assertEqual(scrub_speech("The fix landed in commits aaa1111 and bbb2222."),
                         "The fix landed in the commits.")
        self.assertEqual(scrub_speech("main is at commit 1234567."), "main is at the commit.")

    def test_other_ids_are_still_scrubbed(self):
        got = scrub_speech("Card t_ab12cd34 shipped commit aaa1111 in PR #482 for ask N731.", keep_commits=True)
        self.assertEqual(got, "The card shipped commit aaa1111 in the PR for the ask.")
        self.assertEqual(scrub_speech(got, keep_commits=True), got)

    def test_plain_prose_is_untouched(self):
        self.assertEqual(scrub_speech("Nothing to scrub here.", keep_commits=True), "Nothing to scrub here.")


if __name__ == "__main__":
    unittest.main()
