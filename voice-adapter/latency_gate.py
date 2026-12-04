"""Latency gate: no release may make a hill-climbed latency slower without a stated reason.

The same code runs in CI (PR head against its base) and in deploy/macos/release.sh (candidate against the live
release), and after a roll it watches the first real call and rolls back a slower release.

  latency_gate.py bench   --release DIR [--axis callstart|lanes|ttfw] [--login stub|real] [--calls N] [--out FILE]
      Run DIR's own mobile_live.py (imported from DIR/voice-adapter, run by DIR's venv in release.sh) through the
      phone's call-start sequence against a local fake provider: readiness probe, then N x (GET status, POST session).
      Records call.start -> signaling.request and call.start -> call.negotiated (talk-ready: the phone gets its SDP
      answer) from the call's own trace, plus the phone-visible status and session request times.
      --login stub: a fake Hermes whose login helper import costs STUB_LOGIN_COST s (the measured hermes_bootstrap
      import is 5 s; the helper is otherwise the release's real openai_login.py). Deterministic; used in CI.
      --login real: the host's real Hermes login helper and credentials (only release.sh on the Studio). Tokens
      only go to the local fake signaling server and are never printed.
      The lanes and ttfw replays use stub services in both login modes.
  latency_gate.py compare BASE.json CANDIDATE.json [--override-text FILE] [--receipt FILE]
      Exit 1 if any gated axis is slower than base beyond its noise margin and no `latency-regression-ok: <reason>`
      line is present in the override text (commit messages base..candidate, the PR body).
  latency_gate.py gate --base-dir DIR --candidate-dir DIR [--axes callstart,lanes,ttfw] [--login stub|real]
      bench both (fresh processes, same host, same moment, interleaved), then compare. release.sh and CI call this.
      ttfw includes speech_end_to_audio_p95_s and no_reply_rate for the offline replay.
  latency_gate.py watch --release DIR --previous DIR [--since EPOCH] [--once] [--dry-run]
      After a roll: wait for the first real call served by DIR's code (trace call.created rev), compare its
      signaling and unmute times to the previous release's recent real calls, and roll back to --previous if slower.
"""
from __future__ import annotations

import argparse
import base64
import glob
import hashlib
import json
import math
import os
import re
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

GATE_VERSION = 3
OVERRIDE = re.compile(r"^\s*latency-regression-ok:\s*(\S.*?)\s*$", re.I | re.M)
STUB_LOGIN_COST = float(os.environ.get("Z0LIVE_BENCH_LOGIN_COST", "1.0"))

# Gated axes: (metric, absolute margin s, relative margin). A candidate regresses on an axis when its median is above
# base_median * (1 + rel) + abs. The absolute part absorbs scheduler noise on a ~0.01 s base; the relative part
# keeps a 25 % slowdown of a multi-second axis from hiding inside a fixed margin.
CONTEXT_AXES = {"pre_turn_context_events": (0, 0.0), "pre_turn_context_bytes": (256, 0.05)}
SPEECH_END = "speech_end_to_audio_s"
SPEECH_END_P95 = "speech_end_to_audio_p95_s"
REPLAY_SAMPLES = {"lanes": ("deleg_first_answer_s",), "ttfw": ("turn_to_audio_s", SPEECH_END)}
GROUPS = ("callstart", *REPLAY_SAMPLES)
REPLAY_MARGINS = {"deleg_first_answer_s": (0.1, 0.25), "turn_to_audio_s": (0.075, 0.25),
                  SPEECH_END_P95: (0.1, 0.25), "no_reply_rate": (0, 0)}
AXES = {
    "stub": {"start_to_signaling_s": (0.15, 0.25), "start_to_negotiated_s": (0.25, 0.25),
             "start_to_provider_ready_s": (0.25, 0.25), "status_s": (0.25, 0.25), "session_post_s": (0.25, 0.25),
             **CONTEXT_AXES, **REPLAY_MARGINS},
    "real": {"start_to_signaling_s": (0.5, 0.25), "start_to_negotiated_s": (0.75, 0.25),
             "start_to_provider_ready_s": (0.75, 0.25), "status_s": (0.75, 0.25), "session_post_s": (0.75, 0.25),
             **CONTEXT_AXES, **REPLAY_MARGINS},
}
# Pre-first-turn context budget (poteto t_cc327b33, from t_b940a112's real GPT-Live repro: 28 appends / 12.8 KB
# before the first turn -> 0/5 first replies decoded; no initial burst -> 5/5). Data-channel appends from the
# primary leg only; server-side instructions are outside it. Ratchet: once the live release is within budget a
# candidate must stay within it; while the live release is over, a candidate may not grow (the margin rule).
BUDGET = {"pre_turn_context_events": 2, "pre_turn_context_bytes": 1000}
# Post-roll, real calls: the first call on the new release against the previous release's recent real calls.
WATCH_AXES = {"start_to_signaling_s": 0.5, "start_to_unmute_s": 1.0,
              # real calls carry chat/brief context the bench does not: 28-37 appends, 17-24 KB on 11-29
              "pre_turn_context_events": 3, "pre_turn_context_bytes": 2048}
