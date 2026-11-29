# Private meetings notes — integration contract

## Bot / local STT

```python
from meetings.notes import NotesStore

# Set this on the trusted recorder; use the same path for page and recall.
store = NotesStore(owner_profile_home / "meetings" / "notes")
meeting_id = store.create()  # once per call; keep in trusted bot state
segment_id = store.append(
    meeting_id, speaker=rtc_participant_identity, text=final_local_stt_text,
    start_ms=call_relative_start_ms, end_ms=call_relative_end_ms,
    event_id=stable_segment_key,  # optional; namespace by track if needed
)
```

Feed only final, nonempty segments with the identity from the authenticated
RTC track and a single call-relative clock (integer milliseconds). Never feed
provider transcript deltas or claim the speaker from recognized text. Late or
overlapping segment times are fine; reads sort by start time then source ID.
Replays with identical data return the original source ID. Reusing an event key
for different data raises `ValueError`; no overwrites. Reuse the meeting ID after
a recorder reconnect, and create a new one for each new call even in the same
room. SQLite calls are synchronous; offload writes from async RTC callbacks
(e.g. `await asyncio.to_thread(store.append, ...)`). Do not log transcript or
storage exception context containing the segment payload. No finish hook is
needed; each successful append is durable. Never publish IDs/results in room chat.

The private directory (`0700`) contains `records.sqlite3` (`0600`) and any
transient SQLite journal. Use a trusted local parent directory outside the
checkout, static servers and shared/backup sync trees. These mode checks are
not encryption or isolation from processes running under the same OS account.
The recorder stores no audio, calls no cloud service and does not index session history. Optional owner-approved follow-ups are described below.

## Owner-approved follow-ups (opt in)

Run the web gateway with the same `--notes-dir` as the meeting bot and supply
`--kanban-board`, `--kanban-assignee`, `--calendar-id`, and an absolute
`--gws-credentials-file` for the owner's existing gws OAuth credentials with
Calendar Events access. Set `--kanban-home` to an absolute Hermes home when
required. The gateway defaults to no writes if no destinations are configured.

In the call, the owner enters a calendar title, date, time, and zone, then
selects **Prepare approval**. The preview contains only actions attributed to
and spoken by the signed owner. It shows the target board and calendar, the
card text, and event time, and expires after two minutes. The owner taps
**Approve** or says “approve” on their own microphone. An updated preview or
changed owner actions requires fresh confirmation. A room data-channel notice
refreshes the owner UI only; it never grants authority or carries private text.

One confirmed batch per meeting. Cards go to triage, not to automatic agent
execution; the Calendar event has no invitees. The gateway reads each write
back before adding its ID to the private receipt and meeting record. A timed out
or interrupted write isn't retried automatically: inspect the destination if
an effect could not be verified. No guest, model, or transcript text can
invoke the writers directly.

`meetings.selftest_approvals` uses a disposable Hermes database and a recorded
Calendar mock. Do not point the fixture at a real calendar or shared board.

Notes are deterministic and extractive. `Note:`, `Decision:`, `Proposal:`,
`Question:` and `Blocker:` mark notes; `Action: ...` is unassigned,
`Action (Name): ...` explicitly names an owner, and a simple `I will` / `I'll`
commitment uses the authenticated speaker label. Missing owners are `null` in
JSON and **Unassigned** on the page. The rolling summary uses the last five
marked notes, or recent discussion excerpts when there are no marked notes.
This is a conservative English heuristic, not intent or speaker verification;
review cited evidence before acting. All items have local segment IDs.

## Private page and JSON

Mount only on a local, authenticated owner web surface. Do not add these to the
LiveKit/guest app, shared origin, unauthenticated loopback routes or static file
serving. Use an existing server-validated owner session on a separate origin
from guests; a room token, `Host`, loopback IP, URL possession, and request
role/speaker headers are not owner auth. Deny if the authenticator is unavailable.
Mount both GET routes and preserve every response header:

```python
from meetings.notes.web import meeting_response

# GET /owner/meetings/{meeting_id}             => format="html"
# GET /owner/meetings/{meeting_id}/record.json => format="json"
status, headers, body = meeting_response(
    store, meeting_id, format=format_for_this_route,
    authorize=lambda: auth.is_verified_owner(request),  # strict bool; server-side credential verification
)
# Return status, all headers and body as-is; do not log bodies, add CORS, or cache.
```

This helper has no listener, and denies both formats before touching storage
unless authorization returns `True`. The HTML makes no external requests and
notes/actions link to corresponding transcript anchors. JSON returns the same
private snapshot (transcript, summary, notes and action items).

## Hermes discovery

`meetings/notes` is also a standalone Hermes plugin package (manifest and
`register(ctx)`). Install/discover it as `meetings-notes` under a dedicated,
authenticated owner-only profile, and enable the `meetings-notes` toolset there.
`plugins.entries.meetings-notes.settings.owner_only` must be boolean `true`
for tools to be available. This setting attests that deployment is owner-only; it
is not per-call authentication. Never enable it in a profile used for guest,
group or shared-room dispatch, even if the guest prompt claims to be owner.
If using a nondefault recorder directory, set `state_dir` to the same absolute
path. Do not point guest profiles or their filesystem tools at the private store.

`meetings_notes(meeting_id)` resolves the local page, and `meetings_recall`
lists recent meetings or matches an optional literal case-insensitive phrase
locally. Both return dates, opaque IDs and relative owner-route paths only, never
snippets, owner labels or transcript text. Mount the routes above before making
these links available. In a hosted-model chat, omit sensitive search terms
from prompts/tool inputs; tool inputs may be captured by Hermes/the provider.

Synthetic tests: `python3 -B -m unittest meetings.notes_test meetings.test_meetings`.
