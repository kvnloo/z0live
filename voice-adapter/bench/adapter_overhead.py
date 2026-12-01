"""Adapter-internal overhead per caller turn, on a fixed replay of recorded call turns (hill climb t_844bd60f).

    python bench/adapter_overhead.py [--turns 200] [--runs 3] [--out RESULT.json] [--profile PROF.txt]

Fixture: the public film takes in fixtures/takes (recorded calls, words scrambled), in take order 7..20. A caller turn
is a provider `turn.done` with role user (primary or guest voice). The first --turns of them are scored; every
candidate replays the same rows.

What counts: replay.Replay feeds the rows to a real mobile_live.Call on the recorded clock. Hermes, the lanes and the
guest's Hermes are replay.py's fakes, and they answer on the recorded clock, so no provider or model time is spent on
the wall clock. What is left on the wall clock is the adapter: every event-loop callback the adapter runs (its own
tasks, its websocket client, its timers) plus the synchronous Call.message / GPTGuest.message work of the replay's
main task. The fake dashboard chat (FakeChat, the aiohttp server side) and the replay's own pumping are excluded.
A turn's overhead is that time from its user turn.done to the next one (the last turn also gets the tail).

Error rate: a turn errs when an adapter task attributed to it ends in an exception other than cancellation.
Behaviour: each take's replay.report() is stored (sha256) so a candidate can be checked for identical behaviour.

Frozen: change the measurement only with a new VERSION, never in the same commit as an adapter change.
"""
from __future__ import annotations

import argparse
import asyncio
import asyncio.events
import hashlib
import json
import os
import platform
import re
import statistics
import subprocess
import sys
import time
from pathlib import Path

VERSION = "adapter_overhead/1"
HERE = Path(__file__).resolve().parent
ADAPTER = HERE.parent
sys.path.insert(0, str(ADAPTER))
NS = time.perf_counter_ns

import unittest  # noqa: E402,F401  - arms the adapter's own test guards (tv_link never presses the real TV, ...)

import replay  # noqa: E402
import mobile_live as live  # noqa: E402

# Isolation: a replay must never reach the owner's TV, his Hermes dashboard, a lane server, a paid API or a CLI.
# Every such call is refused at once (like the unit tests' port 9) and counted, so no wall time is spent outside the
# adapter and every candidate sees the same refusals. The only allowed peer is replay.FakeChat on loopback.
import subprocess as _subprocess  # noqa: E402
import urllib.error  # noqa: E402
import urllib.request  # noqa: E402

import aiohttp  # noqa: E402

BLOCKED: dict[str, int] = {}
ALLOWED_PORTS: set[int] = set()


def _refuse(kind):
    BLOCKED[kind] = BLOCKED.get(kind, 0) + 1


def _no_proc(*_a, **_k):
    argv = _a[0] if _a else []
    _refuse("subprocess:" + " ".join(Path(str(x)).name for x in list(argv)[:3]) if isinstance(argv, (list, tuple))
            else "subprocess")
    raise FileNotFoundError("adapter_overhead: subprocess refused")


async def _no_aproc(*_a, **_k):
    _refuse("subprocess")
    raise FileNotFoundError("adapter_overhead: subprocess refused")


def _no_url(*_a, **_k):
    _refuse(f"urlopen:{getattr(_a[0], 'full_url', _a[0]) if _a else ''}"[:60])
    raise urllib.error.URLError(ConnectionRefusedError(61, "adapter_overhead: refused"))


_request = aiohttp.ClientSession._request


async def _guarded_request(self, method, url, *args, **kwargs):
    u = aiohttp.client.URL(str(url))
    if u.host in ("127.0.0.1", "localhost") and u.port in ALLOWED_PORTS:
        return await _request(self, method, url, *args, **kwargs)
    _refuse(f"http:{u.host}:{u.port}{u.path}")
    raise aiohttp.ClientConnectionError("adapter_overhead: refused")


