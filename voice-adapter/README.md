# Hermes mobile subscription voice adapter

Local deployment for the official Hermes Android beta's built-in Live Voice mode.

## What runs

- `hermes-mobile-subscription-voice.service` listens on `127.0.0.1:9168`.
- The existing `hermes-drive-web-proxy.service` routes only the exact
  `/api/audio/voice-live/{status,session,diagnostics}` endpoints to it.
- Other dashboard and chat traffic is unchanged. The Hermes dashboard/gateway is not restarted.
- Both services are user services and persist across login/reboot under the owner's existing service setup.

## Credentials and trust

The existing Hermes dashboard validates every native bearer via `/api/auth/me`.
Missing, invalid and cookie-only authentication is rejected before voice sessions can be created.
GPT-Live uses Hermes's `openai-codex` ChatGPT subscription login, not `OPENAI_API_KEY`.
The host service's `Z0LIVE_OPENAI_HERMES_PROFILE` overrides `Z0LIVE_PRIMARY_HOST_PROFILE`.
One must name a signed-in Hermes profile; there is no implicit `default`. This is
independent of the caller's chat profile. The adapter
uses the installed Hermes launcher (`HERMES_BIN`) and source (`HERMES_AGENT_SOURCE`
for a nonstandard installation). Hermes resolves credentials and refreshes them near
expiry. The adapter receives only the access token and ChatGPT workspace ID, never a
refresh token. An unavailable login returns HTTP 503 on GPT-Live call setup and names
the configured profile. The direct `/_z0live/ready` endpoint checks the same Hermes
login before a rolling restart can switch voice traffic, without starting a model session.

`Z0LIVE_CODEX_CLI_FALLBACK=1` temporarily enables the old `$CODEX_HOME/auth.json`
(default `~/.codex/auth.json`) and Codex app-server refresh path if Hermes cannot supply
a usable login. Leave it unset for normal operation: no Codex CLI is needed, and the
two programs should not refresh copies of the same login. This fallback is for call
setup only and never passes the rollout readiness check.
No account credentials are returned to the phone. Audio and transcripts are never
persisted; diagnostics contain peer state, event-type counters and frame counts only.

## Media and protocol

The mobile client uses `session.delegation.created`, `session.*_transcript.delta`,
`session.thinking.append` and `session.commentary.append`. Codex subscription voice
uses `delegation.created`, `input_transcript.added`, `output_transcript.added`,
`turn.done`, and `delegation.context.append` / `session.context.append`.

Two WebRTC peers on the owner's host bridge audio and translate these data-channel
messages. Audio therefore goes phone -> owner's host -> OpenAI, rather than directly
phone -> OpenAI. Delegated work still belongs to the phone's existing Hermes chat.
Quiet progress and speakable final results remain distinct. Unknown/foreign delegation
IDs are rejected, transcript finals are deduplicated, and app mute silences input frames.
The subscription voice is `gpt-live-1-codex`, voice `sol`.

## Listening / brainstorming mode

`listen_mode.py` adds a call mode beside the default `active`: `listening` (silent-first
brainstorming) and `paired` (the same, while a meeting bridge feeds guest context).

- In: `{"type": "session.mode.set", "mode": "active"|"listening"|"paired", "epoch"?: <int>}` from the owner's
  phone or bot channel (`owner` is accepted as `active`). Guest-marked payloads
  (`speaker`/`role`/`source` = `guest`, or `guest: true`), guest-profile calls and shared rooms are refused.
- Out: `{"type": "session.mode.state", "mode", "epoch", "ts"}` (monotonic integer `epoch`) after every set or switch, and
  `{"type": "session.mode.note", "kind": "idea"|"decision"|"ask"|"summary", "text", "speaker", "ts"}`
  for each captured note.
- The owner can also switch modes by voice, with a short standalone command ("listen mode",
  "just listen", "back to active", "stop listening"). Saying the phrase inside a longer sentence
  does not switch, and guest context never does.
- While listening, turns that don't address the voice are kept in a rolling transcript (30 s, at most
  800 chars) and mined for notes. They are never answered and never delegated. An explicit ask
  ("file an issue for ...") is only noted unless the owner addresses the voice ("Hey Hermes, ...").
  An addressed turn runs once, as its own words, with the bounded transcript in the Hermes prompt
  and one call-scoped brainstorm topic. Speculative lanes, workers and action acks are off, and
  banter is traced as `user.ambient`, not `user.reaction`. A reply that lands more than 60 s after
  its request (`LISTEN_STALE_TTL_S`) is not spoken. It becomes a `summary` note instead.
