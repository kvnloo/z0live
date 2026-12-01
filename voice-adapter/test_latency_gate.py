"""The latency gate: no release may make call start slower without a stated reason (11-29: c3c2036 spawned a Hermes
Python per call, call.start -> signaling.request 0.0 s -> 4.5-14.8 s, and CI, release.sh and the hill climb all let it
through). Numbers below are timings only; no call content."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import latency_gate as gate
import rolling_restart
from voice_slots import Route, Slots

HERE = Path(__file__).resolve().parent


def bench(release, **medians):
    return {"release": release, "login": "stub", "samples": {k: [v] * 4 for k, v in medians.items()}}


# Medians the stub bench measured on the real release dirs (b27b8b7 live before 09:35; c3c2036 the regression).
LIVE = bench("b27b8b7", start_to_signaling_s=0.0105, start_to_negotiated_s=0.021, status_s=0.0014, session_post_s=0.0244)
SLOW = bench("c3c2036", start_to_signaling_s=1.196, start_to_negotiated_s=1.207, status_s=1.19, session_post_s=1.21)
FIXED = bench("391d857", start_to_signaling_s=0.0105, start_to_negotiated_s=0.0205, status_s=0.0011, session_post_s=0.0248)


class CompareTests(unittest.TestCase):
    def test_spawn_per_call_regression_is_refused(self):
        result = gate.compare(LIVE, SLOW)
        self.assertEqual(result["verdict"], "fail")
        self.assertIn("start_to_signaling_s", result["regressed"])

    def test_the_fix_passes_against_the_slow_release_and_the_old_live_one(self):
        self.assertEqual(gate.compare(SLOW, FIXED)["verdict"], "pass")
        self.assertEqual(gate.compare(LIVE, FIXED)["verdict"], "pass")

    def test_noise_inside_the_margin_passes(self):
        noisy = bench("n", start_to_signaling_s=0.15, start_to_negotiated_s=0.2, status_s=0.2, session_post_s=0.25)
        self.assertEqual(gate.compare(LIVE, noisy)["verdict"], "pass")

    def test_a_stated_reason_allows_the_regression_and_is_recorded(self):
        text = "Merge pull request #1\n\nlatency-regression-ok: the new login is required by the provider\n"
        result = gate.compare(LIVE, SLOW, text)
        self.assertEqual(result["verdict"], "override")
        self.assertEqual(result["override"], "the new login is required by the provider")

    def test_an_empty_reason_or_a_mention_in_prose_is_not_an_override(self):
        for text in ("latency-regression-ok:\n", "we did not add latency-regression-ok: here because\n"):
            self.assertEqual(gate.compare(LIVE, SLOW, text)["verdict"], "fail", text)

    def test_a_candidate_that_cannot_be_measured_fails_closed(self):
        broken = bench("x", status_s=0.001)
        result = gate.compare(LIVE, broken)
        self.assertEqual(result["verdict"], "fail")
        self.assertIn("start_to_signaling_s", result["regressed"])


class CurrentTreeBench(unittest.TestCase):
    """Bench this tree's real mobile_live.py (stub provider, stub login costing 1 s like the Hermes import).
    Z0LIVE_LATENCY_TEST_RELEASE=<release dir> benches another tree: red on c3c2036/9352ebb, green on 391d857+."""

    def test_call_start_does_not_wait_for_the_login_helper(self):
        release = Path(os.environ.get("Z0LIVE_LATENCY_TEST_RELEASE") or HERE.parent)
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "bench.json"
            env = dict(os.environ, Z0LIVE_BENCH_LOGIN_COST="1.0")
            proc = subprocess.run([sys.executable, "-B", str(HERE / "latency_gate.py"), "bench", "--release",
                                   str(release), "--calls", "3", "--out", str(out)],
                                  env=env, capture_output=True, text=True, timeout=300)
            self.assertTrue(out.exists(), proc.stderr[-2000:])
            result = json.loads(out.read_text())
        self.assertEqual(result["errors"], [])
        m = result["medians"]
        # 1 s stub login: a release that logs in on the call path shows >= 1 s here; a cached login ~0.01 s.
        self.assertLess(m["start_to_signaling_s"], 0.2, m)
        self.assertLess(m["start_to_negotiated_s"], 0.3, m)
        self.assertLess(m["status_s"], 0.3, m)
        # control-plane talk-ready: the provider's session.started reached the adapter and the startup context
        # was flushed and counted (not audible voice; see docs/LATENCY-GATE.md)
        self.assertIsNotNone(m["start_to_provider_ready_s"], m)
        self.assertGreater(m["pre_turn_context_events"], 0, m)


class ReplayGateTests(unittest.TestCase):
    def test_speech_end_tail_and_missing_audio_are_separate_regressions(self):
        axis = "speech_end_to_audio_s"
        base = {"samples": {axis: [0.1] * 20}}
        slow = {"samples": {axis: [0.1] * 18 + [0.5, 0.6]}}
        missing = {"samples": {axis: [0.1] * 19 + [None]}}
        self.assertEqual(gate.compare(base, slow)["regressed"], ["speech_end_to_audio_p95_s"])
        verdict = gate.compare(base, missing)
        self.assertEqual(verdict["regressed"], ["no_reply_rate"])
        self.assertEqual(next(r for r in verdict["axes"] if r["axis"] == "no_reply_rate")["candidate"], 0.05)

    def test_replays_catch_delays_in_the_release_code(self):
        for group, metric, hot_path, delay in (
            ("lanes", "deleg_first_answer_s", "            self.watch_lane_cards(did, request)\n", 1.2),
            ("ttfw", "turn_to_audio_s", "                    self.trace.finish_turn(text or self.protocol.turn_text[\"user\"])\n", 0.25),
        ):
            with self.subTest(group=group), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                candidate = root / "candidate"
                shutil.copytree(HERE, candidate / "voice-adapter", ignore=shutil.ignore_patterns(".venv", "__pycache__"))
                receipt = root / "receipt.json"
                cmd = [sys.executable, "-B", str(HERE / "latency_gate.py"), "gate", "--axes", group,
                       "--base-dir", str(HERE.parent), "--candidate-dir", str(candidate),
                       "--rounds", "1", "--calls", "1", "--receipt", str(receipt)]

                def verdict(code):
                    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
                    self.assertEqual(proc.returncode, code, proc.stdout + proc.stderr)
                    return json.loads(receipt.read_text())

                clean = verdict(0)
                self.assertEqual(clean["verdict"], "pass")
                metrics = [metric] if group == "lanes" else [metric, "speech_end_to_audio_p95_s", "no_reply_rate"]
                self.assertEqual([row["axis"] for row in clean["axes"]], metrics)
                if group == "lanes":
                    self.assertLess(clean["axes"][0]["candidate"], 5, "the card should beat the Hermes fallback")
                path = candidate / "voice-adapter/mobile_live.py"
                source = path.read_text()
                self.assertEqual(source.count(hot_path), 1)
                indent = hot_path[:len(hot_path) - len(hot_path.lstrip())]
                path.write_text(source.replace(hot_path, f"{indent}time.sleep({delay})\n{hot_path}"))
                self.assertEqual(verdict(1)["regressed"], metrics if group == "lanes" else metrics[:2])
                if group == "ttfw":
                    # A live output track can keep supplying silence without ever providing a reply.
                    mute = "        if self.direction == \"output\":\n            if self.level.frame("
                    self.assertEqual(source.count(mute), 1)
                    path.write_text(source.replace(mute, "        if self.direction == \"output\":\n"
                                                   "            frame.planes[0].update(bytes(frame.planes[0].buffer_size))\n"
                                                   "            if self.level.frame("))
                    self.assertIn("no_reply_rate", verdict(1)["regressed"])


def ctx(kind, turn=0, leg="primary", texts=("x" * 500,), **extra):
    return {"ev": "context.sent", "type": kind, "turn_id": turn, "leg": leg, "texts": list(texts), **extra}


class ContextBudgetTests(unittest.TestCase):
    """t_b940a112: c6496b8 sent 28 appends / 12.8 KB before the first turn and real GPT-Live answered 0/5 first
    turns. Budget (poteto t_cc327b33): <= 2 developer appends, <= 1000 text bytes; server-side instructions excluded."""

    def test_counts_only_first_turn_data_channel_appends_of_the_primary_leg(self):
        events = [{"ev": "context.sent", "type": "signaling.session", "turn_id": 0, "leg": "primary",
                   "instructions_bytes": 3858},  # server-side: outside the budget
                  ctx("session.context.append"), ctx("session.context.append", texts=("é" * 10,)),
                  ctx("session.context.append", leg="guest"), ctx("session.context.append", turn=1),
                  {"ev": "tx", "type": "session.context.append"}]
        self.assertEqual(gate.pre_turn_context(events), (2, 520))

    def ctx_bench(self, release, events, size):
        return bench(release, start_to_signaling_s=0.01, start_to_negotiated_s=0.02, status_s=0.001,
                     session_post_s=0.02, pre_turn_context_events=events, pre_turn_context_bytes=size)

    def test_within_budget_live_release_holds_the_candidate_to_the_budget(self):
        live = self.ctx_bench("fixed", 2, 900)
        self.assertEqual(gate.compare(live, self.ctx_bench("ok", 2, 950))["verdict"], "pass")
        result = gate.compare(live, self.ctx_bench("burst", 3, 1100))
        self.assertEqual(result["verdict"], "fail")
        self.assertEqual(result["regressed"], ["pre_turn_context_events", "pre_turn_context_bytes"])

    def test_over_budget_live_release_may_not_grow_but_does_not_block_other_releases(self):
        live = self.ctx_bench("c6496b8", 16, 7301)  # the bench on the Studio, 11-29
        self.assertEqual(gate.compare(live, self.ctx_bench("same", 16, 7301))["verdict"], "pass")
        self.assertEqual(gate.compare(live, self.ctx_bench("fix", 2, 990))["verdict"], "pass")
        self.assertEqual(gate.compare(live, self.ctx_bench("more", 17, 7400))["regressed"],
                         ["pre_turn_context_events"])


def trace(path, profile, rev, sig, unmute, wall=1000.0, appends=0):
    rows = [{"t": 0.01, "wall": wall, "ev": "call.created", "profile": profile, "rev": rev},
            {"t": 0.01, "wall": wall, "ev": "call.start"},
            {"t": 0.01 + sig, "wall": wall + sig, "ev": "signaling.request"}]
    rows += [dict(ctx("session.context.append"), t=0.5, wall=wall + 0.5) for _ in range(appends)]
    if unmute is not None:
        rows.append({"t": 0.01 + unmute, "wall": wall + unmute, "ev": "rx", "type": "session.input_audio.unmute"})
    rows.append({"t": 30, "wall": wall + 30, "ev": "call.closed"})
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))


class WatchTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.root / "2026-11-28").mkdir()
        (self.root / "2026-11-29").mkdir()
        for i, (sig, unmute) in enumerate([(0.015, 0.99), (0.011, 0.94), (0.014, 0.84), (0.02, 0.86)]):
            trace(self.root / f"2026-11-28/1{i}0000-a.jsonl", "tek", "old", sig, unmute, wall=1000.0 + i)
        trace(self.root / "2026-11-28/150000-probe.jsonl", "clean", "old", 9.0, 9.0, wall=1005.0)  # not a real call

    def test_trace_rows_skip_probe_calls(self):
        self.assertEqual(len(gate.real_calls(self.root)), 4)

    def test_first_real_call_on_a_slow_release_rolls_back(self):
        trace(self.root / "2026-11-29/095851-b.jsonl", "tek", "new", 6.37, 7.54, wall=2000.0)  # 11-29 09:58 shape
        calls = gate.real_calls(self.root)
        result = gate.watch_verdict(gate.baseline_for(calls, 1500.0, "old"), calls[-1])
        self.assertEqual(result["verdict"], "rollback")
        self.assertEqual(result["slow"], ["start_to_signaling_s", "start_to_unmute_s"])

    def test_first_real_call_like_the_old_ones_keeps(self):
        trace(self.root / "2026-11-29/120012-c.jsonl", "tek", "new", 0.013, 1.0, wall=2000.0)
        calls = gate.real_calls(self.root)
        self.assertEqual(gate.watch_verdict(gate.baseline_for(calls, 1500.0, "old"), calls[-1])["verdict"], "keep")

    def test_first_real_call_with_a_bigger_startup_context_rolls_back(self):
        trace(self.root / "2026-11-29/120012-d.jsonl", "tek", "new", 0.013, 1.0, wall=2000.0, appends=28)
        calls = gate.real_calls(self.root)
        result = gate.watch_verdict(gate.baseline_for(calls, 1500.0, "old"), calls[-1])
        self.assertEqual(result["slow"], ["pre_turn_context_events", "pre_turn_context_bytes"])

    def test_watch_once_dry_run_reports_and_never_rolls_back(self):
        releases = self.root / "releases"
        for name, body in (("new1234", b"new"), ("old1234", b"old")):
            (releases / name / "voice-adapter").mkdir(parents=True)
            (releases / name / "voice-adapter/mobile_live.py").write_bytes(body)
        new_rev = gate.adapter_rev(releases / "new1234")
        trace(self.root / "2026-11-29/095851-b.jsonl", "tek", new_rev, 6.37, 7.54, wall=2000.0)
        code = gate.main(["watch", "--release", str(releases / "new1234"), "--previous", str(releases / "old1234"),
                          "--traces", str(self.root), "--since", "1500", "--once", "--dry-run"])
        self.assertEqual(code, 1)


class ReceiptTests(unittest.TestCase):
    def setUp(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.releases = base / "releases"
        self.live, self.cand = self.releases / "live111", self.releases / "cand222"
        for d in (self.live, self.cand):
            d.mkdir(parents=True)
        self.slots = Slots(base / "voice-slots")
        self.slots.directory.mkdir()
        self.receipts_root = base / "latency/receipts"
        (self.receipts_root / self.cand.name).mkdir(parents=True)
        rolling_restart.pin_release(self.slots, 9168, self.live)
        self.slots.write(Route(9168))

    def receipt(self, login, verdict="pass", base="live111", cand="cand222"):
        gate.receipt_path(self.receipts_root, self.cand, login).write_text(json.dumps(
            {"verdict": verdict, "base_release": base, "candidate_release": cand, "regressed": ["status_s"]}))

    def test_roll_refuses_a_release_without_passing_receipts(self):
        with self.assertRaisesRegex(RuntimeError, "no latency gate receipt"):
            rolling_restart.admit_release(self.slots, self.cand, environ={})
        self.receipt("stub")
        self.receipt("real", verdict="fail")
        with self.assertRaisesRegex(RuntimeError, "failed the latency gate"):
            rolling_restart.admit_release(self.slots, self.cand, environ={})

    def test_in_export_receipts_cannot_substitute_for_external_receipts(self):
        for login in ("stub", "real"):
            self.receipt(login)
            path = gate.receipt_path(self.receipts_root, self.cand, login)
            path.rename(self.cand / path.name)
        with self.assertRaisesRegex(RuntimeError, "no latency gate receipt"):
            rolling_restart.admit_release(self.slots, self.cand, environ={})

    def test_a_receipt_against_an_older_live_release_is_stale(self):
        self.receipt("stub", base="older00")
        self.receipt("real", base="older00")
        with self.assertRaisesRegex(RuntimeError, "rerun release.sh"):
            rolling_restart.admit_release(self.slots, self.cand, environ={})

    def test_passing_or_overridden_receipts_admit(self):
        self.receipt("stub")
        self.receipt("real", verdict="override")
        rolling_restart.admit_release(self.slots, self.cand, environ={})

    def test_rollback_to_the_spare_slots_release_needs_no_receipt(self):
        rolling_restart.pin_release(self.slots, 9169, self.cand)  # the previous release, still on the spare slot
        rolling_restart.admit_release(self.slots, self.cand, environ={"Z0LIVE_LATENCY_ROLLBACK": str(self.cand.resolve())})
        other = self.releases / "other33"
        other.mkdir()
        with self.assertRaises(RuntimeError):  # the exemption covers only the spare slot's release
            rolling_restart.admit_release(self.slots, other, environ={"Z0LIVE_LATENCY_ROLLBACK": str(other.resolve())})


class ActiveSlotProbeTests(unittest.TestCase):
    def test_roll_waits_for_a_slow_active_slot_instead_of_failing(self):
        # 11-29 11:4x and 11:57: one 2 s probe failed, /health answered seconds later, a retry worked.
        answers = iter([False, False, True])
        calls = []

        def ready(jobs, port, path="/_z0live/ready"):
            calls.append(path)
            return next(answers, True)

        base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        slots = Slots(base)
        rolling_restart.pin_release(slots, 9168, base)
        slots.write(Route(9168))
        orig_ready, orig_route, orig_sleep = rolling_restart.ready, rolling_restart.proxy_routes_to, rolling_restart.time.sleep
        rolling_restart.ready, rolling_restart.proxy_routes_to = ready, lambda *a: None
        rolling_restart.time.sleep = lambda s: None
        try:
            with self.assertRaisesRegex(RuntimeError, "Pass a prepared release"):
                rolling_restart.roll(slots, None, None)
        finally:
            rolling_restart.ready, rolling_restart.proxy_routes_to = orig_ready, orig_route
            rolling_restart.time.sleep = orig_sleep
        self.assertEqual(calls, ["/health"] * 3)


if __name__ == "__main__":
    unittest.main()
