"""Bounded intent-manager loop on one call (11-28 supervisor contract c1128-134238-supervisor, t_78f648c4).

Grok (guest role "intent-manager", seeded from a work-only z0id template) sets ONE priority; Hermes (the chief of
staff) answers with ONE kanban card whose receipt is read from the board now; Grok then explicitly accepts or
redirects. That is one round. The loop runs MAX_ROUNDS rounds and then stops; nothing past that is opened.

Every step is traced under one round id (`il-<call8>-r<n>`) so the voice trace, the TV and Dash can be bound to the
same rounds. The loop never changes settings or approves anything: Grok's accept is advice, not the owner's approval.
Pure state: the call feeds it events and carries out the returned actions; it does no I/O but `verify` and `publish`.
"""
from __future__ import annotations

import json
import os
import re
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable

import intent_loop_view

MAX_ROUNDS = 2
CARD_ID = re.compile(r"\bt_[0-9a-f]{8}\b")
# The owner starts the loop by naming Grok and the loop (or its parts) in one turn.
ARM = re.compile(r"\b(?:intent[- ]?(?:manager|loop)|run (?:the|a|your) loop|chief of staff|set (?:a|one|the) priorit)", re.I)
ACCEPT = re.compile(r"\baccept(?:ed|ing)?\b", re.I)
REDIRECT = re.compile(r"\bredirect(?:ed|ing)?\b", re.I)
STOP = re.compile(r"\b(?:stop|end|cancel) (?:the )?(?:intent )?loop\b", re.I)


def default_state_dir() -> Path:
    return Path(os.environ.get("Z0LIVE_INTENT_LOOP_DIR", str(Path.home() / ".local/share/z0live/intent-loop")))


def kanban_verifier(read_cards: Callable[[], list[dict]]) -> Callable[[str], dict]:
    """A receipt read from the board now: the card exists, with its status as the board says (never the model's)."""
    def verify(card_id: str) -> dict:
        read_at = time.time()
        try:
            cards = {str(c.get("id")): c for c in read_cards()}
        except Exception as exc:  # noqa: BLE001 - an unreadable board is an unverified receipt, never a guess
            return {"card": card_id, "verified": False, "error": type(exc).__name__, "read_at": read_at}
        card = cards.get(card_id)
        if not card:
            return {"card": card_id, "verified": False, "error": "not_on_board", "read_at": read_at}
        return {"card": card_id, "verified": True, "status": str(card.get("status") or ""),
                "title": str(card.get("title") or "")[:160], "assignee": str(card.get("assignee") or ""),
                "read_at": read_at}
    return verify


@dataclass
class Round:
    id: str
    n: int
    priority: str
    opened_at: float
    card: str = ""
    receipt: dict = field(default_factory=dict)
    hermes_said: str = ""
    verdict: str = ""  # "accept" | "redirect"
    verdict_said: str = ""
    closed_at: float | None = None