_ws_connect = aiohttp.ClientSession._ws_connect


async def _guarded_ws(self, url, *args, **kwargs):
    u = aiohttp.client.URL(str(url))
    if u.host in ("127.0.0.1", "localhost") and u.port in ALLOWED_PORTS:
        return await _ws_connect(self, url, *args, **kwargs)
    _refuse(f"ws:{u.host}:{u.port}")
    raise aiohttp.ClientConnectionError("adapter_overhead: refused")


_GIT = {args: _subprocess.run(["git", *args], cwd=ADAPTER, capture_output=True, text=True, timeout=10).stdout.strip()
        for args in (("rev-parse", "HEAD"), ("status", "--porcelain", "--", "."))}  # read before isolation
_subprocess.run = _subprocess.check_output = _subprocess.Popen = _no_proc  # type: ignore[assignment]
asyncio.create_subprocess_exec = asyncio.create_subprocess_shell = _no_aproc  # type: ignore[assignment]
urllib.request.urlopen = _no_url  # type: ignore[assignment]
aiohttp.ClientSession._request = _guarded_request  # type: ignore[assignment]
aiohttp.ClientSession._ws_connect = _guarded_ws  # type: ignore[assignment]
_fake_start = replay.FakeChat.start


async def _start(self):
    url = await _fake_start(self)
    ALLOWED_PORTS.add(aiohttp.client.URL(url).port)
    return url


replay.FakeChat.start = _start  # type: ignore[assignment]


FIXTURES: Path | None = None  # --fixtures DIR (bench/adapter_fixture.py): pinned by manifest.json sha256


def takes():
    if FIXTURES is None:
        files = sorted((ADAPTER / "fixtures" / "takes").glob("take*.jsonl"),
                       key=lambda p: int(re.search(r"\d+", p.stem)[0]))  # type: ignore[index]
    else:
        manifest = json.loads((FIXTURES / "manifest.json").read_text())
        files = []
        for f in manifest["files"]:
            p = ADAPTER / f["source"] if f["public"] else FIXTURES / f["name"]
            if hashlib.sha256(p.read_bytes()).hexdigest() != f["sha256"]:
                raise SystemExit(f"fixture {p} does not match its manifest sha256")
            files.append(p)
    return [(p.name, [json.loads(line) for line in p.read_text().splitlines() if line.strip()]) for p in files]


def user_done(event) -> bool:
    return isinstance(event, dict) and event.get("type") == "turn.done" and (event.get("turn") or {}).get("role") == "user"


class Meter:
    def __init__(self):
        self.turn = -1  # global turn index; -1 = before the first scored turn of a take
        self.base = 0
        self.seen = 0
        self.kinds: dict[str, int] = {}  # handle classification counts (sanity)
        self.labels: dict[str, int] = {}  # ns per task coroutine / callback (where the time goes)
        self.cost: dict[int, int] = {}
        self.errors: dict[int, int] = {}
        self.main = None  # the replay's own task: only its message() work counts
        self.depth = 0
        self.inside = 0  # ns spent in message() during the current main-task step

    def add(self, ns):
        if self.turn >= 0:
            self.cost[self.turn] = self.cost.get(self.turn, 0) + ns


METER = Meter()
_FAKE_MODULES = ("aiohttp.web_protocol", "aiohttp.web_server", "aiohttp.web_ws", "aiohttp.web_runner",
                 "aiohttp.web_app", "aiohttp.web_urldispatcher", "aiohttp.web_request")


def _task_of(callback):
    owner = getattr(callback, "__self__", None)
    return owner if isinstance(owner, asyncio.Task) else None


def _fake_coro(coro) -> bool:
    code = getattr(coro, "cr_code", None) or getattr(coro, "gi_code", None)
    qual = getattr(coro, "__qualname__", "") or ""
    if qual.startswith("FakeChat.") or qual.startswith("Replay.advance"):
        return True
    mod = getattr(code, "co_filename", "")
    return any(m.replace(".", os.sep) in mod for m in _FAKE_MODULES)