WATCH_BASELINE_CALLS = 8


# ----------------------------------------------------------------------------- comparison (pure)

def overrides(text: str) -> list[str]:
    return [m.group(1) for m in OVERRIDE.finditer(text or "")]


def median(xs):
    xs = [x for x in xs if x is not None]
    return round(statistics.median(xs), 4) if xs else None


def worst(xs):
    xs = [x for x in xs if x is not None]
    return max(xs) if xs else None


def reply_metrics(bench):
    samples = bench["samples"]
    if SPEECH_END not in samples:
        return samples
    attempts = samples[SPEECH_END]
    replies = sorted(t for t in attempts if t is not None)
    return {**samples, SPEECH_END_P95: [replies[math.ceil(0.95 * len(replies)) - 1]] if replies else [],
            "no_reply_rate": [(len(attempts) - len(replies)) / len(attempts)] if attempts else []}


def compare(base: dict, cand: dict, override_text: str = "", mode: str | None = None) -> dict:
    """Verdict for one candidate bench against one base bench (both from `bench`)."""
    mode = mode or cand.get("login", "stub")
    rows, regressed = [], []
    base_samples, cand_samples = reply_metrics(base), reply_metrics(cand)
    for axis, (abs_m, rel_m) in AXES[mode].items():
        # Context size is a worst case, not a typical case: c6496b8 re-delivers the environment once or twice
        # after negotiation depending on a read race (13 or 16 appends for the same code), so compare maxima.
        agg = worst if axis in CONTEXT_AXES or axis == "no_reply_rate" else median
        b, c = agg(base_samples.get(axis, [])), agg(cand_samples.get(axis, []))
        if c is None and b is None and axis not in base_samples and axis not in cand_samples:
            continue  # neither bench has this axis (a bench file from an older gate version)
        if c is None:
            rows.append({"axis": axis, "base": b, "candidate": None, "limit": None, "ok": False,
                         "why": "candidate produced no measurement"})
            regressed.append(axis)
            continue
        if axis == "no_reply_rate":
            rows.append({"axis": axis, "base": b, "candidate": c, "limit": 0, "ok": c == 0})
            if c != 0:
                regressed.append(axis)
            continue
        if b is None:
            rows.append({"axis": axis, "base": None, "candidate": c, "limit": None, "ok": True,
                         "why": "base has no measurement (new axis)"})
            continue
        limit = round(b * (1 + rel_m) + abs_m, 4)
        row = {"axis": axis, "base": b, "candidate": c, "limit": limit, "ok": c <= limit}
        budget = BUDGET.get(axis)
        if budget is not None and c > budget:
            if b <= budget:
                row.update(ok=False, limit=budget, why=f"over the pre-first-turn budget {budget}")
            else:
                row["why"] = f"over budget {budget} (live release is too)"
        rows.append(row)
        if not row["ok"]:
            regressed.append(axis)
    reasons = overrides(override_text)
    verdict = "pass" if not regressed else ("override" if reasons else "fail")
    return {"gate_version": GATE_VERSION, "verdict": verdict, "login": mode, "regressed": regressed,
            "override": reasons[0] if reasons and regressed else None, "axes": rows,
            "base_release": base.get("release"), "candidate_release": cand.get("release")}


def render(result: dict) -> str:
    out = [f"latency gate ({result['login']} login): {result['verdict'].upper()}  "
           f"base={result['base_release']} candidate={result['candidate_release']}"]
    for r in result["axes"]:
        mark = "ok  " if r["ok"] else "SLOW"
        out.append(f"  {mark} {r['axis']:24} base {r['base']}  candidate {r['candidate']}  limit {r['limit']}"
                   + (f"  ({r['why']})" if r.get("why") else ""))
    if result["verdict"] == "fail":
        out.append("  refused: slower than the live release. Fix it, or state why in a commit/PR line "
                   "`latency-regression-ok: <reason>`.")
    elif result["verdict"] == "override":
        out.append(f"  allowed by latency-regression-ok: {result['override']}")
    return "\n".join(out)


# ----------------------------------------------------------------------------- bench (runs inside one release)

