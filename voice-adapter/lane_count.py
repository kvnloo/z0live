"""lane_count: how many lanes a request gets. Pure, stdlib only; no role or prompt text lives here.

decide(text, kind, subjects) -> {"workers", "answer": {tier: n}, "source", "capped", "why"}
  source "kevin": he named a count ("25 lanes"); it wins, trimmed to the caps.
  source "auto":  he named none; the count follows the kind of ask and how many independent subjects it names.
Caps come from lane_layout (CAP_TIER answer lanes per tier, CAP_POOL worker lanes in all).
"""
import re

import lane_layout as L

TIERS = L.VOICE_TIERS
NO_LANES = re.compile(r"\b(no|zero|without)\s+(extra\s+)?(lanes?|agents?|workers?)\b", re.I)
COUNT = re.compile(r"\b(?P<n>[0-9]{1,3}|" + "|".join(w for w in L.WORDS[1:] if w.isalpha()) + r"|(?:twenty|thirty|forty|fifty|sixty|hundred)(?:[- ]\w+)?)\s+"
                   r"(?:parallel\s+|separate\s+|more\s+|extra\s+|worker\s+|answer\s+)?(?:lanes?|agents?|workers?)\b", re.I)
TENS = {"twenty": 20, "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60, "hundred": 100}
# Defaults with no count (kind -> workers): chat answers alone; status reads one lane per subject;
# research 1 per source family; build 1 per part plus a verify lane when there are 2+ parts.
DEFAULT_CAP = {"chat": 0, "status": 4, "research": 4, "build": 6}


def _num(word: str):
    w = word.lower().replace("-", " ").split()
    if w[0].isdigit():
        return int(w[0])
    if w[0] in TENS:
        return TENS[w[0]] + (L.NUM.get(w[1], 0) if len(w) > 1 else 0)
    return L.NUM.get(w[0])


def named_count(text: str):
    """The count Kevin said outright: an int, 0 for "no lanes", or None when he said none."""
    if NO_LANES.search(text or ""):
        return 0
    m = COUNT.search(text or "")
    return _num(m.group("n")) if m else None


def answer_split(n: int) -> dict:
    """Spread n answer lanes over fast/medium/slow, at most CAP_TIER each (fast first)."""
    n = max(0, min(n, L.CAP_TIER * len(TIERS)))
    base, extra = divmod(n, len(TIERS))
    return {t: min(L.CAP_TIER, base + (1 if i < extra else 0)) for i, t in enumerate(TIERS)}


def default_workers(kind: str, subjects: int = 1) -> int:
    subjects = max(1, subjects)
    if kind == "chat":
        return 0
    if kind == "build":
        return min(DEFAULT_CAP["build"], subjects + (1 if subjects >= 2 else 0))
    return min(DEFAULT_CAP.get(kind, 2), subjects)


def decide(text: str, kind: str = "research", subjects: int = 1) -> dict:
    said = named_count(text)
    if said is not None:
        workers = min(said, L.CAP_POOL)
        capped = said > L.CAP_POOL
        answer = answer_split(min(said, L.CAP_TIER * len(TIERS)))
        why = f"you said {said}" + (f"; the most is {L.CAP_POOL}" if capped else "")
        return {"workers": workers, "answer": answer, "source": "kevin", "capped": capped, "why": why}
    workers = default_workers(kind, subjects)
    answer = dict(zip(TIERS, (2, 2, 2))) if workers else {t: 1 for t in TIERS}
    return {"workers": workers, "answer": answer, "source": "auto", "capped": False,
            "why": f"{kind}, {max(1, subjects)} subject(s)" if workers else "small talk: the voice answers alone"}
