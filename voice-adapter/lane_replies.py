"""Speech candidates are adapter-rendered; a plain model may select a key, not write a claim."""
from collections import Counter
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import sqlite3
import time

import game_facts
import live_status
import tiers


@dataclass(frozen=True)
class Reply:
    text: str
    source: str
    kind: str = "answer"


# These describe the read lane's limits, not a promise that an action ran or was queued.
HANDOFFS = {
    "approval_details": "I don't have the approval details. Check the exact operation and scope with Hermes before approving it.",
    "approval_surface": "Showing approvals in the call needs Hermes to route them here. Read-only lanes can't change where they appear.",
    "screen_capture": "This read-only lane has no Mac desktop capture. Hermes would need a fresh screenshot to tell what's on that screen.",
    "game_input": "The game readout doesn't establish why input isn't mapping. Hermes needs to check whether the game is receiving movement before diagnosing it.",
    "game_change": "The game readout can show current state, but changing or refreshing the game needs Hermes and a fresh readback afterward.",
    "camera_change": "The sensor readout doesn't show whether the camera preview is visible or mirrored. Hermes needs to check the game view before changing it.",
    "device_capture": "USB connection alone doesn't show which camera feed reached the game. Hermes needs to check phone capture and game input separately.",
    "build_status": "The displayed game doesn't identify its Git revision or API readiness. Hermes needs to check the running server before giving a status or ETA.",
    "work_status": "I don't have a verified blocker or ETA. Hermes needs to check the current card and its dependencies before giving either.",
    "lane_launch": "Launching workers or choosing their orchestrator is a Hermes action. I haven't launched or counted a new pool.",
    "worker_target": "When you name a worker harness, I treat that as the execution target. Hermes needs to check the card to verify where the workers were actually assigned.",
    "interrupted": "I can't reconstruct speech that hadn't been delivered. Hermes can use the last completed turn to pick up the topic.",
    "tv_switch": "Switching the TV view needs Hermes. A fresh readback is needed before saying the switch worked.",
    "tv_probe": "A network check and a TV readback are different tests. Hermes needs the probe's source host and timestamps to explain the discrepancy.",
    "focus_mode": "Setting up Focus needs Hermes to change macOS settings. A read lane can't change them.",
    "dispatch_policy": "Applying a bot, sandbox or branch rule needs Hermes. Those choices don't establish which work has actually run or merged.",
    "art_work": "Generating review images or starting 3D reconstruction needs Hermes. I don't have a generation or run receipt to report.",
    "research_work": "Starting a research thread or merge queue needs Hermes. I don't have a thread or queue receipt to report.",
    "call_transfer": "A seamless app handoff would need the second app to rejoin the same call. Hermes needs to verify that capability on the installed apps.",
}

ADVICE = {
    "art_advice": "Keep the drawn silhouette, proportions and line work. Add realism in materials and lighting first, so it still reads as the same character.",
}


CARD_ID = re.compile(r"\bt_[0-9a-f]{8}\b")


def read_card(card_id):
    try:
        return next((row["status"] for row in live_status.kanban_db()()
                     if row["id"] == card_id and re.fullmatch(r"[a-z_]{1,20}", row["status"])), None)
    except (OSError, sqlite3.Error):
        return None


# A handoff listed here is offered only when the ask matches it: a lane model picked work_status for "pull up all
# running work" and for a pruning follow-up (call 200328), neither of which asked for a blocker or an ETA.
FITS = {
    "work_status": re.compile(
        r"\b(?:ETA|block(?:ed|er|ers|ing)|stuck|stall(?:ed|ing|s)?|waiting (?:on|for)|holding (?:\w+ )?up|hold-?up|"
        r"how (?:long|soon|much longer)|when(?:'s| is| are| will| can| should)|(?:done|ready|finished|merged) yet)\b",
        re.I),
}

WORK = re.compile(r"\b(?:cards?|kanban|tasks?|work|running|status|progress|lanes?|workers?|fail\w*|errors?)\b", re.I)
HERMES_ROOT = Path.home() / ".hermes"
WATCH_FAILURES = Path(os.environ.get("Z0LIVE_WATCH_FAILURES",
                                     str(Path.home() / ".local/state/z0live/watch/FAILURES.jsonl")))
STALE_S = 300


