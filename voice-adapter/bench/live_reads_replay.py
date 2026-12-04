"""Replay delegated requests through the read-only role lanes. Never starts a Hermes turn.

Run with a private trace and store stdout privately. Observations are current, not historical.
--same-prompt turns the role split off (every planned lane races one prompt) for an A/B on the same asks.
An ask with no role facet goes to the fast prose race on a live call; it is reported as "general" and not run.
"""
import argparse
import asyncio
import json
import statistics
import sys
import time
from collections import defaultdict
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from aiohttp import ClientSession

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import mobile_live as live
import tiers


async def run(trace, same_prompt):
    rows = [json.loads(line) for line in trace.open()]
    by_id = defaultdict(list)
    for row in rows:
        if row.get("did"):
            by_id[row["did"]].append(row)
    cfg = {tier: [{"provider": tiers.CLAUDE, "model": f"claude-{model}-5-5"}] * 5
           for tier, model in (("fast", "haiku"), ("medium", "sonnet"))}
    plan = tiers.plan
    if same_prompt:
        plan = lambda request, bindings, split=tiers.plan: [(b, None) for b, _ in split(request, bindings)]
    report, exchanges = [], []
    async with ClientSession() as http:
        for row in rows:
            if row.get("ev") == "delegation.done" and row.get("answer"):
                # Historical agent result, not a claim that it was spoken or that it remains true.
                exchanges.append(("assistant", str(row["answer"])[:400]))
            if row.get("ev") != "delegation.start":
                continue
            did, request = row["did"], row["request"]
            old = by_id[did]
            events = []
            roles = [r.name for r in tiers.roles_for(request)]
            if roles:
                call = SimpleNamespace(manager=SimpleNamespace(http=http), profile="owner", closed=False, findings={},
                                       latest_did=did, recall_text=lambda *_: asyncio.sleep(0, result=""),
                                       trace=lambda ev, **kw: events.append({"ev": ev, **kw}),
                                       speak_for=lambda *a, **kw: None)
                context = tiers.snapshot("", exchanges[-8:])
                with patch.object(tiers, "plan", plan):
                    await live.Call.read_lanes(call, did, request, tiers, cfg, context, "replay", time.monotonic())
            exchanges.append(("user", request[:600]))
            old_models = [r for r in old if r["ev"] == "lanes.tier" and r.get("text")]
            agent = next((r.get("s") for r in old if r["ev"] == "delegation.done"), None)
            after = next((r for r in events if r["ev"] == "lanes.spoken"), None)
            record = {"request_index": len(report) + 1, "roles": roles,
                      "before_candidate_s": min((r["s"] for r in old_models), default=None),
                      "before_hermes_s": agent, "before_lane_handoff": any(r["ev"] == "lanes.spoken" for r in old),
                      "after": "general" if not roles else after.get("kind", "answer") if after else "skip",
                      "after_handoff_s": after["s"] if after else None,
                      "after_key": after.get("key") if after else None,
                      "after_source": after["source"] if after else None,
                      "after_tiers": [{k: r[k] for k in ("tier", "s", "errors")} for r in events if r["ev"] == "lanes.tier"]}
            report.append(record)
            print(json.dumps(record), flush=True)
    times = [r["after_handoff_s"] for r in report if r["after_handoff_s"] is not None]
    print(json.dumps({"requests": len(report), "same_prompt": same_prompt,
                      "before_candidates": sum(r["before_candidate_s"] is not None for r in report),
                      "general": sum(r["after"] == "general" for r in report),
                      "after_lane_handoffs": len(times), "after_handoff_p50": statistics.median(times) if times else None}))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("trace", type=Path)
    parser.add_argument("--same-prompt", action="store_true")
    args = parser.parse_args()
    asyncio.run(run(args.trace, args.same_prompt))