def _jwt(exp: float) -> str:
    enc = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b"=").decode()
    return ".".join([enc({"alg": "none"}), enc({"exp": int(exp), "https://api.openai.com/auth": {
        "chatgpt_account_id": "bench-account"}}), "bench"])


def _stub_login(root: Path, cost: float) -> dict:
    """A fake Hermes install: `hermes --print-runtime-command` names this Python; hermes_bootstrap costs `cost` s."""
    agent = root / "hermes-agent"
    (agent / "hermes_cli").mkdir(parents=True)
    (agent / "hermes_bootstrap.py").write_text(f"import time\ntime.sleep({cost!r})  # the measured import cost\n")
    (agent / "hermes_cli/__init__.py").write_text("")
    (agent / "hermes_cli/profiles.py").write_text("def resolve_profile_env(profile):\n    return '/nonexistent'\n")
    (agent / "hermes_cli/auth.py").write_text(
        "import time\nfrom latency_gate_token import token\n"
        "def resolve_codex_runtime_credentials(**kw):\n"
        "    return {'provider': 'openai-codex', 'base_url': 'https://chatgpt.com/backend-api/codex',\n"
        "            'api_key': token(time.time() + 3600), 'source': 'singleton'}\n")
    (agent / "latency_gate_token.py").write_text(
        "import base64, json\n"
        "def token(exp):\n"
        "    enc = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b'=').decode()\n"
        "    return '.'.join([enc({'alg': 'none'}), enc({'exp': int(exp), 'https://api.openai.com/auth': {\n"
        "        'chatgpt_account_id': 'bench-account'}}), 'bench'])\n")
    bin_dir = root / "bin"
    bin_dir.mkdir()
    hermes = bin_dir / "hermes"
    hermes.write_text(f"#!{sys.executable} -I\nimport json, sys\n"
                      f"if '--print-runtime-command' in sys.argv:\n    print(json.dumps([{sys.executable!r}]))\n"
                      "else:\n    sys.exit(2)\n")
    hermes.chmod(0o755)
    codex = root / "codex"
    codex.mkdir()
    (codex / "auth.json").write_text(json.dumps({"auth_mode": "chatgpt", "tokens": {
        "access_token": _jwt(time.time() + 3600), "account_id": "bench-account"}}))
    return {"HERMES_BIN": str(hermes), "HERMES_AGENT_SOURCE": str(agent), "CODEX_HOME": str(codex),
            "Z0LIVE_OPENAI_HERMES_PROFILE": "bench", "HOME": str(root / "home"),
            "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}"}


APPEND_TYPES = ("session.context.append", "delegation.context.append", "conversation.item.create")


def pre_turn_context(events) -> tuple[int, int]:
    """(appends, UTF-8 text bytes) the primary leg sends over the data channel before the caller's first turn
    (trace context.sent, turn_id 0). Server-side instructions (signaling.session, session.update) are not counted.
    11-29 c6496b8: 28 appends, 12.8 KB, and real GPT-Live then answered 0/5 synthetic first turns (t_b940a112)."""
    n = size = 0
    for e in events:
        if (e.get("ev") == "context.sent" and e.get("turn_id") == 0 and e.get("leg", "primary") == "primary"
                and e.get("type") in APPEND_TYPES):
            n += 1
            size += sum(len(str(t).encode()) for t in e.get("texts") or [])
    return n, size


def _trace_events(trace_dir: Path, call_id: str) -> list[dict]:
    out = []
    for path in glob.glob(str(trace_dir / "*" / f"*{call_id}*.jsonl")):
        with open(path, errors="replace") as f:
            for line in f:
                try:
                    out.append(json.loads(line))
                except ValueError:
                    continue
    return out


def _trace_times(trace_dir: Path, call_id: str) -> dict:
    events = _trace_events(trace_dir, call_id)
    first = {}
    for e in events:
        name = e.get("ev")
        if name == "rx":
            name = f"rx:{e.get('src')}:{e.get('type')}"
        first.setdefault(name, e.get("t"))
    start = first.get("call.start")
    rel = lambda k: round(first[k] - start, 4) if start is not None and first.get(k) is not None else None
    n, size = pre_turn_context(events)
    return {"start_to_signaling_s": rel("signaling.request"), "start_to_negotiated_s": rel("call.negotiated"),
            "start_to_provider_ready_s": rel("rx:provider:session.started"),
            "pre_turn_context_events": n, "pre_turn_context_bytes": size}