def boards(root):
    """(slug, db) for every kanban board: `default` is <root>/kanban.db, the rest <root>/kanban/boards/<slug>."""
    yield "default", root / "kanban.db"
    for db in sorted((root / "kanban" / "boards").glob("*/kanban.db")):
        if db.parent.name != "default" and not db.parent.name.startswith("_"):
            yield db.parent.name, db


def running_cards(root):
    running, unread = {}, []
    for slug, db in boards(root):
        try:
            n = sum(row["status"] == "running" for row in live_status.kanban_db(db)())
        except (OSError, sqlite3.Error):
            unread.append(slug)
            continue
        if n:
            running[slug] = n
    if unread and not running:
        return None
    total = sum(running.values())
    text = (f"Kanban has {total} {'card' if total == 1 else 'cards'} running: "
            + ", ".join(f"{n} on {slug}" for slug, n in sorted(running.items(), key=lambda kv: -kv[1])) + "."
            if total else "No kanban card is running on any board.")
    return text[:-1] + f", and I couldn't read {', '.join(unread)}." if unread else text


def top_failure(path):
    try:
        rows = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
    except (OSError, ValueError):
        return None
    causes = [r for r in rows if isinstance(r, dict) and r.get("kind") == "cause" and r.get("sig")]
    if not causes:
        return None
    sig, n = Counter(r["sig"] for r in causes).most_common(1)[0]
    last = max((r for r in causes if r["sig"] == sig), key=lambda r: r.get("wall") or 0)
    at = str(last.get("at") or "")[:5]
    return (f"The call watcher's most repeated failure is {sig.replace('-', ' ')}, logged {n} "
            f"{'time' if n == 1 else 'times'}" + (f", last at {at}." if at else "."))


def conductor_lanes(path, now):
    try:
        st = json.loads(path.read_text())
        asks = [a for a in st.get("asks", []) if any(ln.get("state") == "running" for ln in a.get("lanes", []))]
        lanes = sum(ln.get("state") == "running" for a in asks for ln in a.get("lanes", []))
        read = float(st.get("now") or 0)
    except (OSError, ValueError, AttributeError, TypeError):
        return None
    head = f"As of {time.strftime('%H:%M', time.localtime(read))}, the conductor had" if now - read > STALE_S \
        else "The conductor has"
    if not lanes:
        return f"{head} no lanes running."
    return f"{head} {lanes} {'lane' if lanes == 1 else 'lanes'} running on {len(asks)} {'ask' if len(asks) == 1 else 'asks'}."


def work_facts(request, root=None, failures=None, conductor=None, now=None):
    """Live work readings for a work question, {key: sentence}: running cards per board, the call watcher's most
    repeated failure signature and the conductor's running lanes. A reader that fails adds no key."""
    if not WORK.search(request or ""):
        return {}
    conductor = conductor or live_status.Sources().conductor
    found = {"running_cards": running_cards(root or HERMES_ROOT), "top_failure": top_failure(failures or WATCH_FAILURES),
             "conductor_lanes": conductor_lanes(conductor, now or time.time())}
    return {key: text for key, text in found.items() if text}


WORK_SOURCES = {"running_cards": "kanban boards", "top_failure": "call watch FAILURES.jsonl",
                "conductor_lanes": "conductor state"}


def choices(cfg, facts, source, tv=None, card=None, work=None, request="", said=()):
    """The reply menu for one ask. A handoff is offered only when it fits the ask (FITS), and a line this call has
    already spoken (`said`) is never offered again."""
    out = {key: Reply(text, source) for key, text in facts.items()}
    out.update({key: Reply(text, WORK_SOURCES[key]) for key, text in (work or {}).items()})
    if tv and (page := game_facts.value(tv.get("page"))):
        out["tv_page"] = Reply(f"The TV dashboard reports its current page is {page.rstrip('.')}.", "tv /api/now")
    if card:
        out["card_status"] = Reply(f"Kanban marks that card {card.replace('_', ' ')}.", "kanban board")
    out["voice_inventory"] = Reply(tiers.voice_inventory_text(cfg), "effective voice layout")
    out.update({key: Reply(text, "read-only lane boundary", "deferral") for key, text in HANDOFFS.items()
                if key not in FITS or FITS[key].search(request or "")})
    out.update({key: Reply(text, "general advice") for key, text in ADVICE.items()})
    return {key: reply for key, reply in out.items() if reply.text not in said}
