"""Sparks recent-content feed: the thin-client contract between Zer0's taste/history systems and Elements.

z0live is only a *broker* here. It never scrapes history, ranks, or predicts.

    producers (z0intelligence / flow / recall / browser companion / Sentinel Proxy)
        --write-->  <data>/sparks/feed.json        (schema z0.sparks.feed.v1, 0600)
    GET  /v1/sparks/recent    validates + redacts the feed, returns 1 hero + 4-8 cards to Elements
    POST /v1/sparks/interact  appends a broker-stamped event to <data>/sparks/interactions.jsonl (0600)
        --read-->   the same producers tail interactions.jsonl so taste prediction improves outside the app

The broker is the privacy boundary: every string is length-capped, URLs are http(s) only with credentials and
secret-looking query parameters removed, and any item whose text looks like a credential is dropped whole.
See docs/SPARKS.md for the wire contract.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from pathlib import Path

FEED_SCHEMA = "z0.sparks.feed.v1"
RECENT_SCHEMA = "z0.sparks.recent.v1"
EVENTS = ("expand", "tap", "dismiss", "seed")
MIN_CARDS, MAX_CARDS = 4, 8
FEED_MAX_BYTES = 512_000
LOG_MAX_BYTES = 5_000_000
STALE_AFTER = float(os.environ.get("Z0LIVE_SPARKS_TTL_SECONDS", str(24 * 3600)))

ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_:.-]{0,127}$")
SOURCE_KINDS = ("youtube", "web", "x", "github", "agent", "passport", "recall", "flow", "companion", "other")
SECRET_TEXT = re.compile(
    r"(?i)(bearer\s+[a-z0-9._~+/=-]{12,}|\bsk-[a-z0-9_-]{16,}|\bgh[pousr]_[a-z0-9]{20,}|\bxox[abprs]-[a-z0-9-]{10,}"
    r"|\bAKIA[0-9A-Z]{16}\b|eyJ[a-zA-Z0-9_-]{10,}\.[a-zA-Z0-9_-]{10,}\.|-----BEGIN [A-Z ]*PRIVATE KEY|sentinel[_:-][a-z0-9]{6,}"
    r"|(?:password|passwd|secret|token|api[_-]?key)\s*[=:]\s*\S{6,})")
SECRET_PARAM = re.compile(r"(?i)(token|secret|key|sig|signature|auth|pass|session|cookie|credential|code|jwt|bearer|sid)")
URL = re.compile(r"^https?://([^/\s@]+@)?[^/\s<>\"'\\]+(/[^\s<>\"'\\]*)?$")


class SparksError(ValueError):
    pass


def _text(value, limit):
    if not isinstance(value, str):
        return None
    value = " ".join(value.split())[:limit]
    if not value or SECRET_TEXT.search(value):
        return None
    return value


def clean_url(value, keep_query=False):
    """http(s) only; no userinfo; no fragment; secret-looking query params removed. None if unusable."""
    if not isinstance(value, str) or len(value) > 2000 or not URL.match(value.strip()):
        return None
    value = value.strip()
    scheme, rest = value.split("://", 1)
    host_path = rest.split("#", 1)[0]
    path_query = host_path.split("?", 1)
    authority_path = path_query[0]
    authority, slash, path = authority_path.partition("/")
    authority = authority.rsplit("@", 1)[-1]
    query = ""
    if keep_query and len(path_query) == 2:
        kept = []
        for pair in path_query[1].split("&"):
            name = pair.split("=", 1)[0]
            if pair and not SECRET_PARAM.search(name):
                kept.append(pair)
        query = "?" + "&".join(kept) if kept else ""
    out = f"{scheme}://{authority}{slash}{path}{query}"
    if SECRET_TEXT.search(out):
        return None
    return out


def _source(raw):
    raw = raw if isinstance(raw, dict) else {}
    kind = raw.get("kind") if raw.get("kind") in SOURCE_KINDS else "other"
    out = {"kind": kind}
    label = _text(raw.get("label"), 60)
    if label:
        out["label"] = label
    url = clean_url(raw.get("url"))
    if url:
        out["url"] = url
    return out


def _visual(raw, out):
    """Thumbnail URL and/or a tiny visual cue (emoji + accent colour). Never inline image bytes."""
    thumb = clean_url(raw.get("thumbnail_url"), keep_query=True)
    if thumb:
        out["thumbnail_url"] = thumb
    cue = raw.get("visual_cue")
    if isinstance(cue, dict):
        clean = {}
        glyph = cue.get("glyph")
        if isinstance(glyph, str) and 1 <= len(glyph) <= 8 and glyph.isprintable():
            clean["glyph"] = glyph
        accent = cue.get("accent")
        if isinstance(accent, str) and re.fullmatch(r"#[0-9a-fA-F]{6}", accent):
            clean["accent"] = accent
        if clean:
            out["visual_cue"] = clean


def clean_card(raw):
    """One idea card, or None. A card needs id, title, seed_prompt and some visual (thumbnail or cue)."""
    if not isinstance(raw, dict):
        return None
    sid = raw.get("id")
    title = _text(raw.get("title"), 80)
    seed = _text(raw.get("seed_prompt"), 600)
    if not (isinstance(sid, str) and ID.match(sid) and title and seed):
        return None
    card = {"id": sid, "title": title, "source": _source(raw.get("source")), "seed_prompt": seed}
    _visual(raw, card)
    if "thumbnail_url" not in card and "visual_cue" not in card:
        card["visual_cue"] = {"glyph": "✦"}
    return card


def clean_hero(raw):
    if not isinstance(raw, dict):
        return None
    sid = raw.get("id")
    hook = _text(raw.get("hook"), 90)
    if not (isinstance(sid, str) and ID.match(sid) and hook):
        return None
    hero = {"id": sid, "hook": hook, "source": _source(raw.get("source"))}
    _visual(raw, hero)
    if "thumbnail_url" not in hero and "visual_cue" not in hero:
        hero["visual_cue"] = {"glyph": "✦"}
    return hero


def build_recent(feed, now, dismissed: frozenset = frozenset(), limit=MAX_CARDS):
    """Pure: feed document (or None) -> the response Elements renders. Producers order the cards; the broker
    only validates, de-duplicates, drops dismissed ids and caps. It never reorders or scores."""
    limit = max(MIN_CARDS, min(MAX_CARDS, limit))
    base = {"schema": RECENT_SCHEMA, "hero": None, "cards": [], "generated_at": None, "feed_age_s": None}
    if not isinstance(feed, dict) or feed.get("schema") != FEED_SCHEMA:
        return {**base, "state": "unconnected", "reason": "no_feed",
                "setup": {"hint": "Connect your history and accounts to see recent sparks."}}
    generated = feed.get("generated_at")
    generated = float(generated) if isinstance(generated, (int, float)) and not isinstance(generated, bool) else None
    connected = [s for s in (feed.get("sources_connected") or []) if isinstance(s, str) and s in SOURCE_KINDS]
    age = None if generated is None else max(0.0, now - generated)
    base.update(generated_at=generated, feed_age_s=None if age is None else round(age, 1))
    if not connected:
        return {**base, "state": "unconnected", "reason": "no_sources",
                "setup": {"hint": "Connect your history and accounts to see recent sparks."}}
    if age is None or age > STALE_AFTER:
        return {**base, "state": "empty", "reason": "stale", "sources_connected": connected}
    seen, cards = set(), []
    for raw in feed.get("cards") or []:
        card = clean_card(raw)
        if card and card["id"] not in seen and card["id"] not in dismissed:
            seen.add(card["id"])
            cards.append(card)
    hero = clean_hero(feed.get("hero"))
    if hero and hero["id"] in dismissed:
        hero = None
    if hero is None and cards:
        first = cards[0]
        hero = {"id": first["id"], "hook": first["title"], "source": first["source"],
                **{k: first[k] for k in ("thumbnail_url", "visual_cue") if k in first}}
    cards = cards[:limit]
    if hero is None or not cards:  # 1-3 cards still render; the UI fans out whatever it gets
        return {**base, "state": "empty", "reason": "no_items", "sources_connected": connected}
    return {**base, "state": "ready", "hero": hero, "cards": cards, "sources_connected": connected}


class Sparks:
    """Reads the producer feed and records interaction events. All state lives in files under <data>/sparks."""

    def __init__(self, directory, clock=time.time):
        self.dir = Path(directory) / "sparks"
        self.dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.dir.chmod(0o700)
        self.feed_path = Path(os.environ.get("Z0LIVE_SPARKS_FEED") or self.dir / "feed.json")
        self.log_path = self.dir / "interactions.jsonl"
        self.clock = clock
        self.lock = threading.Lock()
        self.dismissed: dict[str, set] = {}
        self._load_dismissals()

    def _load_dismissals(self):
        try:
            for line in self.log_path.read_text().splitlines():
                event = json.loads(line)
                if event.get("event") == "dismiss":
                    self.dismissed.setdefault(event["device"], set()).add(event["spark_id"])
        except (OSError, ValueError, KeyError):
            pass

    def _read_feed(self):
        try:
            if self.feed_path.stat().st_size > FEED_MAX_BYTES:
                return None
            return json.loads(self.feed_path.read_text())
        except (OSError, ValueError):
            return None  # missing or half-written feed degrades to the unconnected state, never a 5xx

    def recent(self, device, query=None):
        limit = MAX_CARDS
        raw = (query or {}).get("limit", [None])[0]
        if raw is not None:
            try:
                limit = int(raw)
            except ValueError:
                raise SparksError("limit must be an integer") from None
        with self.lock:
            dismissed = frozenset(self.dismissed.get(device, ()))
        return build_recent(self._read_feed(), self.clock(), dismissed, limit)

    def interact(self, device, body):
        if not isinstance(body, dict):
            raise SparksError("body must be an object")
        extra = set(body) - {"spark_id", "event", "event_id", "position", "surface", "card_ids"}
        if extra:
            raise SparksError("unknown fields: " + ", ".join(sorted(extra))[:120])
        sid, event = body.get("spark_id"), body.get("event")
        if event not in EVENTS:
            raise SparksError("event must be one of " + ", ".join(EVENTS))
        if not (isinstance(sid, str) and ID.match(sid)):
            raise SparksError("spark_id invalid")
        record = {"ts": round(self.clock(), 3), "device": device, "spark_id": sid, "event": event,
                  "surface": "elements"}
        eid = body.get("event_id")
        if eid is not None:
            if not (isinstance(eid, str) and ID.match(eid)):
                raise SparksError("event_id invalid")
            record["event_id"] = eid
        pos = body.get("position")
        if pos is not None:
            if isinstance(pos, bool) or not isinstance(pos, int) or not 0 <= pos < 64:
                raise SparksError("position must be an int 0..63")
            record["position"] = pos
        ids = body.get("card_ids")
        if ids is not None:
            if not (isinstance(ids, list) and len(ids) <= MAX_CARDS and all(isinstance(i, str) and ID.match(i) for i in ids)):
                raise SparksError("card_ids must be up to 8 spark ids")
            record["card_ids"] = ids
        feed = self._read_feed()
        known = {sid} & {c.get("id") for c in (feed or {}).get("cards", []) if isinstance(c, dict)}
        known |= {sid} & {((feed or {}).get("hero") or {}).get("id")}
        record["known"] = bool(known)
        with self.lock:
            if eid and self._seen(device, eid):
                return {"ok": True, "recorded": False, "duplicate": True}
            self._append(record)
            if event == "dismiss":
                self.dismissed.setdefault(device, set()).add(sid)
        return {"ok": True, "recorded": True, "duplicate": False}

    def _seen(self, device, eid):
        try:
            tail = self.log_path.read_text()[-200_000:]
        except OSError:
            return False
        return any(f'"event_id":"{eid}"' in line and f'"device":{json.dumps(device)}' in line
                   for line in tail.splitlines())

    def _append(self, record):
        try:
            if self.log_path.stat().st_size > LOG_MAX_BYTES:
                os.replace(self.log_path, self.log_path.with_suffix(".jsonl.1"))
        except OSError:
            pass
        fd = os.open(self.log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.write(fd, (json.dumps(record, separators=(",", ":"), sort_keys=True) + "\n").encode())
        finally:
            os.close(fd)
