"""An ask that points back at an earlier ask ("thought I asked you to do that earlier today").

A tools-free fast lane only sees this call's turns, so it answers such an ask as if it were new ("I don't see an
earlier request") and a slower lane must correct it seconds later (111420 t=1331). The call path defers the fast
lane for these asks, and call_trace counts one as a repeat. Pure text, no I/O; a fresh question never matches.
"""
import re

_SAID = r"(?:asked|told|said|mentioned|requested)"
_WHEN = r"(?:earlier|before|already|yesterday|today|last\s+(?:time|night|week)|(?:a\s+)?(?:while|minute|moment)s?\s+ago)"
_REPEAT = rf"""
    (?:thought|think|swear|sure|remember)\s+(?:i|we)\s+(?:already\s+|did\s+)?{_SAID}
  | (?:i|we)\s+(?:already|previously|earlier)\s+{_SAID}
  | (?:already|previously)\s+{_SAID}\s+you
  | (?:i|we)\s+{_SAID}\s+you\b[^.!?]{{0,40}}\b{_WHEN}
"""
# The user repeating an ask: feeds call_trace's repeat flag.
REPEAT_CUE = re.compile(rf"\b(?:{_REPEAT})\b", re.I | re.X)
# Any pointer at an earlier ask, including "did I ask you ...": the fast lane has no history to answer it from.
PRIOR_ASK = re.compile(rf"\b(?:{_REPEAT}|did\s+(?:i|we)\s+(?:already\s+)?(?:ask|tell|mention))\b", re.I | re.X)


def _norm(text):
    return " ".join(str(text or "").replace("’", "'").split())


def is_prior_ask(request) -> bool:
    return bool(PRIOR_ASK.search(_norm(request)))


def deferred(request, slow) -> bool:
    """The fast lane sits out: the ask points back at an earlier one and a slower tier exists to answer first."""
    return bool(slow) and is_prior_ask(request)


def is_repeat_cue(text) -> bool:
    return bool(REPEAT_CUE.search(_norm(text)))