async def _settle(trace_dir: Path, call_id: str, quiet: float = 0.5, cap: float = 8.0):
    """Wait for the provider's session.started and then for the startup context flush to go quiet, so the
    pre-first-turn context is complete before the call is closed (control-plane talk-ready, not audible voice)."""
    import asyncio
    deadline, last, seen = time.monotonic() + cap, 0.0, None
    while time.monotonic() < deadline:
        events = _trace_events(trace_dir, call_id)
        started = any(e.get("ev") == "rx" and e.get("type") == "session.started" for e in events)
        count = sum(1 for e in events if e.get("ev") == "context.sent")
        if started:
            if count != seen:
                seen, last = count, time.monotonic()
            elif time.monotonic() - last >= quiet:
                return
        await asyncio.sleep(0.05)


async def _bench(release: Path, login: str, calls: int, work: Path) -> dict:
    from aiohttp import ClientSession, ClientTimeout, web
    from aiohttp.test_utils import TestServer
    from aiortc import AudioStreamTrack, RTCConfiguration, RTCPeerConnection, RTCSessionDescription

    peers, tasks = [], []

    async def auth(request):
        return web.json_response({"user_id": "bench", "provider": "bench"})

    async def signal(request):
        data = await request.json()
        peer = RTCPeerConnection(RTCConfiguration(iceServers=[]))
        peers.append(peer)
        peer.addTrack(AudioStreamTrack())

        @peer.on("datachannel")
        def channel(ch):
            # On the answering side the channel arrives already open, so greet at once (an "open" handler never
            # fires): the adapter flushes its startup context on session.started, like the real endpoint.
            def started():
                ch.send(json.dumps({"type": "session.started", "session": {"id": "bench"}}))
            if ch.readyState == "open":
                started()
            else:
                ch.on("open", started)

        await peer.setRemoteDescription(RTCSessionDescription(sdp=data["sdp"], type="offer"))
        await peer.setLocalDescription(await peer.createAnswer())
        return web.Response(status=201, text=peer.localDescription.sdp, content_type="application/sdp")

    fake = web.Application()
    fake.router.add_get("/api/auth/me", auth)
    fake.router.add_post("/signal", signal)
    fake_server = TestServer(fake)
    await fake_server.start_server()

    adapter = release / "voice-adapter"
    sys.path.insert(0, str(adapter))
    os.chdir(adapter)
    import mobile_live as live  # noqa: E402 - the release under test

    live.UPSTREAM = str(fake_server.make_url("/")).rstrip("/")
    live.SIGNALING = str(fake_server.make_url("/signal"))
    trace_dir = Path(os.environ["HERMES_MOBILE_VOICE_TRACE_DIR"])
    app = live.make_app()
    server = TestServer(app)
    await server.start_server()
    samples = {k: [] for k in ("ready_s", "status_s", "session_post_s", "start_to_signaling_s", "start_to_negotiated_s",
                               "start_to_provider_ready_s", "pre_turn_context_events", "pre_turn_context_bytes")}
    errors = []
    headers = {"Authorization": "Bearer bench"}
    try:
        async with ClientSession(timeout=ClientTimeout(total=70)) as http:
            t0 = time.monotonic()
            async with http.get(server.make_url("/_z0live/ready")) as r:  # what rolling_restart waits for
                await r.read()
                samples["ready_s"].append(round(time.monotonic() - t0, 4) if r.status == 200 else None)
            for _ in range(calls):
                t0 = time.monotonic()
                async with http.get(server.make_url("/api/audio/voice-live/status"), headers=headers) as r:
                    available = (await r.json()).get("available")
                samples["status_s"].append(round(time.monotonic() - t0, 4))
                if not available:
                    errors.append("status: not available")
                phone = RTCPeerConnection(RTCConfiguration(iceServers=[]))
                peers.append(phone)
                phone.addTrack(AudioStreamTrack())
                phone.createDataChannel("oai-events")
                await phone.setLocalDescription(await phone.createOffer())
                t0 = time.monotonic()
                async with http.post(server.make_url("/api/audio/voice-live/session"), headers=headers,
                                     json={"sdp": phone.localDescription.sdp, "history": []}) as r:
                    body = await r.json()
                samples["session_post_s"].append(round(time.monotonic() - t0, 4))
                call_id = (body.get("session") or {}).get("id")
                answer = (body.get("transport") or {}).get("sdp")
                if answer:  # the phone takes the answer, so both legs connect like a real call
                    await phone.setRemoteDescription(RTCSessionDescription(sdp=answer, type="answer"))
                if r.status != 200 or not call_id:
                    errors.append(f"session: HTTP {r.status}")
                    continue
                await _settle(trace_dir, call_id)
                if os.environ.get("Z0LIVE_BENCH_DEBUG"):  # event names and timings only, for bench debugging
                    print(json.dumps([[round(e.get("t") or 0, 3), e.get("ev"), e.get("src"), e.get("type"),
                                       e.get("state"), e.get("error"), e.get("reason")] for e in _trace_events(trace_dir, call_id)]),
                          file=sys.stderr)
                for k, v in _trace_times(trace_dir, call_id).items():
                    samples[k].append(v)
                call = app["manager"].calls.get(call_id)
                if call:
                    await call.close("bench")
    finally:
        await server.close()
        await asyncio_gather_close(peers)
        await fake_server.close()
    return {"gate_version": GATE_VERSION, "release": release.name, "login": login, "calls": calls,
            "rev": getattr(live, "ADAPTER_REV", None), "samples": samples, "errors": errors,
            "medians": {k: median(v) for k, v in samples.items()}, "host": os.uname().nodename}


