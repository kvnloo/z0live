"""Fast, medium and slow model lanes for one delegated request (the simplest working version, 11-19).

Context: every lane gets the same snapshot, the chat brief plus the call's recent turns plus the request. Lanes
keep no state of their own, so none can drift from the call. The first usable fast answer wins. Slower tiers
review it and return only a correction. The adapter decides what actually gets spoken.

Models go through lane_server.py (plain model calls). A {"provider": "local", "model": "gemma4-e4b"}
binding uses its loopback endpoint (Z0LIVE_LOCAL_BASE_URL). See docs/examples/tiers-gemma.json for an
opt-in layout. Override the tiers per call without a restart using ~/.config/z0live/tiers.json.
"""
import asyncio
import json
import os
import re
from pathlib import Path

from aiohttp import ClientTimeout

if __package__:
    from . import brief_compress, lane_layout, owner
else:
    import brief_compress
    import lane_layout
    import owner

LIVE_LANE_ABI = 1

CLAUDE = "claude-subscription-directsdk-experimental"
CODEX = "openai-codex"
# GPT: newest of each tier this ChatGPT account's Codex catalog offers (11-19: 6.2 has only sol/astra, 6.1
# terra/sol, luna is newest at 6.0; gpt-6-terra is refused for ChatGPT accounts). Measured through
# lane_server: luna 1.38 s, terra 1.49 s, sol 1.54 s for a one-sentence answer.
TIERS = {
    "fast": [{"provider": CODEX, "model": "gpt-6.1-terra"}] * 2,
    "medium": [{"provider": CLAUDE, "model": "claude-sonnet-5-5"}, {"provider": CODEX, "model": "gpt-6.2-sol"}],
    "slow": [{"provider": CLAUDE, "model": "claude-opus-5-5"}, {"provider": CODEX, "model": "gpt-6.2-sol"}],
}
DEADLINE = {"fast": 4, "medium": 15, "slow": 45}  # seconds; a tier past its deadline is no answer
FILE = Path(os.environ.get("Z0LIVE_TIERS_FILE", str(Path.home() / ".config/z0live/tiers.json")))
URL = os.environ.get("Z0LIVE_LANE_URL", "http://127.0.0.1:8646/v1/ask")
# SKIP anywhere is a skip: "I can't send that right now. SKIP" was spoken whole (slm-v1, 11-19).
SKIP = re.compile(r"(\bSKIP\b|^\W*(model guard|the hook flagged))")
MAX_SPOKEN = 220
CORRECTION = re.compile(r"^(?:(?:sorry|my mistake)[.!,:]?\s+)*correction\s*[:.,]\s*", re.I)
REVIEW = ('\n\nThe fast lane proposed the answer quoted below. If its central fact is wrong and you can '
          'give the correct fact, reply CORRECTION: followed by one short sentence. If it agrees, only adds detail, '
          'or you cannot verify a contradiction, reply exactly SKIP.\nFast answer: ')
HANDOFF = re.compile(r"\b(?:you(?:'ll| will)? (?:need|have) to|(?:I|we|Hermes) (?:can['’]t|cannot|don['’]t have access)"
                     r"[^.!?]*(?:screen|TV|phone|apps?|device)|(?:use|grab) (?:your|the) remote)\b", re.I)


def words(text):
    return re.findall(r"\w+", text.casefold())


def correction(prior, text, *, hermes=False):
    marked = CORRECTION.match(text)
    if marked:
        text = text[marked.end():].strip()
    elif not hermes:
        return ""
    else:
        shape = lambda s: re.sub(r"(?<!\w)\d+(?:\.\d+)?", "NUMBER", s).strip(" .!?").casefold()
        if shape(prior) != shape(text):
            return ""
    line = "Correction: " + text
    return line if text and words(prior) != words(text) and len(line) <= MAX_SPOKEN else ""
# v2 (11-19): v1 said "any lookup you cannot do from the text below" and Gemma 4 E4B / Qwen3.5-9B / LFM3 then
# skipped general knowledge ("What's the capital of Canada?" -> SKIP) while Haiku did not.
SYSTEM = owner.fill("You are the {tier} lane on the owner's live voice call; what you write may be spoken aloud. Answer in one or "
          "two short spoken sentences, most important fact first. Answer general knowledge, math and reasoning "
          "yourself. For the owner's own plans and facts use only the conversation and context below. If the request "
          "asks for an action, reply exactly SKIP; Hermes handles actions. Never say you or Hermes can't see or "
          "control his screen, TV, phone or apps, and never tell him to do the step himself. If you lack evidence, "
          "reply exactly SKIP. You have no tools; never claim or imply "
          "anyone started, completed or verified the action. Reply exactly SKIP when a question needs unavailable "
          "live data such as weather, news or the state of his builds, devices, installs, IP addresses, "
          "services or settings (the context below is history and can be hours old, so never state those from it); "
          "or asks a personal fact that "
          "is not in the context. Never invent numbers or claim something worked. Exception: when the context "
          "below includes 'Live TV agent jobs' or what his TV shows, that IS live data: answer questions about background jobs, "
          "lane results and the TV screen from it, naming how old a result is.")