def _fake_transport(callback) -> bool:
    transport = getattr(callback, "__self__", None)
    proto = getattr(transport, "_protocol", None)
    return proto is not None and type(proto).__module__.startswith(_FAKE_MODULES)


_handle_run = asyncio.events.Handle._run


def _run(handle):
    callback = handle._callback
    task = _task_of(callback)
    if task is not None and task is METER.main:
        METER.inside = 0
        _handle_run(handle)
        METER.add(METER.inside)
        if METER.turn >= 0:
            METER.labels["main:message"] = METER.labels.get("main:message", 0) + METER.inside
        return
    if task is not None and _fake_coro(task.get_coro()):
        METER.kinds["fake_task"] = METER.kinds.get("fake_task", 0) + 1
        return _handle_run(handle)
    if task is None and _fake_transport(callback):
        METER.kinds["fake_transport"] = METER.kinds.get("fake_transport", 0) + 1
        return _handle_run(handle)
    METER.kinds["adapter_task" if task is not None else "adapter_cb"] = \
        METER.kinds.get("adapter_task" if task is not None else "adapter_cb", 0) + 1
    turn = METER.turn
    start = NS()
    _handle_run(handle)
    if turn >= 0:
        ns = NS() - start
        METER.cost[turn] = METER.cost.get(turn, 0) + ns
        if task is not None:
            label = "task:" + (getattr(task.get_coro(), "__qualname__", None) or repr(task.get_coro())[:40])
        else:
            cb = getattr(callback, "__func__", callback)
            label = "cb:" + (getattr(cb, "__qualname__", None) or type(callback).__name__)
        METER.labels[label] = METER.labels.get(label, 0) + ns
    if task is not None and task.done() and not task.cancelled() and task.exception() is not None and turn >= 0:
        METER.errors[turn] = METER.errors.get(turn, 0) + 1


def _timed(original, guest=False):
    def wrapper(self, raw, *args, **kwargs):
        try:
            event = json.loads(raw) if isinstance(raw, str) else None
        except ValueError:
            event = None
        if user_done(event):
            METER.turn = METER.base + METER.seen
            METER.seen += 1
        if METER.depth:
            return original(self, raw, *args, **kwargs)
        METER.depth += 1
        start = NS()
        try:
            return original(self, raw, *args, **kwargs)
        finally:
            METER.depth -= 1
            ns = NS() - start
            if asyncio.current_task() is METER.main:
                METER.inside += ns
            # (a message() call from any other task is already inside that task's timed step)
    return wrapper


class Bench(replay.Replay):
    async def run(self):
        METER.main = asyncio.current_task()
        return await super().run()


def run_once(limit: int) -> dict:
    asyncio.events.Handle._run = _run
    live.Call.message = _timed(ORIG_CALL)
    live.GPTGuest.message = _timed(ORIG_GUEST, guest=True)
    METER.__init__()
    reports = {}
    wall = {}
    for name, rows in takes():
        if METER.base >= limit:
            break
        METER.turn, METER.seen = -1, 0
        start = NS()
        rep = asyncio.run(Bench(rows).run())
        wall[name] = (NS() - start) / 1e6
        reports[name] = hashlib.sha256(json.dumps(rep, sort_keys=True, default=str).encode()).hexdigest()
        METER.base += METER.seen
    asyncio.events.Handle._run = _handle_run
    live.Call.message, live.GPTGuest.message = ORIG_CALL, ORIG_GUEST
    turns = [METER.cost.get(i, 0) / 1e6 for i in range(min(limit, METER.base))]
    errs = sum(1 for i in range(len(turns)) if METER.errors.get(i))
    return {"turns_ms": turns, "error_turns": errs, "report_sha": reports, "take_wall_ms": wall,
            "kinds": dict(METER.kinds),
            "where_ms": {k: round(v / 1e6, 2) for k, v in sorted(METER.labels.items(), key=lambda kv: -kv[1])[:30]}}