- Ghost cards ("a raised hand"): a final answer that would speak while listening but may not (stale, or for a
  request this mode never started) and an explicit owner ask become a silent candidate, never speech:
  `{"type": "session.mode.candidate", "status": "shown"|"withheld"|"accepted"|"dismissed", "id", "kind":
  "answer"|"ask", "preview" (scrubbed, <= 280 chars), "request" (bounded), "epoch", "ts"}`. A card is `withheld`
  while the caller or the voice is talking and is sent again as `shown` once both are quiet. The owner's phone or
  bot answers `{"type": "session.mode.candidate.act", "id", "action": "accept"|"dismiss", "epoch"?}`: accept
  speaks the held answer once (or dispatches the held ask's whole clause once, with what was said around it as
  context), dismiss drops it. `accepted` is sent only once the answer was handed to the voice. The optional
  `epoch` is the card's own, echoed back: it guards against acting on a different card under a reused id, not
  against a mode switch. The provider, a guest call and a guest-marked payload are refused with only a trace
  (`listen.candidate_refused`). An unknown id, a mismatched epoch, a second act on the same card or an answer that
  could not be spoken is refused and reported back to the owner's channel as the card's current status plus
  `"refused": "unknown"|"epoch"|"final"|"unspoken"` (`"status": "unknown"` when the call has no such card). Guest
  context can never make or act on a card, and failure lines are never carded. Each transition is traced
  (`listen.candidate`, metadata and sizes only) and appended to the brainstorm file (`"kind": "candidate"`; the
  card's words only on its first `shown` line). The adapter keeps the last 32 cards per call. Progress lines and
  lane cards are still dropped, not carded.
- Notes are the one thing this mode writes to disk: one JSONL file per call under
  `Z0LIVE_BRAINSTORM_DIR` (default `~/.local/share/z0live/brainstorms`, mode 0600). Nothing is
  sent to the voice provider before the caller's first turn (latency gate). Each switch adds one
  short silent mode note.

Calls close with the app/provider/transport, after an unsuccessful 35-second connection
setup, or at a 30-minute safety limit. At most two simultaneous calls are allowed.

## Host delegation (Android 1.0.0 workaround)

Hermes Android 1.0.0 (versionCode 21) compiles `Regex("(?U)\\s+")` while formatting the voice
transcript for a `session.delegation.created` event. Android's ICU regex engine rejects `(?U)`,
so each delegation stopped the call with "Syntax error in regexp pattern near index 3".
The adapter now keeps delegation events away from the phone. It runs the delegated request
on the host with `hermes [-p <profile>] chat -q <request> --oneshot -Q`, using the profile from
`X-Hermes-Profile`/`?profile` (existing profiles only, else default), and returns the answer
to the voice model as the Agent Final Message. Failures are spoken. Each run resumes the profile's
last voice session (`--resume`) while it was used within 30 minutes
(`HERMES_MOBILE_VOICE_SESSION_IDLE`), so follow-ups like "yes, do it" keep their context;
turns per profile run one at a time, and a failed resume falls back to a fresh session.
They are still not the phone's open chat. To apply code changes without cutting a live call,
run `systemd-run --user ./restart_when_idle.sh`. Set
`HERMES_MOBILE_VOICE_CLIENT_DELEGATION=1` to restore client delegation once the app is fixed.

## Verification

```sh
.venv/bin/python -m unittest -v test_mobile_live test_routing
.venv/bin/python live_speech_smoke.py
```

The deterministic suite includes a real localhost two-peer WebRTC fixture, bidirectional
audio frames, data-channel delegation/results, mute/close, auth rejection, and exact
proxy routing. These fixtures are not claims about external provider behavior.

`live-speech-smoke-receipt.json` records a separate actual OpenAI subscription session
using an offline-synthesized generic spoken utterance, not the owner's microphone.
Both peers connected; the provider transcribed the utterance, emitted a client delegation,
accepted a scripted connection-fixture result, and returned the expected spoken answer
with non-silent received audio frames. The scripted result is not a Hermes tool run.
The earlier context-only `live_smoke.py` can connect but does not reliably elicit speech
when no user utterance has occurred; use the acoustic test above as the repeatable oracle.
The actual handset microphone, audible reply, delegation into a real chat, and acoustic
interruption still require the owner to exercise Live Voice. Do not report those as
verified merely from the smoke receipt.

## Operations

```sh
systemctl --user status hermes-mobile-subscription-voice.service
journalctl --user -u hermes-mobile-subscription-voice.service --since '5 minutes ago'
```

Deployment unit: `~/.config/systemd/user/hermes-mobile-subscription-voice.service`.
Proxy activation: `~/.config/systemd/user/hermes-drive-web-proxy.service.d/mobile-subscription-voice.conf`.
Proxy source: `dashboard_proxy.py` in this folder (vendored from the desktop host's chief-of-staff `tailnet_dashboard_proxy.py`; `HERMES_DASHBOARD_UPSTREAM` and `HERMES_PROXY_PORT` set the dashboard address and listen port).

To roll back voice routing without changing Hermes, remove only the named proxy
activation drop-in, daemon-reload, and restart only the proxy. Then disable/stop the
adapter service. Keep the earlier WebSocket subprotocol fix in the proxy.

## Live call regressions

Every real call in `~/.local/share/z0live/voice-traces` (50 or more events) has a scrambled fixture in `fixtures/calls/` and a replay test in `test_call_regressions.py`; `fixtures/calls/INDEX.md` lists trace -> fixture -> test.

    python -m pytest test_call_regressions.py        # replays all calls (~5 min)
    python bench/take_fixture.py check               # exit 1 if a new real call has no fixture
    python bench/take_fixture.py calls               # cut the missing fixtures, rewrite the ledger and INDEX.md (reads the store only)

A call's failure counts (lost, promised, duplicate finals, held, ...) and answer times are pinned: a change may lower them, not raise them (lost, promised, held and finals-into-a-reply move with real-time scheduling, so they get a small allowance). Re-cut after a fix lowers a count.