def load() -> dict:
    """The lane layout (lane_layout.FILE, written by the z0live_lanes tool and spoken lane commands) when there is
    one; else TIERS, or the override file when it holds a valid {tier: [{provider, model}]} map (a bad edit is
    ignored). Read per request, so a layout change applies to the next request."""
    layout = lane_layout.load()
    if layout:
        return lane_layout.tiers(layout)
    try:
        cfg = json.loads(FILE.read_text())
        if isinstance(cfg, dict) and all(
                t in DEADLINE and isinstance(v, list) and all(isinstance(b, dict) and b.get("provider") and b.get("model")
                                                              for b in v) for t, v in cfg.items()):
            return cfg
    except (OSError, ValueError):
        pass
    return TIERS


CONDUCTOR_STATE = Path(os.environ.get("Z0LIVE_CONDUCTOR", str(Path.home() / ".local/share/z0live/conductor"))) / "state.json"

# Semantic-router fast lane (the owner, call 11-28: "we have hundreds of models via Semantic Router ... you're not using
# any of them"). Measured 11-28 on 12 neutral asks with this tier prompt: vllm-sr/turbo (Groq gpt-oss) 0.4 s p50
# vs luna 1.3 s / terra 1.4 s, same answers and the same SKIPs. Its hosts are third-party free tiers, so policy/RULES.md
# decides when it may run: "anything that sees the owner's message text ... runs on Claude or local models only", except
# "Turbo mode stacks ... sr:free" when the owner turns turbo on. So the router lane races only while the TV conductor is
# in turbo/ultra (his spoken switch), and gets the bare request (race() never sends it the brief, TV or call). In
# normal mode any router binding, even one written into the layout, is dropped. Z0LIVE_SR_FAST=off disables it.
SR_FAST = {"provider": "custom", "model": os.environ.get("Z0LIVE_SR_FAST_MODEL", "vllm-sr/turbo")}
SR_MODES = ("turbo", "ultra")


def conductor_mode(path: Path | None = None) -> str:
    """The TV conductor's lane mode (normal / turbo / ultra); "normal" when the state file can't be read."""
    try:
        mode = json.loads((path or CONDUCTOR_STATE).read_text()).get("mode")
    except (OSError, ValueError, AttributeError):
        return "normal"
    return mode if mode in ("normal",) + SR_MODES else "normal"


def for_request(cfg: dict, mode: str | None = None) -> dict:
    """The tiers one request races: `cfg` with the router lane added to the fast tier in turbo/ultra, and every router
    (base_url) binding removed otherwise. Never mutates `cfg`."""
    mode = conductor_mode() if mode is None else mode
    allow = bool(lane_layout.SR_URL) and mode in SR_MODES and os.environ.get("Z0LIVE_SR_FAST", "auto") != "off"
    out = {t: [b for b in bs if not is_router(b) or (allow and b.get("base_url") == lane_layout.SR_URL)]
           for t, bs in cfg.items()}
    if allow and not any(b.get("base_url") for b in out.get("fast", [])):
        out["fast"] = [dict(SR_FAST, base_url=lane_layout.SR_URL)] + list(out.get("fast", []))
    return {t: bs for t, bs in out.items() if bs}


