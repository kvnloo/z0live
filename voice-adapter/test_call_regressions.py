"""Every real live call, replayed through today's adapter (fixtures/calls/INDEX.md: trace -> fixture -> test).

    cd voice-adapter && python -m pytest test_call_regressions.py        # or: python -m unittest test_call_regressions

Each fixture is one recorded call with every word scrambled (bench/take_fixture.py: transcripts stay off GitHub), so the
event order, the clock and the delegation costs are the call's and the words are made up. A call's test replays it
(replay.py, the real adapter on the recorded clock) and pins what the replay shows: no failure count (unanswered, duplicate
finals, repeats, lost, promised, unasked, fragments, held, finals into a reply) may grow past the ledger's (timing-sensitive ones by a small allowance, see TIMING), and the
request -> answer time may not slow past latency_gate's replay margin. Each call replays in a fresh process (a replay
leaves state in the adapter's modules, so counts depended on the calls replayed before). A fix that lowers a count is kept by
`python bench/take_fixture.py calls`, which rewrites the ledger.

The coverage test reads the real trace store (read-only) and fails when a real call has no fixture. It skips where the
store does not exist (CI); Z0LIVE_TRACE_STORE points it elsewhere.
"""
import json
import os
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("HERMES_VOICE_ENGINE", "gpt-live")  # never the owner's lanes config
import latency_gate  # noqa: E402
import importlib.util  # noqa: E402

# bench.py shadows the bench/ directory as a package: load the cutter by path.
_spec = importlib.util.spec_from_file_location("take_fixture", Path(__file__).resolve().parent / "bench" / "take_fixture.py")
take_fixture = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(take_fixture)

HERE = Path(__file__).resolve().parent
LEDGER = json.loads((take_fixture.CALLS / "ledger.json").read_text())
STORE = Path(os.environ.get("Z0LIVE_TRACE_STORE") or take_fixture.STORE)
# The one place a timing is compared: latency_gate's margin for a delegation's first answer.
ABS, REL = latency_gate.REPLAY_MARGINS["deleg_first_answer_s"]
# Counts that move with the replay's real-time scheduling (an answer cut off or not, a final landing inside a reply): on
# a loaded CI runner they run a few above the Studio's (lost 8 -> 9, finals into a reply 2 -> 3). They may grow by a
# quarter of the ledger's count or two, whichever is more. Every other count (duplicate finals, repeats, unanswered,
# unasked, fragments, finals per request) is exact: the same on every run.
TIMING = {"lost", "finals_mid_reply", "promised", "held"}


def allowed(key, base):
    return base + max(2, base // 4) if key in TIMING else base


def replay_of(fixture: Path) -> dict:
    return take_fixture.report_of(fixture)  # a fresh process per call: replays leave state in the adapter's modules


def size(value):
    return len(value) if isinstance(value, (list, dict)) else value


@patch("quiet_mode.enabled", lambda: False)  # as test_replay: the adapter's default behaviour, not the owner's opt-out
class CallRegressions(unittest.TestCase):
    def check_call(self, call, attempts=3):
        # Identical replays of one call differ by an answer cut off or two (the replay clock is not exact); a real
        # regression is over the ledger every time, so the test fails only if every attempt is.
        for attempt in range(attempts):
            try:
                return self.check_once(call)
            except AssertionError:
                if attempt == attempts - 1:
                    raise

    def check_once(self, call):
        result = replay_of(HERE / call["fixture"])
        base = call["baseline"]
        self.assertEqual(result["delegations"], base["delegations"], "the call's requests are not all replayed")
        for key in take_fixture.RATCHET:
            self.assertLessEqual(size(result[key]), allowed(key, base[key]),
                                 f"{call['trace']}: {key} grew from {base[key]} to {size(result[key])}: {result[key]}")
        own = sorted(result["own_answer_s"].values())
        if own:
            self.assertLessEqual(own[-1], base["own_answer_max_s"] * (1 + REL) + ABS,
                                 f"{call['trace']}: slowest own answer {own[-1]}s vs {base['own_answer_max_s']}s")
            self.assertLessEqual(own[len(own) // 2], base["own_answer_median_s"] * (1 + REL) + ABS)

    def test_the_ledger_lists_every_fixture_once(self):
        ids = [c["id"] for c in LEDGER["calls"]]
        self.assertEqual(len(ids), len(set(ids)))
        on_disk = {p.name for p in take_fixture.CALLS.glob("20*.jsonl.gz")}
        self.assertEqual(on_disk, {Path(c["fixture"]).name for c in LEDGER["calls"]})
        self.assertEqual(len(on_disk), len(LEDGER["calls"]))

    def test_no_fixture_carries_a_transcript(self):
        # Every word the floor never reads is made up; a string of words under a key the scrambler skips is a leak.
        for path in sorted(take_fixture.CALLS.glob("*.jsonl.gz")):
            self.assertEqual(take_fixture.leaks(take_fixture.read_rows(path)), [], path.name)

    def test_short_and_aborted_sessions_start_and_close(self):
        # 1,594 of the store's traces are under 50 events: opened and closed with little or nothing said. One fixture
        # per shape (provider spoke or not, Hermes asked or not); each replays through startup and close.
        self.assertTrue(LEDGER["short_sessions"])
        for shape, entry in LEDGER["short_sessions"].items():
            with self.subTest(shape=shape):
                result = replay_of(HERE / entry["fixture"])
                self.assertEqual(result["unanswered"], [])
                self.assertEqual(result["duplicate_finals"], {})

    @unittest.skipUnless(STORE.is_dir(), f"no trace store at {STORE}")
    def test_every_real_call_in_the_trace_store_has_a_fixture(self):
        before = {p: p.stat().st_mtime_ns for p in STORE.glob("*/*.jsonl")}
        self.assertEqual(take_fixture.check(STORE), [])
        self.assertEqual(before, {p: p.stat().st_mtime_ns for p in STORE.glob("*/*.jsonl")}, "the store was written")

    def test_a_new_real_call_without_a_fixture_is_flagged(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp) / "store"
            day = store / "2026-12-31"
            day.mkdir(parents=True)
            known = LEDGER["calls"][0]["trace"]
            (store / Path(known).parent).mkdir(exist_ok=True)
            (store / known).write_text("".join(json.dumps({"ev": "x", "i": i}) + "\n" for i in range(60)))
            (day / "000000-hermes-subscription-new.jsonl").write_text(
                "".join(json.dumps({"ev": "x", "i": i}) + "\n" for i in range(60)))
            problems = take_fixture.check(store)
            self.assertEqual(sum("without a fixture" in p for p in problems), 1, problems)
            self.assertIn("2026-12-31/000000", "".join(problems))


for _call in LEDGER["calls"]:
    setattr(CallRegressions, "test_call_" + _call["id"].replace("-", "_"),
            lambda self, call=_call: self.check_call(call))


if __name__ == "__main__":
    unittest.main()
