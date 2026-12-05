"""The intent loop's round record as a TV/Dash page, keyed by round id, and the proof lines those displays leave.

usage: intent_loop_view.py publish RECORD.json [--artifacts DIR]
       intent_loop_view.py proof --channel tv|dash [--call CALL_ID] [--log TV_APP_LOG]

`publish` writes <artifacts>/intent-loop-<call8>/index.html (served by the TV now-server as /artifacts/<slug>/). The
page shows one panel per round: Grok's priority, the card Hermes named and its board receipt, the readout GPT-Live read
aloud and Grok's accept or redirect. When a device renders it, the page reports the round ids it put on screen to the
TV server's /api/tvlog, so the line in tv-app.log comes from the display, not from this process:

    05:12:03 100.x.y.z intent_loop shown channel=dash call=<call_id> rounds=il-abcd1234-r1,il-abcd1234-r2

The channel is the page's ?channel= (Dash's stage link sets channel=dash); a bare load is the TV. `proof` prints those
lines for one channel; its output is the --proof file intent_loop_accept.py reads.
"""
import argparse
import html
import json
import re
import sys
from pathlib import Path

PROOF = re.compile(r"\bintent_loop shown channel=(?P<channel>[a-z]{1,12}) call=(?P<call>\S+) rounds=(?P<rounds>\S*)")
DEFAULT_LOG = Path.home() / ".local/share/z0live/conductor/tv-app.log"
SETTLED = ("done", "stopped")

# Runs on the display. Reports only round panels that laid out (a panel the page failed to render is not proof).
BEACON = """<script>
(function () {
  var ch = (new URLSearchParams(location.search).get("channel") || "tv").replace(/[^a-z]/g, "").slice(0, 12) || "tv";
  function report() {
    var ids = [].slice.call(document.querySelectorAll("[data-round-id]"))
      .filter(function (el) { return el.offsetHeight > 0; })
      .map(function (el) { return el.getAttribute("data-round-id"); });
    var m = "intent_loop shown channel=" + ch + " call=" + document.body.getAttribute("data-call") + " rounds=" + ids.join(",");
    fetch("/api/tvlog?m=" + encodeURIComponent(m), {cache: "no-store"}).catch(function () {});
  }
  if (document.readyState === "complete") report(); else addEventListener("load", report);
})();
</script>"""

STYLE = """<style>
body{margin:0;background:#1e2030;color:#e6e9f5;font:28px/1.35 system-ui,sans-serif;padding:48px 64px}
header{margin-bottom:28px} h1{font-size:44px;margin:0 0 8px} .sub{color:#9aa3c7;font-size:24px}
.label{display:inline-block;background:#b0413e;color:#fff;border-radius:6px;padding:2px 10px;font-size:20px;margin-left:12px}
.rounds{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(560px,100%),1fr));gap:28px}
@media (max-width:700px){body{font-size:19px;padding:20px 16px} h1{font-size:30px} .rid{font-size:17px} dt{font-size:14px}}
article{background:#272a3f;border-radius:14px;padding:24px 28px;border-left:8px solid #5b6290}
article.accept{border-left-color:#4fb07a} article.redirect{border-left-color:#d9a441}
.rid{font:600 24px ui-monospace,monospace;color:#c3c9ee} dt{color:#9aa3c7;font-size:20px;margin-top:14px;text-transform:uppercase;letter-spacing:.06em}
dd{margin:2px 0 0} .card{font-family:ui-monospace,monospace} .bad{color:#ef7f7a} .pending{color:#7d84a8;font-style:italic}
</style>"""


def slug(record: dict) -> str:
    """intent-loop-<call8>: the same 8-char tail the round ids carry (il-<call8>-r<n>)."""
    tail = re.sub(r"[^A-Za-z0-9]", "", str(record.get("call_id", "")).rsplit("-", 1)[-1])[:8] or "unknown"
    return f"intent-loop-{tail}"


def _field(value: str) -> str:
    return html.escape(value) if value else '<span class="pending">pending</span>'


