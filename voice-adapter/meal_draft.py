"""Hand a spoken meal to the OpenNutriTracker fork as a DRAFT. stdlib only.

"log lunch: two eggs and toast" becomes one small JSON file in the app's
`meal-inbox/` folder on the phone. The app parses the words on the phone and
shows the draft for one tap; nothing is logged from here and there is no kcal
in the file. The folder is written over the pinned wireless adb that
bin/phone-adb already guards, so no listener or service is added anywhere.

Contract (v1), also read by lib/features/text_log/domain/meal_draft.dart:
  {"v":1,"id":"<=64 of A-Za-z0-9._-, equal to the file name>","source":"z0live",
   "text":"<=2000 chars","meal":"breakfast|lunch|dinner|snack"|absent,
   "created":"<ISO 8601>","status":"draft"}
"""
from __future__ import annotations

import json
import os
import re
import secrets
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional

PACKAGE = "com.opennutritracker.ont.opennutritracker"
INBOX = f"/sdcard/Android/data/{PACKAGE}/files/meal-inbox"
MEALS = ("breakfast", "lunch", "dinner", "snack")
MAX_TEXT = 2000
# Same rule as the app: a draft file is named after its id.
ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
# Secrets never ride in a meal sentence.
SECRET_RE = re.compile(r"(sk-[A-Za-z0-9]{16,}|ghp_[A-Za-z0-9]{20,}|xox[bp]-|-----BEGIN|bearer\s+[A-Za-z0-9._-]{20,})", re.I)


def outbox_dir() -> Path:
    state = Path(os.environ.get("XDG_STATE_HOME", str(Path.home() / ".local/state")))
    return state / "z0live/meal-outbox"


def make_draft(text: str, meal: str = "", source: str = "z0live", now: Optional[datetime] = None) -> Dict[str, Any]:
    text = (text or "").strip()
    if not text:
        raise ValueError("say what you ate")
    if len(text) > MAX_TEXT:
        raise ValueError(f"too long (max {MAX_TEXT} characters)")
    if SECRET_RE.search(text):
        raise ValueError("looks like a secret; not a meal")
    meal = (meal or "").strip().lower()
    if meal and meal not in MEALS:
        raise ValueError("meal is breakfast, lunch, dinner or snack")
    now = now or datetime.now().astimezone()
    draft: Dict[str, Any] = {
        "v": 1,
        "id": f"{now:%Y%m%dT%H%M%S}-{secrets.token_hex(2)}",
        "source": re.sub(r"[^a-z0-9._-]", "", source.lower())[:32] or "z0live",
        "text": text,
        "created": now.isoformat(timespec="seconds"),
        "status": "draft",
    }
    if meal:
        draft["meal"] = meal
    return draft


def stage(draft: Dict[str, Any]) -> Path:
    """Write the draft to the local outbox first, so a phone that is off loses nothing."""
    if not ID_RE.match(draft["id"]):
        raise ValueError("bad id")
    out = outbox_dir()
    out.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = out / f"{draft['id']}.json"
    tmp = path.with_name(path.name + ".new")
    tmp.write_text(json.dumps(draft, ensure_ascii=False) + "\n")
    os.chmod(tmp, 0o600)
    tmp.replace(path)
    return path


def phone_adb() -> Path:
    return Path(__file__).resolve().parents[1] / "bin/phone-adb"


def deliver(path: Path, run=subprocess.run) -> bool:
    """Push one staged draft into the phone's inbox, then drop it from the outbox."""
    dest = f"{INBOX}/{path.name}"
    proc = run([sys.executable, str(phone_adb()), "exec", "push", str(path), dest],
               capture_output=True, text=True, timeout=60)
    if proc.returncode != 0:
        return False
    path.unlink(missing_ok=True)
    return True


def flush(run=subprocess.run) -> Dict[str, int]:
    """Deliver every staged draft; the ones the phone could not take stay staged."""
    sent = kept = 0
    out = outbox_dir()
    for path in sorted(out.glob("*.json")) if out.is_dir() else []:
        if ID_RE.match(path.stem) and deliver(path, run):
            sent += 1
        else:
            kept += 1
    return {"delivered": sent, "waiting": kept}


def log_meal(text: str, meal: str = "", run=subprocess.run) -> Dict[str, Any]:
    """Create a draft and try to deliver it. Always a draft; the owner confirms in the app."""
    try:
        draft = make_draft(text, meal)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    path = stage(draft)
    delivered = deliver(path, run)
    return {
        "ok": True,
        "id": draft["id"],
        "delivered": delivered,
        "say": ("Drafted. Open the meal app and tap to confirm." if delivered
                else "Drafted, but the phone is not reachable. It will go over when it is back."),
    }


if __name__ == "__main__":  # python3 meal_draft.py "two eggs" [lunch]  |  python3 meal_draft.py --flush
    if sys.argv[1:] == ["--flush"]:
        print(json.dumps(flush()))
    else:
        print(json.dumps(log_meal(sys.argv[1] if len(sys.argv) > 1 else "", sys.argv[2] if len(sys.argv) > 2 else "")))