LOGIN_ENV = ("PATH", "HERMES_BIN", "HERMES_AGENT_SOURCE", "CODEX_HOME", "Z0LIVE_OPENAI_HERMES_PROFILE",
             "Z0LIVE_PRIMARY_HOST_PROFILE", "Z0LIVE_CODEX_CLI_FALLBACK")


def slot_login_env(plist: Path | None = None) -> dict:
    """The live voice slot's own login settings (its LaunchAgent), so --login real runs the helper the slot runs."""
    import plistlib
    plist = plist or Path(os.environ.get("Z0LIVE_SLOT_PLIST",
                                         str(Path.home() / "Library/LaunchAgents/com.zer0.z0live.voice.plist")))
    try:
        env = plistlib.loads(plist.read_bytes()).get("EnvironmentVariables") or {}
    except (OSError, ValueError):
        return {}
    return {k: str(env[k]) for k in LOGIN_ENV if k in env}


async def asyncio_gather_close(peers):
    import asyncio
    await asyncio.gather(*(p.close() for p in peers), return_exceptions=True)


def bench_main(a) -> int:
    release = Path(a.release).resolve(strict=True)
    with tempfile.TemporaryDirectory(prefix="latency-gate-") as tmp:
        result = measure(release, a.login, a.calls, a.axis, Path(tmp))
    text = json.dumps(result, indent=1)
    if a.out:
        Path(a.out).write_text(text + "\n")
    else:
        print(text)
    return 0 if not result["errors"] else 3


def measure(release, login, calls, group, work):
    import asyncio

    env = {"HERMES_MOBILE_VOICE_TRACE_DIR": str(work / "traces"), "HERMES_VOICE_ENGINE": "gpt-live",
           "Z0LIVE_GUEST": "off", "HERMES_VOICE_HANDOFF": "off", "HERMES_MOBILE_VOICE_CHAT": "0",
           "Z0LIVE_CROSS_BRIEF": "0", "VOICE_WARM_HAIKU": "0", "HERMES_MOBILE_VOICE_LANES": "0",
           "HERMES_MOBILE_VOICE_DRAIN": "0", "Z0LIVE_DESKTOP": str(release / "desktop"),
           "Z0LIVE_VOICE_APPROVALS": "0", "HERMES_MOBILE_VOICE_CLIENT_DELEGATION": "1"}
    if group != "callstart":
        env.update(HOME=str(work), HERMES_HOME=str(work / "hermes"), Z0LIVE_DATA=str(work / "data"),
                   Z0LIVE_CONDUCTOR=str(work), Z0LIVE_TIERS="on", HERMES_MOBILE_VOICE_CLIENT_DELEGATION="0")
    elif login == "stub":
        env.update(_stub_login(work, STUB_LOGIN_COST))
        Path(env["HOME"]).mkdir()
    else:
        env.update(slot_login_env())
        os.environ.pop("HERMES_HOME", None)  # the helper picks the profile's home itself; never the caller's
    os.environ.update(env)
    if group == "callstart":
        return asyncio.run(_bench(release, login, calls, work))

    sys.path.insert(0, str(Path(__file__).resolve().parent / "bench"))
    from latency_replay import replay
    adapter = release / "voice-adapter"
    sys.path.insert(0, str(adapter))
    os.chdir(adapter)
    import mobile_live as live
    values = asyncio.run(replay(live, group, calls, work, _trace_events))
    samples = {axis: list(columns) for axis, columns in zip(REPLAY_SAMPLES[group], zip(*values))}
    return {"release": release.name, "rev": live.ADAPTER_REV, "login": login, "samples": samples, "errors": []}


# ----------------------------------------------------------------------------- gate (orchestrates two benches)

def release_python(directory: Path) -> str:
    venv = directory / "voice-adapter/.venv/bin/python"
    return str(venv) if os.access(venv, os.X_OK) else sys.executable


