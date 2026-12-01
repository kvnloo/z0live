"""Replay delegated requests through read-only lanes. Never starts a Hermes turn.

Run with a private trace and store stdout privately. Observations are current, not historical.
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

from aiohttp import ClientSession

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import mobile_live as live
import tiers


async def run(trace):
    from unittest.mock import patch

    rows = [json.loads(line) for line in trace.open()]
    by_id = defaultdict(list)
    for row in rows:
        if row.get("did"):
            by_id[row["did"]].append(row)
    cfg = {tier: [{"provider": tiers.CLAUDE, "model": f"claude-{model}-5-5"}] * 5
           for tier, model in (("fast", "haiku"), ("medium", "sonnet"))}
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
            call = SimpleNamespace(manager=SimpleNamespace(http=http), profile="owner", closed=False, findings={},
                                   latest_did=did, context_text="", protocol=SimpleNamespace(exchanges=exchanges[-8:]),
                                   ledger_brief=lambda *a, **kw: "", recall_text=lambda *_: asyncio.sleep(0, result=""),
                                   trace=lambda ev, **kw: events.append({"ev": ev, **kw}), speak_for=lambda *a, **kw: None)
            with (patch.object(tiers, "load", return_value=cfg), patch.object(tiers, "conductor_mode", return_value="normal"),
                  patch.object(live, "live_picture", return_value="")):
                await live.Call.tier_lanes(call, did, request)
            exchanges.append(("user", request[:600]))
            old_models = [r for r in old if r["ev"] == "lanes.tier" and r.get("text")]
            agent = next((r.get("s") for r in old if r["ev"] == "delegation.done"), None)
            after = next((r for r in events if r["ev"] == "lanes.spoken"), None)
            record = {"request_index": len(report) + 1, "before_candidate_s": min((r["s"] for r in old_models), default=None),
                      "before_hermes_s": agent, "before_lane_handoff": any(r["ev"] == "lanes.spoken" for r in old),
                      "after": after.get("kind", "answer") if after else "skip", "after_handoff_s": after["s"] if after else None,
                      "after_key": after.get("key") if after else None,
                      "after_source": after["source"] if after else None,
                      "after_tiers": [{k: r[k] for k in ("tier", "s", "errors")} for r in events if r["ev"] == "lanes.tier"]}
            report.append(record)
            print(json.dumps(record), flush=True)
    times = [r["after_handoff_s"] for r in report if r["after"] != "skip"]
    print(json.dumps({"requests": len(report), "before_candidates": sum(r["before_candidate_s"] is not None for r in report),
                      "before_lane_handoffs": sum(r["before_lane_handoff"] for r in report),
                      "after_lane_handoffs": len(times), "after_handoff_p50": statistics.median(times) if times else None}))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("trace", type=Path)
    asyncio.run(run(parser.parse_args().trace))
