"""Whole-utterance grammar. The board writer resolves selectors and the confirmation window."""
import http.client
import json
import os
import re
from pathlib import Path

PHRASES = {
    "pin": ("pin that", "pin it", "keep that", "save that"),
    "confirm": ("yes", "that's it", "that one", "exactly", "yes that's it"),
    "reject": ("no", "not that", "wrong one", "nope", "the other one", "no the other one"),
    "open": ("open it", "show me that"),
    "back": ("go back",),
    "clear": ("clear the board",),
    "expand": ("more like that",),
}
EXACT = {phrase: op for op, phrases in PHRASES.items() for phrase in phrases}
SELECTOR = r"[\w][\w ./'#:+-]{0,76}"


def parse(utterance):
    if not isinstance(utterance, str) or len(utterance) > 240 or "?" in utterance:
        return None
    text = utterance.casefold().replace("’", "'")
    text = " ".join(re.sub(r"[,!.—–-]+(?=\s|$)|[—–,]", " ", text).split())
    if text == "yes-that's it" or text == "yes-that's-it":
        text = "yes that's it"
    if op := EXACT.get(text):
        return {"op": op, "utt": utterance}
    if match := re.fullmatch(rf"the ({SELECTOR}) one", text):
        return {"op": "focus", "name": match[1], "utt": utterance}
    if match := re.fullmatch(rf"open ({SELECTOR})", text):
        return {"op": "open", "name": match[1], "utt": utterance}
    return None


def call_key(trace):
    path = getattr(trace, "path", None)
    return f"{path.parent.name}/{path.name.partition('-')[0]}" if path else None


def active(trace):
    call = call_key(trace)
    root = Path(os.getenv("Z0LIVE_RADAR", str(Path.home() / ".local/share/z0live/radar")))
    return bool(call and (root / call / "owner.sock").is_socket())


def dispatch(trace, intent):
    call = call_key(trace)
    if not call:
        return False
    conn = None
    try:
        conn = http.client.HTTPConnection("127.0.0.1", int(os.getenv("Z0LIVE_RADAR_PORT", "8793")), timeout=.25)
        conn.request("POST", "/api/radar/op", json.dumps(dict(intent, call=call)),
                     {"Content-Type": "application/json"})
        response = conn.getresponse()
        return response.status == 200 and json.loads(response.read(2048)).get("matched") is True
    except (OSError, ValueError, http.client.HTTPException):
        return False
    finally:
        if conn is not None:
            conn.close()
