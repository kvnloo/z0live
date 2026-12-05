"""Speech candidates are adapter-rendered; a plain model may select a key, not write a claim."""
from dataclasses import dataclass
import re
import sqlite3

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
# The work_status deferral answers only a blocker or timing question, not a request to list or show running work.
BLOCKER_OR_ETA = re.compile(
    r"\b(?:ETA|block(?:ed|er|ers|ing)|stuck|stall(?:ed|ing|s)?|waiting (?:on|for)|holding (?:\w+ )?up|hold-?up|"
    r"how (?:long|soon|much longer)|when(?:'s| is| are| will| can| should)|(?:done|ready|finished|merged) yet)\b", re.I)


def read_card(card_id):
    try:
        return next((row["status"] for row in live_status.kanban_db()()
                     if row["id"] == card_id and re.fullmatch(r"[a-z_]{1,20}", row["status"])), None)
    except (OSError, sqlite3.Error):
        return None


def choices(cfg, facts, source, tv=None, card=None, request=None):
    out = {key: Reply(text, source) for key, text in facts.items()}
    if tv and (page := game_facts.value(tv.get("page"))):
        out["tv_page"] = Reply(f"The TV dashboard reports its current page is {page.rstrip('.')}.", "tv /api/now")
    if card:
        out["card_status"] = Reply(f"Kanban marks that card {card.replace('_', ' ')}.", "kanban board")
    out["voice_inventory"] = Reply(tiers.voice_inventory_text(cfg), "effective voice layout")
    out.update({key: Reply(text, "read-only lane boundary", "deferral") for key, text in HANDOFFS.items()})
    if request is not None and not BLOCKER_OR_ETA.search(request):
        del out["work_status"]
    out.update({key: Reply(text, "general advice") for key, text in ADVICE.items()})
    return out
