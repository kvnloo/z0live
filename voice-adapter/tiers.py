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
from dataclasses import dataclass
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


@dataclass(frozen=True)
class Role:
    name: str
    brief: str
    needed: re.Pattern | None  # the asks this role serves; None marks the critic, which joins every split ask


# One role per lane, so lanes cover different facets of an ask instead of racing one prompt. Order is priority
# when a tier has fewer lanes than the ask has facets.
ROLES = (
    Role("live-state reader", "read the current game scene, mode, sensors, screen or TV from the live observations",
         re.compile(r"\b(?:screen|TV|dashboard|game|scene|camera|view|mode|tracking|immersive|"
                    r"full.?screen|app|phone|display)\b", re.I)),
    Role("diagnoser", "explain why something is failing from the readouts; name what is unknown instead of guessing a cause",
         re.compile(r"\b(?:why|not working|isn'?t|doesn'?t|don'?t|can'?t|won'?t|broken|stuck|stall\w*|slow|laggy|"
                    r"lag|bottleneck|wrong|fail\w*|error|mapping|following)\b", re.I)),
    Role("cards/lanes checker", "read card, lane, worker, approval and work status; never invent an ETA",
         re.compile(r"\b(?:cards?|lanes?|tasks?|work|ETA|running|status|progress|approv\w*|merge\w*|PRs?|bots?|"
                    r"workers?|agents?|research|harness|concurrency|t_[0-9a-f]{8})\b", re.I)),
    Role("history recall", "recall the owner's earlier asks and decisions from the recent turns; they are not current state",
         re.compile(r"\b(?:earlier|before|previous\w*|remember|last time|you said|I said|asked|history|again|"
                    r"still|keep|you were|what do they|cut you off)\b", re.I)),
    Role("critic", "assume the obvious answer may be wrong; keep only what the evidence supports and prefer a deferral "
         "over a guess", None),
)
FACETS, CRITIC = ROLES[:-1], ROLES[-1]


def roles_for(request: str) -> list:
    """The roles an ask needs: one per facet it touches, plus the critic. Empty for a general ask."""
    roles = [r for r in FACETS if r.needed.search(request or "")]
    return roles + [CRITIC] if roles else []


def plan(request: str, bindings: list) -> list:
    """Size the lanes to the ask: [(binding, role)], one lane per role from roles_for, up to the tier's own lanes.
    A general ask keeps every lane racing the plain prompt (role None), because a general answer is fastest as a
    race. Router lanes are third-party: they never get a role and always stay."""
    routers = [b for b in bindings if is_router(b)]
    own = [b for b in bindings if not is_router(b)]
    roles = roles_for(request)
    lanes = list(zip(own, roles)) if roles else [(b, None) for b in own]
    return lanes + [(b, None) for b in routers]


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


# A held fast answer with nothing else said (200328 t=469): slower tiers may speak for it this long, then this line.
RESCUE_WAIT = 6.0
# Contains live_status.UNVERIFIED_ANSWER: test_n216_replay's refusal marker (asserted in test_tier_rescue).
NO_RECORD = "I couldn't verify the answer from the records. Checking."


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
          "asks for an action, a screen, TV, phone or device check, or live data such as weather, news, status or the "
          "state of his builds, installs, IP addresses, services or settings, Hermes does that work with tools and is "
          "already on it: reply ACK: then one short sentence that restates what he asked and says Hermes will report "
          "back, then at most one true sentence of context from below. An ACK has no numbers and never says anything "
          "started, finished, worked or was found. Never say you or Hermes can't see or control his screen, TV, phone "
          "or apps, and never tell him to do the step himself. Reply exactly SKIP only for a personal fact that is not "
          "in the context. Never invent numbers or claim something worked. Exception: when the context "
          "below includes 'Live TV agent jobs' or what his TV shows, that IS live data: answer questions about background jobs, "
          "lane results and the TV screen from it, naming how old a result is.")
ACK = re.compile(r"^\W*ACK\s*:\s*(.*)$", re.I | re.S)
# An ACK is a promise to report, never a result: no digits, no done/started/found words.
ACK_CLAIMS = re.compile(r"\d|\b(?:done|finished|completed|fixed|started|launched|installed|deployed|found|worked|"
                        r"verified|confirmed|running|operational|ready)\b", re.I)


def ack_of(text: str):
    """None when `text` is not an ACK. Else its one safe spoken line, or '' when it claims work or hands the step back."""
    m = ACK.match(text or "")
    if not m:
        return None
    line = " ".join(m.group(1).split())
    return line if line and len(line) <= MAX_SPOKEN and not ACK_CLAIMS.search(line) and not HANDOFF.search(line) else ""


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
# 12-06: the bare "vllm-sr/turbo" alias cascades onto slow NIM reasoning models; the default pins Groq gpt-oss-20b
# (Z0LIVE_SR_FAST_MODEL overrides it).
SR_FAST = {"provider": "custom", "model": os.environ.get("Z0LIVE_SR_FAST_MODEL", "vllm-sr/b/groq-gpt-oss-20b")}
SR_MODES = ("turbo", "ultra")
# What the owner can say to set the call's own lane mode (Call.turbo_mode): the whole utterance, not a sentence that
# merely mentions turbo ("what is turbo mode", "my turbo charger"). Normal wins when both appear.
_LEAD = r"(?:(?:hey|ok|okay|please|can you|could you|let'?s|go|go to|switch to|turn on|enable|use|put (?:us|it) in),?\s+)*"
_TURBO = re.compile(r"^\W*" + _LEAD + r"(turbo|ultra)(?:\s+turbo)?(?:\s+mode)?(?:\s+please)?\W*$", re.I)
_NORMAL = re.compile(r"^\W*(?:please\s+)?(?:normal\s+mode|(?:back\s+to|go\s+to|switch\s+to)\s+normal(?:\s+mode)?|"
                     r"(?:turn\s+off|stop|disable|exit|leave|end|cancel)\s+(?:the\s+)?(?:turbo|ultra)(?:\s+turbo)?(?:\s+mode)?)"
                     r"(?:\s+please)?\W*$", re.I)


