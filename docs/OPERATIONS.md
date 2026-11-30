# Desktop operations

## What this stack does beyond the plugin

The separately installed voice adapter and desktop broker have access beyond
the Hermes plugin's tools:

- The mobile GPT-Live adapter uses the host's Hermes `openai-codex` login for the
  profile selected by `Z0LIVE_OPENAI_HERMES_PROFILE`, falling back to
  `Z0LIVE_PRIMARY_HOST_PROFILE` (one must be set). Hermes
  owns token refresh; the adapter sends the access token to `chatgpt.com` with
  `Codex Desktop` client headers. It reads `~/.codex/auth.json` only when the
  legacy fallback is explicitly enabled. See [voice adapter credentials](../voice-adapter/README.md#credentials-and-trust).
- The desktop broker uses the same Hermes resolver for Realtime minting and
  Bidi signaling. It never reads the Codex CLI auth file or runs the Codex CLI.
  Protocol headers and response formats are unchanged.
- The stack reads every local Hermes profile's `state.db` in read-only mode to
  discover sessions and gather context. This is not limited to the profile
  that enabled the plugin.
- [`desktop/hermes_relay.py`](../desktop/hermes_relay.py) attaches to Hermes sessions through
  the gateway. It can steer a running turn (`session.steer`) or submit a
  prompt (`prompt.submit`) for the next turn. The database access is read-only,
  but relaying prompts can change what a session does.

## Host installation

The units in `deploy/*.service` use placeholders: replace `<repo>` with this checkout, `<data-dir>` with a private data directory outside it (for example `~/.local/share/z0live`), and `<hermes-home>` with the Hermes profile directory. The broker needs only Python ≥3.10 stdlib. The native
Hermes API host uses `hermes --print-runtime-command` to select the installed interpreter and imports
`APIServerAdapter` from the installed source (`Z0LIVE_HERMES_SOURCE` can override it).
It does **not** instantiate GatewayRunner or start messaging/cron/kanban. The profile's credentials and
native session storage are reused; the unique `z0live` session is not another writer for an existing CLI.

```bash
cd <repo>
chmod +x bin/z0live
install -d -m 700 <data-dir>
# Refuse/inspect existing targets before replacing any links.
# Copy the units, then fill in <repo>, <data-dir> and <hermes-home>.
cp deploy/z0live.service deploy/z0live-hermes.service ~/.config/systemd/user/
ln -s "$PWD/bin/z0live" ~/.local/bin/z0live
systemctl --user daemon-reload
systemctl --user enable --now z0live-hermes.service z0live.service
tailscale serve --bg --https=8791 http://127.0.0.1:8791
Z0LIVE_BASE_URL="https://<your-host>:8791" z0live pair s25 --qr
```

Set `Z0LIVE_BASE_URL` in both the broker and the pairing CLI environments to the
phone-accessible URL (for example, `https://<your-host>:8791`, replacing
`<your-host>` with your host name). There is no default. The broker can run on
loopback without it. QR pairing requires it; plain pairing prints just a
device token when no base URL is configured.

Install `qrencode` for QR output (Arch: `sudo pacman -S qrencode`). On the phone open
**z0live → Scan pairing QR → confirm**; when already paired the button is in Settings.
`z0live pair s25 --qr-png /private/new-pairing.png` writes a new **0600** PNG instead;
flags can be combined. Existing files and symlinks are refused. Delete the image after pairing.
QR modes never print a plaintext token/link, and pass the credential to qrencode through stdin,
not process arguments. If rendering fails the new device token is revoked. Without QR flags,
`z0live pair NAME` retains the printed token/deeplink fallback. Use it only in the intended
phone UI; do not paste it into chats or shell history. All QR/link tokens remain valid until
revoked (no short-lived activation exchange); protect terminal scrollback and QR screenshots.
Existing Tailscale routes remain untouched; this adds only port 8791. Never enable Funnel. User lingering
is already enabled on this host; services survive terminal logout and restart after crashes.

## Services/state

- `z0live.service`: `127.0.0.1:8791`, HTTP + one serialized bridge thread.
- `z0live-hermes.service`: `127.0.0.1:8644`, dedicated native API-only host; tools-free streaming liaison inference on loopback `8645` in the same process.
- Hermes session `z0live`, title `z0live`, locked `anthropic/claude-opus-5-5`, repository cwd.
- Existing Garden Room services/API port 8643 are not modified or reused as a second cwd.
- Data: `<data-dir>` (`Z0LIVE_DATA`, outside the public repository).
  - `devices.json`: hashed device verifiers, names/revocation; 0600.
  - `.hermes-api-key`: local API key; 0600, never shared with phones.
  - `broker.db{,-wal,-shm}`: sessions, events, jobs, inbox, native session pointer.
  - `sessions/ID.jsonl`: event archive; recovered from canonical SQLite after partial writes.
  - `traces/TURN_ID.jsonl`: private layer/model/native-run/usage replay snapshots; SQLite is canonical.
  - `.service.lock`, `.export.lock`, `.devices.lock`: singleton/interprocess serialization.
  - optional `service.env`: non-secret broker settings, loaded by systemd.
- Hermes transcript/run state remains in the host profile's native state.db; the broker never writes it.
- Journal: `journalctl --user -u z0live.service -u z0live-hermes.service -f`.

Optional remote routes are off unless configured. Set `Z0LIVE_SR_URL` to your
semantic router's OpenAI-compatible base URL (ending in `/v1`) to enable
`vllm-sr` lane bindings. `Z0LIVE_SYSTEM_MODEL_URL` is a separate, full chat
completions URL for phone-system model selection; without it, only the local
model fallback is used. Set `HERMES_VOICE_PHONE` to the ADB serial to enable
phone handoff. Passthrough screen mirroring uses local `adb` unless
`Z0LIVE_PASSTHRU_ADB` supplies another command prefix.

For broker voice, set `Z0LIVE_PRIMARY_HOST_PROFILE` to a named Hermes profile
signed into OpenAI. The Mac installer supplies it to the core LaunchAgent;
standalone installs set it in the broker's service environment. A nonblank
`Z0LIVE_OPENAI_HERMES_PROFILE` overrides it (`voice.env` on Mac, `service.env`
under systemd). Missing, `default`, or unavailable profiles fail closed on
credential-consuming requests. Caller profiles never select the login.
`Z0LIVE_HERMES_BIN` and `Z0LIVE_HERMES_SOURCE` can select a nonstandard Hermes
installation. Keep `voice-adapter/openai_login.py` in the same checkout.

Settings: `Z0LIVE_DATA`, `Z0LIVE_BASE_URL`, `Z0LIVE_PORT`,
`Z0LIVE_SUMMARY_SECONDS` (300), `Z0LIVE_IDLE_SECONDS` (120), `Z0LIVE_CORS_ORIGINS` (exact comma-separated
additional web origins), `Z0LIVE_HERMES_API` (loopback 8644). The service's own HTTPS origin is allowed.
Voice model/voice are intentionally pinned to `gpt-realtime`/`marin` for this chosen route; no hidden
provider fallback. Do not put passwords/provider credentials into this environment file.

## VoicePlan / liaison activation

See [ARCHITECTURE.md](ARCHITECTURE.md) and z0intelligence PR #174. Export `manifests/z0live_voice.v1.json` through `python -m z0int.voice_plan`, then install its complete JSON privately at `$Z0INT_HOME/config/z0live-voice-plan.json`, or point `Z0LIVE_VOICE_PLAN` at an exported file. No profile credentials are copied. New sessions store their own immutable plan; old sessions keep their bindings. The native host's explicit runtime-lock path disables implicit fallback for selected roles. Settings also include `Z0LIVE_LIAISON_API` (loopback 8645) and `Z0LIVE_WORKER_SECONDS` (120).

Run deterministic tests before restarting owner-path services. For real-provider testing use an isolated `Z0LIVE_DATA`, loopback broker port, temporary pairing and explicit data path in L2 CLI commands; never inject test progress into the owner's phone inbox. The active stack's regression test is `desktop/tests/live_voice_stack.mjs`. It uses real GPT WebRTC, Haiku, Opus, and at least two native Sol workers, not fake responses. No microphone recording is needed; this does not certify physical audio/TTS.

No audible summary/feedback-note/setup/backlog delivery: old records retain cursor/history but are silent. Forward client floor and barge state, queue local TTS against actual audio, and drop queued interrupted-turn speech. Native cancellation is confirmed only after reading the exact run's terminal state. A lost worker acceptance stays unknown for reconciliation, never false success.

## Recovery

```bash
systemctl --user status z0live.service z0live-hermes.service
systemctl --user show z0live.service z0live-hermes.service -p MainPID -p ActiveState
tailscale serve status
```

Jobs persist exact native request JSON and `native_key` before HTTP. New keys are `z0live-DIRECTORY_HASH-job-ID`; previously persisted requests keep the legacy `z0live-job-ID` key for lost-acceptance reconciliation.
After restart the bridge polls an existing run, rather than starting a new side-effecting turn. Terminal
failed/cancelled/interrupted runs are retained and reported, not replayed automatically. New runs follow
the native returned session ID if Hermes compresses. Reply insertion and completion checkpoint are atomic.
An unsuccessful setup seed blocks later jobs (`meta.seed_failed`): inspect the failed native run/provider,
then explicitly clear that flag and enqueue an appropriate recovery instruction; do not silently retry tools.
The broker's own retries have no authority to approve Hermes tools. Approval-required turns stay pending
and notify the phone to inspect the desktop. Keep serialized jobs intact while fixing upstream access.
Do not delete native sessions to fix OAuth. If GPT-Live reports an unavailable login,
check the `openai-codex` sign-in for the Hermes profile named in the error.

Events deduplicate on `(session_id,data.event_id)`; builtin/direct dispatch has queued acceptance semantics.
Do not blindly resend a direct/builtin work request after an ambiguous network timeout (inspect inbox first).
Device tokens have owner-level delegation power. Revoke a lost device and pair a fresh token; existing SSE
streams recheck revocation at their next 15-second heartbeat. Back up private data deliberately; do not
publish transcripts, tokens, native run dumps or the data directory.

To disable just this deployment:

```bash
systemctl --user disable --now z0live.service z0live-hermes.service
tailscale serve --https=8791 off
```

This leaves Garden Room, Telegram and other Tailscale routes running.

## Verification

Deterministic tests mock provider minting explicitly and cover auth/ownership, schema validation, JSONL
crash-tail repair, event dedupe/atomic rollback, active/end/idle summaries, builtin dispatch, inbox ordering,
native run idempotency, HTTP/SSE. No fake test output is treated as live evidence.

The opt-in `desktop/tests/live_webrtc.mjs` pairs a temporary test device, prints only the ephemeral secret
**length**, mints a real session, establishes a real headless Chromium/OpenAI text-mode WebRTC channel,
checks registered app tools, induces a real GPT `tell_hermes`, posts transcripts/tool receipts, explicitly ends,
then waits for native summary and marker-bearing note completion in canonical job receipts. Notes and summaries are never spoken; it checks empty speech after session end and an authenticated SSE connection. Use `live_voice_stack.mjs` for current active-session work replies, floor and worker cancellation.
It sends no host microphone/audio. It uses HTTPS through the real Tailscale Serve listener, not a proxy mock.
The test leaves private history/verifier receipts and revokes its disposable bearer after success.
The test's SQLite receipt inspection assumes the standard local data path.

`python3 desktop/tests/live_recovery.py` additionally exercises direct send, feedback, supplied summaries,
client-local action receipts and service restarts; run only when restarting this deployment is safe.
`python3 desktop/tests/live_inbox.py` checks the exact populated/empty HTTPS inbox wrapper and device
revocation without invoking OpenAI/Hermes or a phone action; it revokes its temporary pairing itself.
Recorded live results and scope limits: [VERIFICATION.md](VERIFICATION.md).