def _round(r: dict) -> str:
    receipt = r.get("receipt") or {}
    card = html.escape(r.get("card") or "")
    if not card:
        board = '<span class="pending">no card yet</span>'
    elif receipt.get("verified"):
        board = f'<span class="card">{card}</span> {html.escape(receipt.get("status", ""))}: ' \
                f'{html.escape(receipt.get("title", ""))}'
    else:
        board = f'<span class="card">{card}</span> <span class="bad">not verified ({html.escape(str(receipt.get("error", "no receipt")))})</span>'
    verdict = r.get("verdict") or ""
    said = f" — {html.escape(r['verdict_said'])}" if r.get("verdict_said") else ""
    rid = html.escape(r["id"])
    return (f'<article id="{rid}" data-round-id="{rid}" class="{html.escape(verdict)}">'
            f'<div class="rid">{rid} · round {int(r.get("n", 0))}</div><dl>'
            f'<dt>Grok · priority</dt><dd>{_field(r.get("priority", ""))}</dd>'
            f'<dt>Hermes · card</dt><dd>{board}</dd>'
            f'<dt>GPT-Live · readout</dt><dd>{_field(r.get("hermes_said", ""))}</dd>'
            f'<dt>Grok · verdict</dt><dd>{_field(verdict.upper())}{said}</dd></dl></article>')


def page(record: dict) -> str:
    rounds = record.get("rounds") or []
    state = str(record.get("state", ""))
    label = str(record.get("label", ""))
    refresh = "" if state in SETTLED else '<meta http-equiv="refresh" content="3">'
    tag = "" if label == "live" else f'<span class="label">{html.escape(label or "unlabelled")}, not a live call</span>'
    body = "".join(_round(r) for r in rounds) or '<p class="pending">Waiting for round 1.</p>'
    return (f'<!doctype html><html><head><meta charset="utf-8">'
            f'<meta name="viewport" content="width=device-width,initial-scale=1">{refresh}'
            f'<title>Intent loop · {len(rounds)} of {int(record.get("max_rounds", 2))} rounds</title>{STYLE}</head>'
            f'<body data-call="{html.escape(str(record.get("call_id", "")))}"><header>'
            f'<h1>Intent loop{tag}</h1><div class="sub">{html.escape(str(record.get("call_id", "")))} · {html.escape(state)}</div>'
            f'</header><section class="rounds">{body}</section>{BEACON}</body></html>')


def publish(record: dict, artifacts: Path) -> Path:
    """Write the page atomically; the TV lists it as the newest artifact."""
    d = artifacts / slug(record)
    d.mkdir(parents=True, exist_ok=True)
    tmp = d / ".index.html.tmp"
    tmp.write_text(page(record))
    tmp.replace(d / "index.html")
    return d / "index.html"


def proof(lines, channel: str, call: str | None = None) -> list[str]:
    """The tv-app.log lines in which a `channel` display reported the rounds it showed (optionally for one call)."""
    out = []
    for line in lines:
        m = PROOF.search(line)
        if m and m["channel"] == channel and (call is None or m["call"] == call):
            out.append(line.rstrip("\n"))
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Intent-loop round record: TV/Dash page and display proof lines.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("publish")
    p.add_argument("record", type=Path)
    p.add_argument("--artifacts", type=Path, default=Path.home() / ".local/share/z0live/tv-artifacts")
    q = sub.add_parser("proof")
    q.add_argument("--channel", required=True, choices=("tv", "dash"))
    q.add_argument("--call")
    q.add_argument("--log", type=Path, default=DEFAULT_LOG)
    a = ap.parse_args(argv)
    if a.cmd == "publish":
        print(publish(json.loads(a.record.read_text()), a.artifacts))
        return 0
    with a.log.open(errors="replace") as fh:
        lines = proof(fh, a.channel, a.call)
    print("\n".join(lines))
    return 0 if lines else 1


if __name__ == "__main__":
    sys.exit(main())