def run_bench(directory: Path, login: str, calls: int, out: Path, group: str) -> dict:
    # A fresh process per release: each imports its own mobile_live with its own venv, like its voice slot.
    cmd = [release_python(directory), "-B", str(Path(__file__).resolve()), "bench", "--release", str(directory),
           "--login", login, "--calls", str(calls), "--out", str(out), "--axis", group]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
    if proc.returncode not in (0, 3) or not out.exists():
        tail = (proc.stderr or "").strip().splitlines()[-5:]
        raise RuntimeError(f"bench of {directory.name} failed (exit {proc.returncode}): " + " | ".join(tail))
    result = json.loads(out.read_text())
    expected = REPLAY_SAMPLES.get(group, AXES[login].keys() - REPLAY_MARGINS.keys())
    for axis in expected:
        values = result["samples"].get(axis, [])
        if len(values) != calls or any(
            not (v is None and group == "ttfw") and (not isinstance(v, (int, float)) or not math.isfinite(v))
            for v in values
        ):
            raise RuntimeError(f"{directory.name}: incomplete {axis} measurement")
    return result


def merge(benches: list[dict]) -> dict:
    out = dict(benches[0])
    out["samples"] = {}
    for bench in benches:
        for axis, samples in bench["samples"].items():
            out["samples"].setdefault(axis, []).extend(samples)
    out["errors"] = [e for b in benches for e in b["errors"]]
    out["medians"] = {k: median(v) for k, v in out["samples"].items()}
    return out


def commit_messages(repo: Path | None, base: str | None, cand: str | None) -> str:
    if not (repo and base and cand):
        return ""
    proc = subprocess.run(["git", "-C", str(repo), "log", "--format=%B", f"{base}..{cand}"],
                          capture_output=True, text=True)
    return proc.stdout if proc.returncode == 0 else ""


def gate_main(a) -> int:
    base_dir, cand_dir = Path(a.base_dir).resolve(strict=True), Path(a.candidate_dir).resolve(strict=True)
    bases, cands = [], []
    try:
        with tempfile.TemporaryDirectory(prefix="latency-gate-run-") as tmp:
            work = Path(tmp)
            for i in range(a.rounds):  # interleaved so host load hits both sides alike
                for group in a.axes:
                    bases.append(run_bench(base_dir, a.login, a.calls, work / f"base-{i}-{group}.json", group))
                    cands.append(run_bench(cand_dir, a.login, a.calls, work / f"cand-{i}-{group}.json", group))
    except (RuntimeError, OSError, ValueError, subprocess.TimeoutExpired) as exc:
        print(f"latency gate: REFUSED, could not measure: {exc}", file=sys.stderr)
        if a.receipt:
            Path(a.receipt).write_text(json.dumps({"gate_version": GATE_VERSION, "verdict": "fail", "login": a.login,
                                                   "regressed": ["unmeasured"], "why": str(exc)[:400],
                                                   "base_release": base_dir.name,
                                                   "candidate_release": cand_dir.name}, indent=1) + "\n")
        return 2
    base, cand = merge(bases), merge(cands)
    text = commit_messages(Path(a.repo) if a.repo else None, a.base_rev, a.candidate_rev)
    if a.override_text and Path(a.override_text).exists():
        text += "\n" + Path(a.override_text).read_text()
    result = compare(base, cand, text, a.login)
    if cand["errors"]:
        result["verdict"], result["why"] = "fail", "candidate bench errors: " + "; ".join(sorted(set(cand["errors"])))
    result.update(at=time.strftime("%Y-%m-%dT%H:%M:%S%z"), base_medians=base["medians"],
                  candidate_medians=cand["medians"], candidate_rev=cand.get("rev"))
    print(render(result))
    if result.get("why"):
        print("  " + result["why"])
    if a.receipt:
        Path(a.receipt).write_text(json.dumps(result, indent=1) + "\n")
    if a.store:
        store = Path(a.store)
        store.mkdir(parents=True, exist_ok=True)
        for bench in (base, cand):
            (store / f"{bench['release']}-{a.login}.json").write_text(json.dumps(bench, indent=1) + "\n")
        (store / f"gate-{base['release']}-to-{cand['release']}-{a.login}.json").write_text(
            json.dumps(result, indent=1) + "\n")
    return 0 if result["verdict"] in ("pass", "override") else 1


def compare_main(a) -> int:
    base, cand = json.loads(Path(a.base).read_text()), json.loads(Path(a.candidate).read_text())
    text = Path(a.override_text).read_text() if a.override_text else ""
    result = compare(base, cand, text)
    print(render(result))
    if a.receipt:
        Path(a.receipt).write_text(json.dumps(result, indent=1) + "\n")
    return 0 if result["verdict"] in ("pass", "override") else 1


# ----------------------------------------------------------------------------- receipts (rolling_restart reads)

RECEIPTS = ("stub", "real")