def turbo_command(text: str) -> str | None:
    """The lane mode one spoken utterance asks for: "turbo", "ultra", "normal", or None when it is not a mode command.
    Pure text rules; the caller decides whose words are allowed to use it."""
    text = " ".join(str(text or "").split())
    if not text or len(text) > 60:
        return None
    if _NORMAL.match(text):
        return "normal"
    hit = _TURBO.match(text)
    return hit.group(1).casefold() if hit else None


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


def inventory(cfg):
    counts = {}
    for bindings in cfg.values():
        for binding in bindings:
            model = binding["model"]
            counts[model] = counts.get(model, 0) + 1
    return counts


def voice_inventory_text(cfg):
    counts = inventory(cfg)
    mix = ", ".join(f"{n} {model}" for model, n in counts.items())
    return (f"{sum(counts.values())} voice answer lanes attached" + (f": {mix}." if mix else ".")
            + " Voice lanes race on requests; background TV agent jobs are counted separately.")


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


ROUTER_MAX_TOKENS = 450
# Under MAX_SPOKEN (race() drops longer answers), so a router answer is never shaped into a rejection.
ROUTER_SHAPE = f"\nAt most 2 short sentences, under {MAX_SPOKEN} characters, plain spoken text with no markdown."


async def ask_router(http, binding, system, user, timeout):
    """A semantic-router lane (vllm-sr on the mbp, OpenAI-compatible): it picks a free upstream per request, so the
    adapter calls it directly; lane_server stays Hermes-logins only. Only lane_layout.SR_URL is allowed."""
    import time
    if not lane_layout.SR_URL or binding.get("base_url") != lane_layout.SR_URL:
        raise RuntimeError("base_url not allowed")
    began = time.monotonic()
    # reasoning_effort low + 450 tokens: Groq gpt-oss spends max_tokens on hidden reasoning first, and at 300 with the
    # default effort a spoken answer came back blank (12-06). The shaping line keeps the answer short enough to say.
    body = {"model": binding["model"], "max_tokens": ROUTER_MAX_TOKENS, "temperature": 0, "reasoning_effort": "low",
            "messages": [{"role": "system", "content": system + ROUTER_SHAPE},
                         {"role": "user", "content": user}]}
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


async def race(http, tier, bindings, context, request, *, choices=None):
    """First real answer in a tier: (text, model, first_s, errors). Empty text when none came in time."""
    head = SYSTEM.format(tier=tier)
    if choices:
        head = ("You are a read-only voice lane. Return exactly one key from the options below, or SKIP. "
                "Prefer a directly relevant sourced answer to a handoff, but never answer a change request "
                "as if a change happened. Select a handoff only when it addresses the actual request. "
                "Resolve short follow-ups from the recent turns; past claims are not proof of current state. "
                "Do not select a game observation for "
                "a Mac desktop screenshot, change, ETA, or diagnosis it cannot establish.\n" +
                "\n".join(f"{key}: {reply.text}" for key, reply in choices.items()))
    jobs, seen = {}, {}
    for binding, role in plan(request, bindings):
        model, router = binding["model"], is_router(binding)
        if router and choices:
            # R34: a router lane gets SYSTEM only (no options) and any router answer is rejected as "not a reply key"
            # below, so in choice mode it can never win. Do not send the request to a third-party host for nothing.
            continue
        if router:
            # A router lane goes to third-party free hosts: it gets the request only, never the brief, TV or call.
            prompt = SYSTEM.format(tier=tier)
        else:
            nothing = "reply SKIP." if choices else "answer the ask plainly, or ACK: it, per the rules above."
            prompt = head + (f"\nYour lane's role: {role.name}. {role.brief}. If your role has nothing to add, "
                             + nothing if role else "") + ("\n\n" + context if context else "")
        label = f"{model} ({role.name})" if role else model
        seen[label] = seen.get(label, 0) + 1
        label += f"#{seen[label]}" if seen[label] > 1 else ""
        jobs[asyncio.create_task(ask(http, binding, prompt, request, DEADLINE[tier]))] = (model, label, router)

    errors, pending = {}, set(jobs)
    try:
        while pending:
            done, pending = await asyncio.wait(pending, timeout=DEADLINE[tier] + 2, return_when=asyncio.FIRST_COMPLETED)
            if not done:
                break
            for job in done:
                model, label, router = jobs[job]
                try:
                    out = job.result()
                except Exception as exc:  # noqa: BLE001
                    errors[label] = str(exc)[:160]
                    continue
                text = out["text"]
                ack = None if choices else ack_of(text)
                if ack is not None:
                    if ack:
                        return "ACK: " + ack, model, out["first_s"], errors
                    errors[label] = "bad ack"
                    continue
                if (text and len(text) <= MAX_SPOKEN
                        and not SKIP.search(text) and not HANDOFF.search(text)):
                    if choices and (router or text.strip().lower() not in choices):
                        errors[label] = "not a reply key"
                        continue
                    return text, model, out["first_s"], errors
                errors[label] = "SKIP" if text else "empty"
    finally:
        for job in pending:
            job.cancel()
    return "", None, None, errors