@dataclass
class IntentLoop:
    call_id: str
    trace: Callable[..., None]
    verify: Callable[[str], dict]
    publish: Callable[[dict], None] | None = None
    max_rounds: int = MAX_ROUNDS
    label: str = "live"  # "isolated-harness" in the harness: never shown as a live call
    state: str = "idle"  # idle -> priority -> receipt -> verdict -> (priority | done); "stopped"
    rounds: list[Round] = field(default_factory=list)
    reprompted: bool = False

    # --- ids and records --------------------------------------------------------------------------------------
    def round_id(self, n: int) -> str:
        tail = self.call_id.rsplit("-", 1)[-1]
        return f"il-{tail[:8]}-r{n}"

    @property
    def current(self) -> Round | None:
        return self.rounds[-1] if self.rounds else None

    def record(self) -> dict:
        return {"schema": "z0live.intent_loop.v1", "call_id": self.call_id, "label": self.label, "state": self.state,
                "max_rounds": self.max_rounds, "rounds": [asdict(r) for r in self.rounds]}

    def _emit(self, event: str, **data) -> None:
        self.trace("intent_loop." + event, label=self.label, **data)
        if self.publish:
            try:
                self.publish(self.record())
            except Exception as exc:  # noqa: BLE001 - the display file is proof, never a reason to break the call
                self.trace("intent_loop.publish_failed", error=type(exc).__name__)

    # --- events from the call ---------------------------------------------------------------------------------
    def owner_said(self, text: str) -> list[tuple[str, str]]:
        """An owner turn that named Grok. Arms the loop (Grok's reply to it is round 1's priority) or stops it."""
        if self.state not in ("idle", "done", "stopped") and STOP.search(text or ""):
            self.state = "stopped"
            self._emit("stopped", by="owner", rounds=len(self.rounds))
            return [("primary_note", "The owner stopped the intent loop. Do not open another round.")]
        if self.state == "idle" and ARM.search(text or ""):
            self.state = "priority"
            self._emit("armed", heard=(text or "")[:300])
            return [("grok_note", self._priority_prompt(1))]
        return []

    def grok_said(self, text: str) -> list[tuple[str, str]]:
        """One complete, audibly played Grok reply (guest_voice.release confirmed it played to its end)."""
        text = " ".join((text or "").split())
        if not text or self.state in ("idle", "done", "stopped", "receipt"):
            return []
        if self.state == "priority":
            return self._open(text)
        # state == "verdict"
        r = self.current
        assert r is not None
        verdict = self._verdict(text)
        if not verdict:
            if self.reprompted:
                self._emit("verdict_missing", round_id=r.id, said=text[:300], final=True)
                self.state = "stopped"
                return [("primary_note", "The intent loop stopped: Grok gave no explicit accept or redirect.")]
            self.reprompted = True
            self._emit("verdict_missing", round_id=r.id, said=text[:300], final=False)
            return [("grok_turn", self._verdict_prompt(r, again=True))]
        r.verdict, r.verdict_said, r.closed_at = verdict, text[:600], time.time()
        self.reprompted = False
        self._emit("verdict", round_id=r.id, verdict=verdict, said=text[:300])
        if len(self.rounds) >= self.max_rounds:
            self.state = "done"
            self._emit("done", rounds=[x.id for x in self.rounds], verdicts=[x.verdict for x in self.rounds])
            return [("primary_note", f"The intent loop finished its {self.max_rounds} rounds. Say so in one sentence; "
                                     "do not open another round.")]
        if verdict == "redirect":
            return self._open(text)  # the redirect names the next round's priority
        self.state = "priority"
        return [("grok_turn", self._priority_prompt(len(self.rounds) + 1))]

    def hermes_answered(self, text: str) -> list[tuple[str, str]]:
        """Hermes's final answer to this round's delegation: its first card id is the round's one card."""
        r = self.current
        if self.state != "receipt" or r is None:
            return []
        cards = list(dict.fromkeys(CARD_ID.findall(text or "")))
        if not cards:
            self._emit("receipt_missing", round_id=r.id, said=(text or "")[:300])
            return []
        receipt = self.verify(cards[0])
        r.card, r.receipt, r.hermes_said = cards[0], receipt, (text or "")[:1200]
        self._emit("receipt", round_id=r.id, card=cards[0], verified=bool(receipt.get("verified")),
                   status=receipt.get("status", ""), extra_cards=cards[1:4], read_at=receipt.get("read_at"))
        if not receipt.get("verified"):
            return []  # an unverified card never goes to Grok as proof; Hermes's next answer may still carry one
        self.state = "verdict"
        return [("grok_turn", self._verdict_prompt(r))]

    # --- internals ---------------------------------------------------------------------------------------------
    def _open(self, text: str) -> list[tuple[str, str]]:
        n = len(self.rounds) + 1
        if n > self.max_rounds:
            self._emit("refused", reason="max_rounds")
            return []
        priority = text[:300]  # Grok's whole turn (one or two sentences by its prompt): never a clipped fragment
        r = Round(self.round_id(n), n, priority, time.time())
        self.rounds.append(r)
        self.state = "receipt"
        self._emit("round_opened", round_id=r.id, n=n, priority=priority)
        return [("hermes_request", self._hermes_request(r))]

    @staticmethod
    def _verdict(text: str) -> str:
        a, d = ACCEPT.search(text), REDIRECT.search(text)
        if a and d:  # both words: the one said first is the verdict ("Accept. I won't redirect.")
            return "accept" if a.start() < d.start() else "redirect"
        return "accept" if a else "redirect" if d else ""

    def _priority_prompt(self, n: int) -> str:
        return (f"Intent loop round {n} of {self.max_rounds} ({self.round_id(n)}). State exactly ONE priority for "
                "the owner right now, from his north-star template, in one or two spoken sentences, starting with it.")

    def _verdict_prompt(self, r: Round, again: bool = False) -> str:
        rec = r.receipt
        proof = f"card {r.card}, status {rec.get('status') or 'unknown'} on the board, title: {rec.get('title', '')}"
        return ((("You must say the word accept or the word redirect. " if again else "") +
                 f"Intent loop {r.id}: Hermes returned {proof}. Say 'accept' if it serves the priority "
                 f"'{r.priority[:160]}', or 'redirect' and name the one priority to do instead. One or two sentences."))

    def _hermes_request(self, r: Round) -> str:
        return (f"[intent loop {r.id}, round {r.n} of {self.max_rounds}] Grok, as the owner's intent manager, set this "
                f"priority: \"{r.priority}\". As chief of staff, return exactly ONE kanban card (its t_ id) that "
                "serves it: an existing card if one already does, else one new card. Say the card id and its current "
                "status in one or two sentences. Do not change settings, park work, deploy or approve anything.")


def read_aloud(spoken: str, answer: str, card: str) -> bool:
    """Whether a voice reply read this round's answer: the card's hex tail is in it, or it shares at least three
    longer words with the answer (STT spells "t_76cc93eb" many ways; the words around it survive)."""
    spoken_l = (spoken or "").lower()
    tail = card.split("_", 1)[-1].lower() if card else ""
    if tail and tail in spoken_l.replace(" ", ""):
        return True
    words = lambda t: set(re.findall(r"[a-z]{5,}", t.lower()))  # noqa: E731
    return len(words(spoken_l) & words(answer or "")) >= 3


def file_publisher(call_id: str, root: Path | None = None) -> Callable[[dict], None]:
    """Write the loop's record, <root>/<call_id>.json, and its TV/Dash page, <root>/../tv-artifacts/intent-loop-<call8>/
    (intent_loop_view), each replaced atomically. The page's displays write the proof lines intent_loop_accept reads."""
    root = root or default_state_dir()

    def publish(record: dict) -> None:
        root.mkdir(parents=True, exist_ok=True)
        tmp = root / f".{call_id}.json.tmp"
        tmp.write_text(json.dumps(record, indent=1))
        tmp.replace(root / f"{call_id}.json")
        intent_loop_view.publish(record, root.parent / "tv-artifacts")
    return publish
