"""Call rubric diagnostics: deflections (an offer to hand off, left hanging) and named spoken feedback."""
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest

REPO = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("call_rubric", REPO / "rubric" / "call_rubric.py")
rubric = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rubric)


def turn(wall, role, text):
    return {"t": wall - 1000, "wall": wall, "ev": "rx", "type": "turn.done",
            "event": {"turn": {"role": role, "transcript": text}}}


class CallRubricSignals(unittest.TestCase):
    def score(self, rows):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "2026-12-05" / "120000-call.jsonl"
            path.parent.mkdir()
            head = [{"t": 0, "wall": 1000, "ev": "call.created", "profile": "fixture"},
                    {"t": 0, "wall": 1000, "ev": "call.start"}]
            path.write_text("".join(json.dumps(r) + "\n" for r in head + rows))
            return rubric.score_call(str(path))

    def test_an_offer_left_hanging_is_a_deflection(self):
        call = self.score([turn(1010, "user", "what's blocking the release"),
                           turn(1012, "assistant", "I'm not sure. Want me to have Hermes check that?"),
                           turn(1030, "user", "is CI green"),
                           turn(1032, "assistant", "I don't have access to CI from here.")])
        self.assertEqual(call["deflections"], 2)

    def test_an_offer_followed_by_a_delegation_is_not_a_deflection(self):
        call = self.score([turn(1010, "user", "what's blocking the release"),
                           turn(1012, "assistant", "Want me to have Hermes check that?"),
                           {"t": 20, "wall": 1020, "ev": "delegation.start", "did": "d1"}])
        self.assertEqual(call["deflections"], 0)

    def test_a_question_back_or_a_handoff_is_not_a_deflection(self):
        call = self.score([turn(1010, "user", "rename it"),
                           turn(1012, "assistant", "Which file do you mean, the plan or the notes?"),
                           turn(1020, "user", "the plan"),
                           turn(1022, "assistant", "On it, Hermes is renaming the plan now."),
                           {"t": 23, "wall": 1023, "ev": "delegation.start", "did": "d1"}])
        self.assertEqual(call["deflections"], 0)

    def test_feedback_reactions_are_counted_and_aggregated(self):
        rows = [turn(1010 + i, "user", "x") for i in range(4)]
        rows += [{"t": 20, "wall": 1020, "ev": "user.reaction", "turn_id": 1, "feedback": "slow"},
                 {"t": 21, "wall": 1021, "ev": "user.reaction", "turn_id": 2, "feedback": None},
                 {"t": 22, "wall": 1022, "ev": "user.reaction", "turn_id": 3, "feedback": "cut_off"}]
        call = self.score(rows)
        self.assertEqual(call["react_feedback"], 2)
        agg = rubric.aggregate([call])
        self.assertEqual(agg["feedback_flags_per_100_turns"], 50.0)
        self.assertEqual(agg["deflections_per_100_turns"], 0.0)

    def test_new_diagnostics_are_not_release_gates(self):
        gated = {metric for metric, _, _ in rubric.TARGETS}
        self.assertFalse({"feedback_flags_per_100_turns", "deflections_per_100_turns"} & gated)


if __name__ == "__main__":
    unittest.main()
