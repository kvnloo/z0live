"""Live acceptance check for the intent loop (t_78f648c4). Read-only.

usage: intent_loop_accept.py TRACE.jsonl [--proof FILE ...]

PASS only when, for every one of the loop's rounds (two): the round opened, its card receipt was verified on the board,
Grok's priority and verdict were both heard (guest.said), the primary read the card (intent_loop.primary_read) — all
before `call.closed` — and every --proof file (TV render log, Dash capture log) names every round id. A trace labelled
isolated-harness never passes as live. Background task ids alone never pass.
"""
import argparse
import json
import sys
from pathlib import Path


def check(trace: Path, proofs: list[Path], rounds_wanted: int = 2) -> dict:
    rows = []
    for line in trace.read_text(errors="replace").splitlines():
        try:
            rows.append(json.loads(line))
        except ValueError:
            continue
    ev = lambda r: str(r.get("ev") or r.get("event") or r.get("type") or "")  # noqa: E731
    closed_at = next((i for i, r in enumerate(rows) if ev(r) == "call.closed"), None)
    labels = {r.get("label") for r in rows if ev(r).startswith("intent_loop.")}
    problems = []
    if "isolated-harness" in labels:
        problems.append("trace is an isolated harness, not a live call")
    if closed_at is None:
        problems.append("no call.closed in trace")
    end = closed_at if closed_at is not None else len(rows)
    rounds = {}
    for i, r in enumerate(rows[:end]):
        rid = r.get("round_id")
        if ev(r) == "intent_loop.round_opened":
            rounds[rid] = {"opened": i, "receipt": None, "priority_heard": None, "read": None, "verdict": None}
        elif ev(r) == "intent_loop.receipt" and rid in rounds and r.get("verified"):
            rounds[rid]["receipt"] = r.get("card")
        elif ev(r) == "intent_loop.verdict" and rid in rounds:
            rounds[rid]["verdict"] = r.get("verdict")
    # Voices: Grok's priority is the guest.said just before round_opened; its verdict the one before verdict; the
    # primary's reading is intent_loop.primary_read between receipt and verdict.
    order = list(rounds)
    for k, rid in enumerate(order):
        o = rounds[rid]["opened"]
        nxt = rounds[order[k + 1]]["opened"] if k + 1 < len(order) else end
        span = rows[o:nxt]
        rounds[rid]["priority_heard"] = any(ev(r) == "guest.said" for r in rows[max(0, o - 6):o])
        rounds[rid]["read"] = any(ev(r) == "intent_loop.primary_read" for r in span)
        rounds[rid]["verdict_heard"] = any(ev(r) == "guest.said" for r in span)
    if len(rounds) < rounds_wanted:
        problems.append(f"{len(rounds)} of {rounds_wanted} rounds opened before close")
    for rid, r in rounds.items():
        for key in ("receipt", "priority_heard", "read", "verdict", "verdict_heard"):
            if not r.get(key):
                problems.append(f"{rid}: missing {key}")
    if not proofs:
        problems.append("no TV/Dash proof files given")
    for p in proofs:
        text = p.read_text(errors="replace") if p.is_file() else ""
        missing = [rid for rid in rounds if rid not in text]
        if not text or missing:
            problems.append(f"proof {p.name}: missing round ids {missing or 'all'}")
    return {"trace": str(trace), "pass": not problems, "rounds": rounds, "problems": problems}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("trace", type=Path)
    ap.add_argument("--proof", type=Path, action="append", default=[])
    a = ap.parse_args(argv)
    result = check(a.trace, a.proof)
    print(json.dumps(result, indent=1, default=str))
    return 0 if result["pass"] else 1


if __name__ == "__main__":
    sys.exit(main())
