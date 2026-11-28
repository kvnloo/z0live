"""HTTP response helper for an authenticated owner-only local route."""
from html import escape
import json

OWNER_ROUTE = "/owner/meetings/"
_HEADERS = {
    "Cache-Control": "private, no-store",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'",
    "Referrer-Policy": "no-referrer",
    "Cross-Origin-Resource-Policy": "same-origin",
}


def _render(record):
    def item(entry, label):
        sources = " ".join(f'<a href="#segment-{source}">#{source}</a>' for source in entry["source_ids"])
        return f'<li><strong>{escape(label)}:</strong> {escape(entry["text"])} <small>{sources}</small></li>'

    summary = "".join(item(x, x["kind"]) for x in record["summary"])
    notes = "".join(item(x, x["kind"]) for x in record["notes"])
    actions = "".join(item(x, x["owner"] or "Unassigned") for x in record["action_items"])
    transcript = "".join(
        f'<li id="segment-{x["id"]}"><strong>{escape(x["speaker"])}</strong> '
        f'<small>{x["start_ms"]}–{x["end_ms"]} ms</small><div>{escape(x["text"])}</div></li>'
        for x in record["transcript"]
    )
    return f'''<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>Private meeting record</title>
<style>body{{font:1rem/1.5 system-ui,sans-serif;margin:1.5rem auto;padding:0 1rem;max-width:48rem;overflow-wrap:anywhere}}
li{{margin-bottom:.6rem;white-space:pre-wrap}} li:target{{outline:2px solid currentColor}}</style>
<h1>Private meeting record</h1><p>Started: {escape(record['created_at'])}</p>
<p><a href="{OWNER_ROUTE}{record['id']}/record.json">View JSON</a></p>
<h2>Rolling summary</h2><ul>{summary or '<li>No summary yet.</li>'}</ul>
<h2>Notes</h2><ul>{notes or '<li>No marked notes yet.</li>'}</ul>
<h2>Action items</h2><ul>{actions or '<li>No explicit actions yet.</li>'}</ul>
<h2>Transcript</h2><ol>{transcript or '<li>No transcript yet.</li>'}</ol></html>'''


def meeting_response(store, meeting_id, *, authorize=None, format="html"):
    """Return (status, headers, body bytes); authorize must verify this request as owner.

    It runs before every read. No authorization by room join token, client-supplied
    speaker/role, URL possession or loopback source IP.
    """
    not_found = (404, {**_HEADERS, "Content-Type": "text/plain; charset=utf-8"}, b"Not found")
    if authorize is None or authorize() is not True or format not in ("html", "json"):
        return not_found
    try:
        record = store.record(meeting_id)
    except (KeyError, FileNotFoundError):
        return not_found
    if format == "json":
        content_type, body = "application/json", json.dumps(record, ensure_ascii=False)
    else:
        content_type, body = "text/html", _render(record)
    return 200, {**_HEADERS, "Content-Type": f"{content_type}; charset=utf-8"}, body.encode("utf-8")