ORIG_CALL = live.Call.message
ORIG_GUEST = live.GPTGuest.message


def pct(xs, q):
    xs = sorted(xs)
    if not xs:
        return None
    k = (len(xs) - 1) * q
    lo, hi = int(k), min(int(k) + 1, len(xs) - 1)
    return xs[lo] + (xs[hi] - xs[lo]) * (k - lo)


def git(*args):
    return _GIT[args]


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--turns", type=int, default=200)
    ap.add_argument("--runs", type=int, default=3)
    ap.add_argument("--warmup", type=int, default=1)
    ap.add_argument("--out")
    ap.add_argument("--profile")
    ap.add_argument("--label", default="")
    ap.add_argument("--fixtures", type=Path)
    a = ap.parse_args(argv)
    global FIXTURES
    FIXTURES = a.fixtures
    import logging
    logging.disable(logging.WARNING)
    for _ in range(a.warmup):
        run_once(a.turns)
    if a.profile:
        import cProfile
        import pstats
        prof = cProfile.Profile()
        prof.enable()
        run_once(a.turns)
        prof.disable()
        prof.dump_stats(a.profile + ".prof")
        with open(a.profile, "w") as f:
            pstats.Stats(prof, stream=f).sort_stats("cumulative").print_stats(80)
            pstats.Stats(prof, stream=f).sort_stats("tottime").print_stats(60)
    runs = [run_once(a.turns) for _ in range(a.runs)]
    n = len(runs[0]["turns_ms"])
    # per turn: median across runs (one value per recorded turn), then the distribution over turns
    per_turn = [statistics.median(r["turns_ms"][i] for r in runs) for i in range(n)]
    shas = {json.dumps(r["report_sha"], sort_keys=True) for r in runs}
    result = {
        "version": VERSION, "label": a.label, "commit": git("rev-parse", "HEAD"), "dirty": bool(git("status", "--porcelain", "--", ".")),
        "python": sys.version.split()[0], "host": platform.node(), "machine": platform.machine(),
        "turns": n, "runs": a.runs,
        "fixtures": str(a.fixtures or "fixtures/takes"),
        "fixture_manifest_sha256": hashlib.sha256((a.fixtures / "manifest.json").read_bytes()).hexdigest()
        if a.fixtures else None,
        "p50_ms": round(pct(per_turn, 0.50), 3), "p95_ms": round(pct(per_turn, 0.95), 3),
        "p99_ms": round(pct(per_turn, 0.99), 3), "max_ms": round(max(per_turn), 3),
        "mean_ms": round(statistics.mean(per_turn), 3),
        "error_turns": max(r["error_turns"] for r in runs), "error_rate": max(r["error_turns"] for r in runs) / n,
        "behaviour_stable_across_runs": len(shas) == 1, "report_sha": runs[0]["report_sha"],
        "per_turn_ms": [round(x, 3) for x in per_turn], "handle_kinds": runs[0]["kinds"], "where_ms_last_run": runs[-1]["where_ms"],
        "take_wall_ms": runs[0]["take_wall_ms"], "refused_external_calls_all_runs": dict(BLOCKED),
        "target": {"p50_ms": 20, "p95_ms": 60},
    }
    result["target_met"] = result["p50_ms"] <= 20 and result["p95_ms"] <= 60
    line = {k: result[k] for k in ("version", "label", "commit", "dirty", "turns", "runs", "p50_ms", "p95_ms", "p99_ms",
                                   "max_ms", "mean_ms", "error_rate", "behaviour_stable_across_runs", "target_met")}
    print(json.dumps(line))
    if a.out:
        Path(a.out).write_text(json.dumps(result, indent=1))


if __name__ == "__main__":
    main()
