"""Recognize explicit record intent before answering from live status counters.

Ambiguous progress phrases ("status of", "latest on", "how far") are not
signals by themselves. This gate does not select a model or start a lookup.
"""
from __future__ import annotations

import os
import re

_RULES = re.compile(
    r"\b(?:did|didn['’]?t|have|haven['’]?t)\s+(?:i|we)\s+(?:(?:not|already|ever|just)\s+)*"
    r"(?:ask(?:ed)?|approv(?:e|ed)|decid(?:e|ed)|request(?:ed)?|agree(?:d)?|mention(?:ed)?)\b"
    r"|\b(?:did|have)\s+(?:i|we)\s+(?:already|ever)\s+(?:make|made|build|built|start|started|try|tried|create|created|set up)\b"
    r"|\b(?:how many|which|what)\s+(?:\w+\s+){0,3}did\s+(?:i|we)\s+(?:try|test|approve|request|ask)\b"
    r"|\bwhere\s+(?:is|are|can i find)\b.{0,80}\b(?:files?|docs?|repos?|ledger|logs?|reports?|notes?|records?)\b"
    r"|\balready\s+(?:exists?|existed|stored|saved)\b|\b(?:is|are)\s+there\s+already\b"
    r"|\bbased on\s+(?:all\s+(?:of\s+)?)?my\s+(?:asks|requests)\b",
    re.I,
)


def routed(text: str) -> bool:
    """Whether the status shortcut should stand down for this request."""
    return (os.environ.get("Z0LIVE_RECORD_ROUTE", "on").lower() not in ("off", "0", "no")
            and bool(_RULES.search(" ".join((text or "").split()))))