def live_facts(now: float | None = None, path: Path | None = None) -> str:
    """What is running right now, from the TV conductor's state file: lanes running by model, and the newest finished
    lane answers. 11-27: with only the chat brief, every tier answered SKIP to "how many lanes" and "what's running"."""
    import time
    now = now or time.time()
    try:
        st = json.loads((path or CONDUCTOR_STATE).read_text())
    except (OSError, ValueError):
        return ""
    lanes = [(a, ln) for a in st.get("asks", []) for ln in a.get("lanes", [])]
    running = [ln for _, ln in lanes if ln.get("state") == "running"]
    by_model: dict[str, int] = {}
    for ln in running:
        by_model[ln.get("model") or "?"] = by_model.get(ln.get("model") or "?", 0) + 1
    done = sorted((ln for _, ln in lanes if ln.get("state") == "done" and (ln.get("card") or {}).get("summary")),
                  key=lambda ln: ln.get("t1") or 0, reverse=True)[:6]
    out = [f"Background TV agent jobs running: {len(running)}" + (" (" + ", ".join(f"{n} {m}" for m, n in by_model.items()) + ")"
                                                   if by_model else "")]
    for ln in running[:6]:
        out.append(f"- running: {ln.get('title', '')} ({ln.get('model', '')}, {int(now - (ln.get('t0') or now))} s)")
    for ln in done:
        c = ln["card"]
        out.append(f"- finished {int((now - (ln.get('t1') or now)) / 60)} min ago, {ln.get('title', '')}: {c['summary']}")
    return "Live TV agent jobs:\n" + "\n".join(out)


BRIEF_BUDGET = 2810  # C56-live-compress: halves cold lane first answer vs the 6000-char brief (bench, PR #154)


def snapshot(brief: str, exchanges, live: str = "", ledger: str = "") -> str:
    """The one context every lane sees: what is live now, the chat brief, the call's request ledger (earlier answers,
    promises, proof), then the call so far."""
    turns = "\n".join(f"{owner.LABEL if role == 'user' else 'You'}: {text}" for role, text in exchanges)
    return (f"{live}\n\n" if live else "") + \
           (f"Context from his Hermes chat:\n{brief_compress.compress_brief(brief, BRIEF_BUDGET)}\n\n" if brief else "") + \
           (f"{ledger}\n\n" if ledger else "") + \
           (f"This call so far:\n{turns}" if turns else "")


async def ask_router(http, binding, system, user, timeout):
    """A semantic-router lane (vllm-sr on the mbp, OpenAI-compatible): it picks a free upstream per request, so the
    adapter calls it directly; lane_server stays Hermes-logins only. Only lane_layout.SR_URL is allowed."""
    import time
    if not lane_layout.SR_URL or binding.get("base_url") != lane_layout.SR_URL:
        raise RuntimeError("base_url not allowed")
    began = time.monotonic()
    body = {"model": binding["model"], "max_tokens": 300, "temperature": 0,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}
    async with http.post(binding["base_url"].rstrip("/") + "/chat/completions", json=body,
                         timeout=ClientTimeout(total=timeout)) as resp:
        data = await resp.json(content_type=None)
    if resp.status != 200:
        raise RuntimeError(f"router HTTP {resp.status}")
    text = " ".join(str(((data.get("choices") or [{}])[0].get("message") or {}).get("content") or "").split())
    return {"text": text, "first_s": round(time.monotonic() - began, 3)}


def is_router(binding):
    return binding.get("provider") == "custom" or bool(binding.get("base_url"))


async def ask(http, binding, system, user, timeout):
    if is_router(binding):
        return await ask_router(http, binding, system, user, timeout)
    body = {**binding, "system": system, "user": user, "max_tokens": 300, "timeout": timeout}
    async with http.post(URL, json=body, timeout=ClientTimeout(total=timeout + 2)) as resp:
        data = await resp.json()
    if resp.status != 200:
        raise RuntimeError(data.get("error") or resp.status)
    return data


async def race(http, tier, bindings, context, request):
    """First real answer in a tier: (text, model, first_s, errors). Empty text when none came in time."""
    system = SYSTEM.format(tier=tier) + ("\n\n" + context if context else "")
    # A router lane goes to third-party free hosts: it gets the request only, never the chat brief, TV or call.
    bare = SYSTEM.format(tier=tier)
    jobs = {asyncio.ensure_future(ask(http, b, bare if is_router(b) else system, request, DEADLINE[tier])):
            b["model"] for b in bindings}
    errors, pending = {}, set(jobs)
    try:
        while pending:
            done, pending = await asyncio.wait(pending, timeout=DEADLINE[tier] + 2, return_when=asyncio.FIRST_COMPLETED)
            if not done:
                break
            for job in done:
                try:
                    out = job.result()
                except Exception as exc:  # noqa: BLE001
                    errors[jobs[job]] = str(exc)[:160]
                    continue
                if (out["text"] and len(out["text"]) <= MAX_SPOKEN
                        and not SKIP.search(out["text"]) and not HANDOFF.search(out["text"])):
                    return out["text"], jobs[job], out["first_s"], errors
                errors[jobs[job]] = "SKIP" if out["text"] else "empty"
    finally:
        for job in pending:
            job.cancel()
    return "", None, None, errors
