"""Spoken TV navigation, decided by rules in microseconds: "go to page one" -> view:home, no agent turn.

decide(text, screen) returns the one /api/tvact press the owner's words ask for, or None when they are not a TV
command (the agent answers). Pure: no network, no clock. The voice adapter feeds it the streaming transcript
(partial=True: only commands the next word cannot change) and the final one (partial=False).

The mappings here are mutation-tested (mutation_gate.py): a broken number, view or step mapping fails CI.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field


@dataclass(frozen=True)  # nomut: immutability is not routing behaviour
class Screen:
    """What the TV shows: its current view, its page order (the numbered tabs), its words top to bottom, and the
    words of every page it can open (what each page looks like), by view name."""
    view: str
    catalog: tuple[str, ...]
    words: tuple[str, ...] = ()
    pages: dict = field(default_factory=dict)


@dataclass(frozen=True)  # nomut: immutability is not routing behaviour
class Intent:
    act: str  # a /api/tvact act: view:<name> | next | prev | last
    say: str  # the spoken receipt
    only: bool  # the command ends the utterance: nothing is left for the agent to answer


NUMBERS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9,
           "ten": 10, "zero": 10, "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14}
_NUM = r"(?P<n>\d{1,2}|" + "|".join(NUMBERS) + r")"
_VERB = (r"(?:go(?:\s+back)?\s+to|open(?:\s+up)?|show(?:\s+me)?|switch\s+to|jump\s+to|flip\s+to|take\s+me\s+to"
         r"|pull\s+up|bring\s+up|put\s+up)")
_PAGE = r"(?:page|tab|screen|view)"
_TAIL = r"\s*(?:please|now|thanks|thank\s+you|on\s+the\s+(?:tv|dashboard|screen))?\s*[.!?]*\s*$"
_LEAD = r"(?:^|[,.!?]\s*|\b(?:um|uh|and|so|ok(?:ay)?|now|then|just|can\s+you|could\s+you|please)\s+)"

PAGE_NUMBER = re.compile(rf"\b(?P<verb>{_VERB}\s+)?(?:the\s+)?{_PAGE}\s+(?:number\s+)?{_NUM}\b(?!\s+of\b)", re.I)
STEP = re.compile(rf"\b(?P<verb>{_VERB}\s+)?(?:the\s+)?(?P<dir>next|previous|prior|last)\s+(?:{_PAGE}|one)\b", re.I)
BACK = re.compile(rf"{_LEAD}(?:go\s+)?back{_TAIL}", re.I)
HOME = re.compile(r"\b(?:go|take\s+me|head)\s+home\b", re.I)  # "home page", "open home": view names below
LOOKS = re.compile(r"\bthe\s+(?:one|page|tab|screen|view)\s+(?:that\s+(?:looks\s+like|has|says|shows)|with|showing)"
                   r"\s+(?P<what>.+?)\s*[.!?]*\s*$", re.I)
OPENS = re.compile(r"(?:^|[,.!?]|\b(?:um|uh|and|so|ok(?:ay)?|now|then|just|please|can\s+you|could\s+you|would\s+you"
                   r"|will\s+you|let[’']?s|go\s+ahead\s+and|want\s+you\s+to))\s*$", re.I)
STOP = frozenset("a an the all of with that this those these some any lot lots and or on in to is are it its one "
                 "like looks look says say has have shows show me my".split())


def _number(word: str) -> int:
    word = word.lower()
    return int(word) if word.isdigit() else NUMBERS[word]


def _view_for(n: int, catalog: tuple[str, ...]) -> str | None:
    """The TV's numbered tabs: 1 is the first page ... 9, then 0 (or 10) is the tenth."""
    n = 10 if n == 0 else n
    return catalog[n - 1] if 1 <= n <= len(catalog) else None


def _ends(text: str, end: int) -> bool:
    return re.match(_TAIL, text[end:], re.I) is not None


def _command(pattern: re.Pattern, text: str):
    """The last match that is a command: it opens its own clause ("go to page two", "um, page two", "can you go
    home"). "I was reading page two" and "so when I go home, it should..." are talk, not a press: a verb alone is not
    enough (live call 0988afa8 pressed view:home mid-sentence)."""
    hit = None
    for m in pattern.finditer(text):
        if OPENS.search(text[:m.start()]):
            hit = m
    return hit


def _go(view: str, text: str, end: int) -> Intent:
    return Intent("view:" + view, view.capitalize() + ".", _ends(text, end))


def _tokens(text: str) -> set[str]:
    words = re.findall(r"[a-z]+", text.lower())
    return {w[:-1] if len(w) > 3 and w.endswith("s") else w  # nomut: and/or: both sides strip alike
            for w in words if w not in STOP and len(w) > 2}


def _looks_like(what: str, screen: Screen) -> str | None:
    """The page whose words (or tab label) share the most words with the owner's description; None on no match or a
    tie: a guess on the TV is worse than one agent turn."""
    want = _tokens(what)
    scores = {}
    for view in screen.catalog:  # a page's own name first ("a factory": the factory page, not home's factory bubble)
        scores[view] = (len(want & _tokens(view)), len(want & _tokens(" ".join(screen.pages.get(view, ())))))
    best = max(scores.values(), default=(0, 0))  # nomut: an empty catalog has no top view either way
    top = [v for v, s in scores.items() if s == best]
    return top[0] if best > (0, 0) and len(top) == 1 else None


def _named(text: str, screen: Screen, partial: bool):
    names = "|".join(re.escape(v) for v in screen.catalog)
    if not names:
        return None
    suffixed = re.compile(rf"\b(?P<verb>{_VERB}\s+)?(?:the\s+)?(?P<v>{names})\s+{_PAGE}", re.I)  # "stats pages" too
    hit = _command(suffixed, text)
    if hit:
        return hit
    if partial:
        return None  # "show me the research" may go on: "... on mutation testing"
    bare = re.compile(rf"{_VERB}\s+(?:the\s+)?(?P<v>{names})(?={_TAIL})", re.I)  # "reopen the factory" too
    return _command(bare, text)


def decide(text: str, screen: Screen, *, partial: bool = False) -> Intent | None:
    text = " ".join(str(text or "").split())
    if not text:
        return None
    candidates = []
    page = _command(PAGE_NUMBER, text)
    if page and (view := _view_for(_number(page.group("n")), screen.catalog)):
        candidates.append((page.end(), _go(view, text, page.end())))
    step = _command(STEP, text)
    if step:
        act = "next" if step.group("dir").lower() == "next" else "prev"
        candidates.append((step.end(), Intent(act, "Next page." if act == "next" else "Previous page.",
                                              _ends(text, step.end()))))
    named = _named(text, screen, partial)
    if named:
        candidates.append((named.end(), _go(named.group("v").lower(), text, named.end())))
    home = _command(HOME, text)
    if home and "home" in screen.catalog:
        candidates.append((home.end(), _go("home", text, home.end())))
    if not partial:
        back = BACK.search(text)
        if back:
            candidates.append((back.end(), Intent("last", "Back.", True)))
        looks = LOOKS.search(text)
        if looks and (view := _looks_like(looks.group("what"), screen)):
            candidates.append((looks.end(), _go(view, text, looks.end())))
    if not candidates:
        return None
    end, hit = max(candidates, key=lambda c: c[0])  # the last command said wins ("page one, no, page three")
    if partial and not hit.only:
        return None  # more words already follow it: wait for the final
    return hit
