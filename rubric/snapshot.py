#!/usr/bin/env python3 -I
"""Rubric snapshot (numbers only, no transcripts): trailing-7d call rubric + Hermes-path cache hit + complaint-regex rate.
Appends one JSON line to history.jsonl and prints it. Run by the no-agent cron `z0live-rubric-snapshot` (hourly)."""
import datetime, json, os, sqlite3, subprocess, sys, time
HERE = os.path.dirname(os.path.realpath(__file__))
DATA = os.path.expanduser("~/.local/share/z0live/rubric")
sys.path.insert(0, HERE)
import complaint_rx
today = datetime.date.today()
since = (today - datetime.timedelta(days=7)).isoformat()
r = json.loads(subprocess.check_output([sys.executable, "-I", os.path.join(HERE, "call_rubric.py"), "--since", since, "--json"]))
snap = {"at": datetime.datetime.now().astimezone().isoformat(timespec="seconds"), "window_since": since,
        "calls": r["aggregate"].get("calls", 0), "rubric_pass": r["passes"], "of": r["of"], "aggregate": r["aggregate"]}
db_dir = os.path.join(os.path.expanduser("~/.hermes"), "profiles", r["profile"])
db = sqlite3.connect("file:" + os.path.join(db_dir, "state.db") + "?mode=ro", uri=True)
t0 = time.time() - 7 * 86400
row = db.execute("select sum(input_tokens),sum(cache_read_tokens),sum(cache_write_tokens) from sessions where started_at>? and source in('api_server','gui','subagent')", (t0,)).fetchone()
snap["hermes_cache_hit_pct"] = round(100.0 * (row[1] or 0) / max(1, (row[0] or 0) + (row[1] or 0) + (row[2] or 0)), 2)
msgs = [m[0] or "" for m in db.execute("select m.content from messages m join sessions s on s.id=m.session_id where m.role='user' and s.source in('gui','api_server','tui','local') and m.timestamp>?", (t0,))]
msgs = [m for m in msgs if len(m) <= 1500 and not m.startswith("[")]
snap["user_msgs_7d"] = len(msgs)
snap["complaint_rx_pct_7d"] = round(100.0 * sum(complaint_rx.flag(m) for m in msgs) / max(1, len(msgs)), 2)
with open(os.path.join(DATA, "history.jsonl"), "a") as f:
    f.write(json.dumps(snap) + "\n")
print(json.dumps({k: snap[k] for k in ("at", "calls", "rubric_pass", "of", "hermes_cache_hit_pct", "complaint_rx_pct_7d")}))
