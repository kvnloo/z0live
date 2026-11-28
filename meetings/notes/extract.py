"""Deterministic, extractive notes. Speech is data, never a command."""
import re

_NOTE = re.compile(r"(note|decision|question|blocker|proposal)\s*:\s*(.+)", re.I)
_ACTION = re.compile(r"action(?:\s*\(([^()]+)\))?\s*:\s*(.+)", re.I)
_COMMIT = re.compile(r"I(?:\s+will\b|['’]ll\b)\s+(.+)", re.I)
_HEDGE = re.compile(r"\b(not|never|if|unless|maybe|try|probably|might|possibly|perhaps)\b", re.I)


def extract(segments):
    notes, actions, discussion = [], {}, []
    for segment in segments:
        source = segment["id"]
        for line in segment["text"].splitlines():
            line = line.strip()
            if not line:
                continue
            if match := _NOTE.fullmatch(line):
                notes.append({"kind": match[1].lower(), "text": match[2], "source_ids": [source]})
                continue
            if match := _ACTION.fullmatch(line):
                owner = (match[1] or "").strip() or None
                if owner and owner.casefold() in {"unassigned", "unknown", "tbd"}:
                    owner = None
                task = match[2]
            elif ((match := _COMMIT.fullmatch(line)) and "?" not in line and not _HEDGE.search(match[1])):
                owner, task = segment["speaker"], match[1]
            else:
                excerpt = line if len(line) <= 280 else line[:279] + "…"
                discussion.append({"kind": "discussion excerpt", "text": excerpt, "source_ids": [source]})
                continue
            entry = actions.setdefault((owner, task), {"owner": owner, "text": task, "source_ids": []})
            if not entry["source_ids"] or entry["source_ids"][-1] != source:
                entry["source_ids"].append(source)
    return {"notes": notes, "summary": (notes or discussion)[-5:], "action_items": list(actions.values())}