def receipt_path(receipts_root: Path, release: Path, login: str) -> Path:
    return receipts_root / release.name / f".latency-gate-{login}.json"


def check_receipts(release: Path, live_release: Path | None, *, receipts_root: Path) -> str | None:
    """None when `release` passed the gate against the live release for every login mode; else why not."""
    for login in RECEIPTS:
        path = receipt_path(receipts_root, release, login)
        try:
            r = json.loads(path.read_text())
        except (OSError, ValueError):
            return f"{release.name} has no latency gate receipt ({path.name}); deploy with deploy/macos/release.sh"
        if r.get("verdict") not in ("pass", "override"):
            return f"{release.name} failed the latency gate ({login}): slower on {', '.join(r.get('regressed') or [])}"
        if r.get("candidate_release") != release.name:
            return f"{path.name} belongs to {r.get('candidate_release')}, not {release.name}"
        if live_release is not None and r.get("base_release") != live_release.name:
            return (f"{release.name}'s latency receipt was measured against {r.get('base_release')}, but "
                    f"{live_release.name} is live; rerun release.sh")
    return None


# ----------------------------------------------------------------------------- post-roll watch (real traces)

def adapter_rev(release: Path) -> str:
    return hashlib.sha1((release / "voice-adapter/mobile_live.py").read_bytes()).hexdigest()[:12]


def trace_row(path: str) -> dict | None:
    """Start timings of one real call trace (profile tek), or None for test/probe traces."""
    first, head, context = {}, None, []
    try:
        with open(path, errors="replace") as f:
            for line in f:
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                if e.get("ev") == "context.sent":
                    context.append(e)
                if head is None:
                    head = e
                    if e.get("ev") != "call.created" or e.get("profile") != "tek":
                        return None
                name = e.get("ev")
                if name == "rx":
                    name = "rx:" + str(e.get("type"))
                if name not in first:
                    first[name] = (e.get("t"), e.get("wall"))
    except OSError:
        return None
    if head is None or "call.start" not in first:
        return None
    t0 = first["call.start"][0]
    rel = lambda k: round(first[k][0] - t0, 3) if k in first else None
    return {"file": os.path.basename(path), "rev": head.get("rev"), "wall": first["call.start"][1],
            "start_to_signaling_s": rel("signaling.request"),
            "start_to_unmute_s": rel("rx:session.input_audio.unmute"),
            **dict(zip(("pre_turn_context_events", "pre_turn_context_bytes"), pre_turn_context(context))),
            "closed": "call.closed" in first, "age_s": round(time.time() - os.path.getmtime(path), 1)}


def real_calls(root: Path) -> list[dict]:
    rows = [trace_row(p) for p in sorted(glob.glob(str(root / "*" / "*.jsonl")))]
    return sorted((r for r in rows if r), key=lambda r: r["wall"] or 0)


def watch_verdict(baseline: list[dict], call: dict) -> dict:
    """Roll back when the new release's first real call is slower than every recent call of the old one by more
    than the axis margin (one call is noisy: the bar is the old release's worst recent call plus a margin)."""
    rows, slow = [], []
    for axis, margin in WATCH_AXES.items():
        prior = [r[axis] for r in baseline if r.get(axis) is not None]
        value = call.get(axis)
        if value is None or not prior:
            rows.append({"axis": axis, "value": value, "limit": None, "ok": True, "why": "not measured"})
            continue
        limit = round(max(prior) + margin, 3)
        ok = value <= limit
        rows.append({"axis": axis, "value": value, "base_median": median(prior), "limit": limit, "ok": ok})
        if not ok:
            slow.append(axis)
    return {"verdict": "rollback" if slow else "keep", "slow": slow, "axes": rows, "call": call["file"],
            "baseline_calls": [r["file"] for r in baseline]}


def baseline_for(calls: list[dict], since: float, previous_rev: str | None) -> list[dict]:
    before = [c for c in calls if (c["wall"] or 0) < since and c.get("start_to_signaling_s") is not None]
    same = [c for c in before if c["rev"] == previous_rev]
    return (same or before)[-WATCH_BASELINE_CALLS:]


def rollback(previous: Path, release: Path, log) -> bool:
    slots = Path.home() / ".local/share/z0live/voice-slots"
    route = json.loads((slots / "route.json").read_text())
    active = (slots / f"release-{route['active']}").resolve()
    if active != release.resolve() or route.get("phase") != "steady":
        log({"event": "rollback_skipped", "why": f"active release is {active.name} ({route.get('phase')}), not ours"})
        return False
    # This release's own roller (it has the rollback exemption and the patient active-slot probe); the previous
    # release is still pinned on the spare slot with its venv, so this is a start + route flip + drain.
    env = dict(os.environ, Z0LIVE_LATENCY_ROLLBACK=str(previous.resolve()))
    proc = subprocess.run([str(release / "deploy/macos/rolling-restart.sh"), str(previous)], env=env,
                          capture_output=True, text=True, timeout=600)
    log({"event": "rolled_back" if proc.returncode == 0 else "rollback_failed", "to": previous.name,
         "exit": proc.returncode, "out": (proc.stdout + proc.stderr)[-400:]})
    return proc.returncode == 0


