"""Freeze the adapter-overhead replay set: public film takes first, then recent real calls cut with replay.fixture.

    python bench/adapter_fixture.py TRACES_DIR OUT_DIR [--turns 200]

Real-call fixtures carry transcripts, so OUT_DIR stays local (never commit it). OUT_DIR/manifest.json pins every file
by sha256; bench/adapter_overhead.py --fixtures OUT_DIR refuses a set whose files do not match it.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import replay  # noqa: E402


def user_turns(rows):
    return sum(1 for r in rows if isinstance(r.get("rx"), dict) and r["rx"].get("type") == "turn.done"
               and (r["rx"].get("turn") or {}).get("role") == "user")


def real(trace: Path) -> bool:
    head = trace.read_text(encoding="utf-8", errors="ignore")
    return '"rtc_' in head and '"fixture-' not in head


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("traces", type=Path)
    ap.add_argument("out", type=Path)
    ap.add_argument("--turns", type=int, default=200)
    a = ap.parse_args(argv)
    a.out.mkdir(parents=True, exist_ok=True, mode=0o700)
    files, total = [], 0
    takes = sorted((HERE.parent / "fixtures" / "takes").glob("take*.jsonl"), key=lambda p: int(re.search(r"\d+", p.stem)[0]))
    for p in takes:
        rows = [json.loads(x) for x in p.read_text().splitlines() if x.strip()]
        n = user_turns(rows)
        files.append({"name": p.name, "source": f"fixtures/takes/{p.name}", "turns": n,
                      "sha256": hashlib.sha256(p.read_bytes()).hexdigest(), "public": True})
        total += n
    for trace in sorted(a.traces.glob("*/*.jsonl"), reverse=True):  # newest day/time first
        if total >= a.turns:
            break
        if not real(trace):
            continue
        rows = replay.fixture(trace)
        n = user_turns(rows)
        if n < 2:
            continue
        name = f"real-{trace.parent.name}-{trace.stem[:6]}.jsonl"
        data = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows)
        (a.out / name).write_text(data, encoding="utf-8")
        (a.out / name).chmod(0o600)
        files.append({"name": name, "source": str(trace), "turns": n,
                      "sha256": hashlib.sha256(data.encode()).hexdigest(), "public": False})
        total += n
    manifest = {"version": "adapter_fixture/1", "turns_wanted": a.turns, "turns_available": total, "files": files}
    (a.out / "manifest.json").write_text(json.dumps(manifest, indent=1))
    print(json.dumps({"files": len(files), "turns": total}))


if __name__ == "__main__":
    main()
