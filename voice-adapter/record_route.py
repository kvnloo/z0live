"""Record questions on a call go to the Hermes turn (t_47576421, choice 3, 11-29).

A record question asks what the records already hold: did I already ask or approve X, where is Y, what is the status
of Z, does X already exist, how far did X get. The tier lanes have no tools, so they guess; six rounds showed that
handing them a retrieved block does not fix that (0 of 17 right). The Hermes background turn has session_search,
files, git and kanban. So for the owner's call, a record question is not answered by a lane and not by the status
shortcut: the lane says one short holding line and the Hermes answer is the one that is spoken.

Rules only (no model call): cheap, same answer on a replay. Off with env Z0LIVE_RECORD_ROUTE=off or the same
~/.local/state/recall/seam-off file that turns recall off.
"""
from __future__ import annotations

import os
import re

import call_recall

HOLDING = "Let me look that up in the records."
PROMPT_NOTE = ("Kevin's question is about what the records already hold (what he asked, approved or decided; whether "
               "something exists; where it is; how far it got). Look it up with your tools (session_search, files, git, "
               "kanban, cron) before you answer, and say which record you found it in. If you find nothing, say so; "
               "do not answer from the call alone.")

_NOUN = (r"(list|file|files|doc|docs|code|repo|repos|config|plan|card|cards|ledger|result|results|log|logs|token|key|keys|"
         r"cli|credential|credentials|note|notes|session|decision|page|answer|ask|asks|issue|issues|pr|branch|folder|"
         r"script|skill|memory|fork|design|spec|brief|report|history|login|setting|settings)")
_I = r"(?:i|we)"
_VERB = (r"(?:ask|asked|approve|approved|answer|answered|say|said|tell|told|mention|mentioned|request|requested|decide|"
         r"decided|agree|agreed|make|made|build|built|start|started|set up|ship|shipped|try|tried|give|gave|send|sent|"
         r"create|created|write|wrote|talk|talked|discuss|discussed|do|done|have|had)")
RULES = [
    # did I / we (already, ever, not) ask / approve / decide ...
    ("did_i", rf"\b(?:did|didn'?t|have|haven'?t)\s+{_I}\s+(?:not\s+|already\s+|ever\s+|just\s+)*{_VERB}\b"),
    ("i_already", r"\bi\s+(?:already|previously|literally|definitely)\s+(?:asked|answered|told|said|approved|gave|made|requested|mentioned|did)\b"),
    ("do_i_have", rf"\bdo\s+{_I}\s+(?:not\s+|already\s+)*have\s+(?:an?|any|the|my|our)\b"),
    ("have_we_x", rf"\bhave\s+{_I}\s+(?:already\s+|ever\s+)*(?:got|had|made|built|set up|started|tried|asked|decided)\b"),
    # does X already exist / is there already
    ("already_exists", r"\balready\s+(?:exist|exists|existed|have|had|has|made|built|did|done|set up|there|supports?|supported|in place|stored|installed|configured|a|an)\b"),
    ("is_there", r"\b(?:is|are|was|were)\s+there\s+(?:already\s+|ever\s+)?(?:an?|any|some)\b"),
    ("has_x_already", r"\b(?:has|have|does|do)\s+\S+(?:\s+\S+){0,3}\s+(?:already|ever)\s+\w+"),
    # earlier / before: what he said or asked
    ("earlier_said", r"\b(?:earlier|before|previously|last (?:night|week|time|session)|yesterday|a (?:while|year|week|month) ago)\b.{0,60}\b(?:ask|asked|said|told|mention|mentioned|request|requested|talk|talked|discuss|discussed|decide|decided)"),
    ("asked_earlier", r"\b(?:ask|asked|said|told|mention|mentioned|request|requested|discussed|decided)\b.{0,60}\b(?:earlier|before|previously|last (?:night|week|time|session)|yesterday|in the conversation)\b"),
    ("what_did_we", r"\bwhat\s+(?:did|have)\s+(?:i|we|he)\s+(?:say|said|ask|asked|decide|decided|try|tried|do|done|build|built|approve|approved)\b"),
    ("we_discussed", r"\b(?:we|i)\s+(?:talked|discussed|decided|agreed)\b|\b(?:remember when|as we discussed|last time we)\b"),
    # where is it
    ("where_is", rf"\bwhere\s+(?:is|are|was|were|did|do|does|can i find|would i find|should i look)\b.{{0,80}}\b{_NOUN}\b"),
    ("where_list", rf"\bwhere(?:'s|s)\s+(?:the\s+|my\s+|our\s+)?\w*\s*{_NOUN}\b"),
    # status / how far
    ("status_of", r"\b(?:status|state|progress|latest|update|updates)\s+(?:of|on|for|with)\b"),
    ("how_far", r"\bhow\s+far\s+(?:did|have|has|along|are)\b"),
    ("what_happened", r"\bwhat\s+happened\s+(?:to|with)\b"),
    ("which_tried", r"\b(?:which|what|how many)\s+(?:\w+\s+){0,2}(?:did|do|have|had)\s+(?:we|i)\s+(?:try|tried|use|used|ask|asked|build|built|have|make|made|do|done)\b"),
    ("my_asks", r"\b(?:all (?:of )?)?my (?:asks|requests)\b|\bthe asks\b|\bask ledger\b"),
    ("did_you_do", r"\bdid\s+you\s+(?:ever|already|actually)\s+(?:do|start|finish|run|build|make|ask|send|get)\b"),
    ("is_x_set_up", r"\b(?:is|are|was)\s+\S+(?:\s+\S+){0,3}\s+(?:already\s+)(?:set up|stored|installed|signed in|configured|saved|logged in|packaged|merged|deployed)\b"),
    ("stored_on", r"\b(?:is|are)\s+(?:a|an|the|my)?\s*\S+(?:\s+\S+){0,3}\s+(?:stored|saved|set up|signed in)\s+(?:on|in|at)\b"),
]
COMPILED = [(name, re.compile(pat, re.I)) for name, pat in RULES]
FOLLOW = re.compile(r"^\W*(?:and|so|but|okay|ok|well)?\W*(?:where|when|which one|what about|how about|and the)\b.{0,50}$", re.I)


def enabled() -> bool:
    """On unless Z0LIVE_RECORD_ROUTE=off or the recall seam-off file exists."""
    return os.environ.get("Z0LIVE_RECORD_ROUTE", "on").lower() not in ("off", "0", "no") and not call_recall.OFF.exists()


def why(text: str, recent_turns=()) -> str:
    """Name of the first rule that makes `text` a record question, '' when none. recent_turns: [(role, text)] or
    [{'role','text'}] oldest first; only a short follow-up ('and where is it?') after a record question uses them."""
    said = " ".join(str(text or "").split())
    if len(said.split()) < 3:
        return ""
    for name, rx in COMPILED:
        if rx.search(said):
            return name
    if FOLLOW.match(said) and len(said.split()) <= 9:
        prior = [t for t in recent_turns if _role(t) == "user"]
        if prior and any(rx.search(" ".join(_text(prior[-1]).split())) for _, rx in COMPILED):
            return "follow_up"
    return ""


def _role(turn):
    return turn.get("role") if isinstance(turn, dict) else turn[0]


def _text(turn):
    return str(turn.get("text") if isinstance(turn, dict) else turn[1])


def is_record_question(text: str, recent_turns=()) -> bool:
    return bool(why(text, recent_turns))


def routed(text: str, recent_turns=(), guest: bool = False) -> bool:
    """The routing decision: a record question on the owner's call (never a guest's), with the route on."""
    return not guest and enabled() and is_record_question(text, recent_turns)