def watch_main(a) -> int:
    release, previous = Path(a.release).resolve(strict=True), Path(a.previous).resolve(strict=True)
    root = Path(a.traces).expanduser()
    since = a.since if a.since is not None else time.time()
    new_rev, old_rev = a.rev or adapter_rev(release), adapter_rev(previous)
    deadline = time.time() + a.hours * 3600
    log_path = Path(a.log).expanduser() if a.log else None

    def log(event):
        event = {"at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "release": release.name, "previous": previous.name,
                 **event}
        line = json.dumps(event)
        print(line, flush=True)
        if log_path:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            with log_path.open("a") as f:
                f.write(line + "\n")

    log({"event": "watching", "rev": new_rev, "previous_rev": old_rev, "since": since})
    while True:
        calls = real_calls(root)
        mine = [c for c in calls if (c["wall"] or 0) >= since and c["rev"] == new_rev]
        # The first call decides once its start is measurable: unmute seen, or closed, or 60 s old.
        ready = [c for c in mine if c["start_to_signaling_s"] is not None
                 and (c["start_to_unmute_s"] is not None or c["closed"] or c["age_s"] > 60 or a.once)]
        if ready:
            base = baseline_for(calls, since, old_rev)
            result = watch_verdict(base, ready[0])
            log({"event": "verdict", **result})
            if result["verdict"] == "rollback" and not a.dry_run:
                return 0 if rollback(previous, release, log) else 4
            return 1 if result["verdict"] == "rollback" else 0
        if a.once or time.time() > deadline:
            log({"event": "no_call", "why": "no real call on this release before the deadline"})
            return 0
        time.sleep(a.poll)


def axis_groups(value):
    groups = value.split(",")
    if len(set(groups)) != len(groups) or any(group not in GROUPS for group in groups):
        raise argparse.ArgumentTypeError(f"expected unique comma-separated groups from {','.join(GROUPS)}")
    return groups


def positive_int(value):
    number = int(value)
    if number <= 0:
        raise argparse.ArgumentTypeError("must be positive")
    return number


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("bench")
    b.add_argument("--release", required=True)
    b.add_argument("--login", choices=("stub", "real"), default="stub")
    b.add_argument("--calls", type=positive_int, default=5)
    b.add_argument("--axis", choices=GROUPS, default="callstart")
    b.add_argument("--out")
    c = sub.add_parser("compare")
    c.add_argument("base")
    c.add_argument("candidate")
    c.add_argument("--override-text")
    c.add_argument("--receipt")
    g = sub.add_parser("gate")
    g.add_argument("--base-dir", required=True)
    g.add_argument("--candidate-dir", required=True)
    g.add_argument("--login", choices=("stub", "real"), default="stub")
    g.add_argument("--calls", type=positive_int, default=5)
    g.add_argument("--rounds", type=positive_int, default=2)
    g.add_argument("--axes", type=axis_groups, default=GROUPS, help="comma-separated groups (default: %(default)s)")
    g.add_argument("--repo")
    g.add_argument("--base-rev")
    g.add_argument("--candidate-rev")
    g.add_argument("--override-text", help="file with the PR body (CI) or any extra reason text")
    g.add_argument("--receipt")
    g.add_argument("--store", help="directory that keeps every bench (the live release's numbers stay on record)")
    w = sub.add_parser("watch")
    w.add_argument("--release", required=True)
    w.add_argument("--previous", required=True)
    w.add_argument("--traces", default=os.environ.get("HERMES_MOBILE_VOICE_TRACE_DIR",
                                                      "~/.local/share/z0live/voice-traces"))
    w.add_argument("--since", type=float)
    w.add_argument("--rev", help="trace rev of the release (default: sha1 of its mobile_live.py)")
    w.add_argument("--hours", type=float, default=72)
    w.add_argument("--poll", type=float, default=2.0)
    w.add_argument("--once", action="store_true", help="decide from the traces present now, then exit")
    w.add_argument("--dry-run", action="store_true", help="report the verdict, never roll back")
    w.add_argument("--log")
    a = ap.parse_args(argv)
    return {"bench": bench_main, "compare": compare_main, "gate": gate_main, "watch": watch_main}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())
