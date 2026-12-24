# z0live on the Mac Studio

The Studio runs the whole voice stack natively under launchd. The desktop host's
copy keeps working from its own tree; nothing here depends on the desktop host.

## What runs

| LaunchAgent | Process | Listens | Job |
|---|---|---|---|
| `com.zer0.z0live.core` | `bin/z0live serve` | 127.0.0.1:8791 | Broker and lanes config: presets, spoken layouts, mid-call edits |
| `com.zer0.z0live.hermes` | `desktop/hermes_host.py` | 127.0.0.1:8644 | API-only Hermes host the core's lanes call |
| `com.zer0.z0live.voice` | `voice-adapter/mobile_live.py` | 127.0.0.1:9168 | Voice slot A |
| `com.zer0.z0live.voice-next` | `voice-adapter/mobile_live.py` | 127.0.0.1:9169 | Voice slot B |
| `com.zer0.z0live.proxy` | `voice-adapter/dashboard_proxy.py` | 127.0.0.1:9165 | Voice-live HTTP requests go to the active slot. Other traffic goes to the dashboard on :9119. |
| `com.zer0.z0live.lanes` | `voice-adapter/lane_server.py` | 127.0.0.1:8646 | Plain model calls for the adapter's model lanes |
| `com.zer0.z0live.gemma` (optional) | `llama-server` | 127.0.0.1:8650 | Local Gemma 4 E4B inference |

LaunchAgents load at login and log to `~/Library/Logs/z0live/<label>.log`. The active voice slot restarts after a crash. The inactive slot stays stopped between rollouts.

Call path: Hermes app → Tailscale HTTPS → proxy → adapter → GPT-Live (`gpt-live-1-codex`) over
the Codex ChatGPT login. Delegated work goes into the Hermes chat the call was started from.
Lane turns go adapter → core `/v1/lanes/turn` with the relay token.

## Install or repair

Wait until no Live Voice call is active. From the deployed checkout of the approved revision, run:

```sh
Z0LIVE_PRIMARY_HOST_PROFILE=<profile> ./deploy/macos/install.sh
```

The installer builds `voice-adapter/.venv` from `requirements.lock`, writes the LaunchAgent plists,
pairs the relay token once, and re-registers the jobs. It sets `HERMES_HOME` for
`com.zer0.z0live.hermes` to `$HOME/.hermes/profiles/<profile>` and sets `Z0LIVE_PRIMARY_HOST_PROFILE`
for `com.zer0.z0live.voice` to match. Use the installer rather than `kickstart` alone, which does not
reload changed plist environment variables. The separate Tek host is not managed by this installer.

After install, check that ports 8644 and 9168 listen on loopback. Send an authenticated request to
`/p/<profile>/v1/models` on port 8644 using the existing core API credential. Expect HTTP 200.
Then run one probe call and check `delegation.chat` and `delegation.done` for the same delegation
ID. Do not set the probe-only provider cap in launchd.

Run `install.sh` only in an idle maintenance window. It builds `voice-adapter/.venv`, pairs the relay token once, and re-registers the LaunchAgents, including the proxy. The first install of rolling restart switches the proxy to managed routing and starts with slot A. Do not rerun `install.sh` for routine adapter releases.

## State and secrets

- Data: `~/.local/share/z0live/` (`core/` broker DB and `.hermes-api-key`, `voice-traces/`, `call-briefs/`, `handoff.json`). Mode 700.
- Relay token: `~/.config/z0live/hermes-mobile-relay.token` (0600). The core stores only its SHA-256. Lost: `z0live revoke` the old device, delete the file, rerun install.
- Optional `~/.config/z0live/voice.env` (0600, bws-synced), read by `run.sh`. `GROQ_API_KEY` there turns on the Groq instant lane; without it the instant lane is warm Haiku.
  Set `Z0LIVE_TV_IP` to the Samsung TV's LAN IP to enable the adapter's read-only TCP probe on port 8002. Without a configured IP the note reports network status as unknown. The probe does not determine power or active input. The app foreground estimate uses the TV server's heartbeat age independently; if you override `Z0LIVE_TV_APP_FRESH_S`, use the same value for the TV server and the adapter.
  Set `Z0LIVE_CLAUDE_CONFIG_DIR` there to select another Claude CLI config directory. When unset, Claude CLI uses its normal lookup; the adapter does not forward an inherited `CLAUDE_CONFIG_DIR` or service secrets to its fast-lane Claude children.
- adb: `~/.local/bin/adb` (Google platform-tools). Phone needs Wireless debugging on.

### Keep delegation working across mobile sign-in refreshes

Compatible Android builds negotiate `z0live_ws_ticket: 1` when opening a call. The app mints a one-use ticket through its existing dashboard login for each new delegation socket. The adapter requests another ticket on an HTTP 403 upgrade refusal before submitting any turn. Older clients keep the bearer they opened the call with. No deployment secret is needed.

## Change the lanes live

Say it on the call, or type it in any chat that forwards to the call: "gimme 2 fast lanes, 1 large, no
council", "make the large lanes Opus", "switch to preset B". The core parses it (`lanes_intent.py`), applies
it to this call only and the voice confirms in one sentence. Presets live in `desktop/z0live_desktop/lanes.py`;
the default layout file is `$Z0INT_HOME/config/z0live-lanes.json` (`z0live.lanes.v1`, validated by `lanes_v1.py`).

The research layout also feeds advisory workers on action requests while answer tiers are enabled. The call uses Claude entries for private transcripts and starts at most six advisory jobs at a time. Advisory workers have no tools and do not carry out the requested action. The lane status reports jobs in flight on this call, not the TV pool total.

## Front door (one app URL, every call traced)

The Hermes app uses `https://<your-host>:9119` (tailnet only). Tailscale serve holds the
certificate and forwards to the z0live proxy on `127.0.0.1:9165`, which sends the voice-live paths to the
active voice slot (`:9168` or `:9169`). The adapter writes `~/.local/share/z0live/voice-traces/<day>/*.jsonl`. The proxy sends everything else to
the dashboard on `127.0.0.1:9119`. The proxy tells
the dashboard the app is on https (`HERMES_PROXY_FORWARDED_PROTO`), so session cookies are Secure; behind a
plain-http front door they are never sent back and every ws-ticket fails with `no_cookie`. Without it the app talks to
the dashboard directly, calls run on stock Hermes voice (no lanes, no brief, no trace), and the only sign of
a call is `ws_ticket_minted` lines in `~/.hermes/logs/dashboard-auth.log` (what happened on 11-19).

The dashboard therefore binds loopback: in `~/Library/LaunchAgents/com.kvn.hermes-dashboard.plist` use
`hermes dashboard --host 127.0.0.1 --port 9119`, restart it (`launchctl kickstart -k
gui/$(id -u)/com.kvn.hermes-dashboard`; not during a call), then run `deploy/macos/install.sh`. Check:
`tailscale serve status` lists `:9119 -> http://127.0.0.1:9165`, and every z0live port and the dashboard
listen on 127.0.0.1 only.
Read a call: `voice-adapter/trace_report.py <trace.jsonl>`.

## Roll out an adapter release

For a normal release, run `deploy/macos/release.sh [commit]` only when both `lsof -nP -iTCP:9168 -sTCP:ESTABLISHED`
and `lsof -nP -iTCP:9169 -sTCP:ESTABLISHED` show no connections and TV `/api/now` explicitly reports `call.live=false`.
Do not treat an unavailable TV status as idle. `deploy-when-idle.sh` is only for `--install`.

The script exports a merged tree with `git archive`, builds its venv at the final path, then removes write permissions
from the release. The roller reads latency receipts directly from `~/.local/share/z0live/latency/receipts/<sha>`,
using the release directory's basename. No receipt links are needed in the export. When running from a worktree
without a venv, set `Z0LIVE_RELEASE_PYTHON` to the Studio's existing adapter interpreter. The script refuses to
replace a legacy worktree or interrupted build in place.

For an already prepared release, the underlying roller is:

```sh
./deploy/macos/rolling-restart.sh /absolute/path/to/prepared-release
```

The script checks that the active slot is serving, then starts the inactive slot. Before switching, it verifies the inactive slot's LaunchAgent PID and requires `/_z0live/ready` to confirm that Hermes can resolve the GPT-Live OpenAI login. The check does not open a model session. Only then does the script update `~/.local/share/z0live/voice-slots/route.json` atomically. The proxy stays up and sends new session offers to the new slot. Status and diagnostics also follow the active slot, so proxy diagnostics no longer show calls that are draining on the old slot.

Requests already forwarded to the old slot finish signaling before it receives `SIGTERM`. Open calls stay on their original WebRTC peers. The old adapter exits when those calls end or when `DRAIN_SECONDS` expires. A drain timeout can still end a call. The script never uses `kickstart -k` or sends `SIGKILL`.

- If startup fails, new calls stay on the active slot. Check the candidate's log in `~/Library/Logs/z0live/`. Merge a fix and build a new release; do not edit the export.
- If the script reports that the old slot is still draining, the cutover has already happened. Run `./deploy/macos/rolling-restart.sh` without arguments to finish. A new rollout cannot start until the previous slot exits.
- Keep the last three successful release dirs, and any extra dirs still pinned by a slot or needed by the rollback watcher. The release script does not delete existing releases. To roll back manually to a previous export, run `release.sh` with its commit so the latency receipts are refreshed against the current live slot. Do not edit `route.json` by hand or run `install.sh` while a call is open.
- Voice configuration applies to the next call. It does not need a restart.

### Check the GPT-Live login

Mobile GPT-Live uses the selected host Hermes profile's `openai-codex` (ChatGPT subscription) login,
not the caller's Hermes profile. `Z0LIVE_OPENAI_HERMES_PROFILE` wins if set; otherwise the adapter uses
`Z0LIVE_PRIMARY_HOST_PROFILE` (`poteto` on Studio). If neither is set, GPT-Live fails rather than choosing
`default`. The legacy Codex CLI fallback does not satisfy rollout readiness.

On Studio, probe the adapter slot directly, not the dashboard proxy (substitute `9169` for slot B):

```sh
curl -fsS --max-time 50 http://127.0.0.1:9168/_z0live/ready
```

Expect HTTP 200 with `ready: true` and the adapter PID. A missing or unusable login returns 503;
the slot log names the profile or missing setting without exposing credentials. A successful check
is cached for up to 60 seconds. `/health` checks only whether the adapter is serving, not the login.

### Isolated verification

From `voice-adapter/` in a prepared checkout, run:

```sh
Z0LIVE_DESKTOP=$PWD/../desktop env -u PYTHONPATH .venv/bin/python -m unittest -v test_openai_login test_rolling_restart
```

The tests run the deployer, proxy, and both adapters on temporary loopback ports. They check that a missing login keeps the old slot active. A successful cutover sends new calls to the new slot and updates the lane prompt in the first call. The first call's ledger and recent turns remain available, and gaps between received audio frames stay under 300 ms. These tests do not exercise launchd, real credentials, or hosted model readiness.

### Adopt model lane changes in an open call

On the next tier-lane request, a call on an older slot loads the compatible `tiers.py` from the active read-only release. The lane layout, prompt, brief formatting, and model race use the selected release for that whole request. In-flight requests keep their original lane code. WebRTC, the ledger, the call history, and Hermes delegation stay in the original adapter process. Incompatible or unavailable releases leave the existing lanes in place.

Both releases must support `LIVE_LANE_ABI = 1`. A call opened before handoff support shipped cannot adopt this first release. Releases that change the adapter itself, the separate lane server, or the legacy instant/Fable/relay lanes still require their normal rollout. Use relative imports for new release-local dependencies in `tiers.py`, with a top-level import for standalone use.

Studio promotion waits until calls are idle. A real mid-call test needs a rollout path approved for that test. Open a call on a handoff-capable release and make one request that reaches the tiers. After the compatible release takes over, make another tier-lane request on the same call. Check that the trace contains `lanes.release_changed` with the expected `previous_sha` and `release_sha`, followed by `lanes.tier` for the same request ID and new release. The media adapter stays on its original release.

### Future design: replace the full conversation worker

The lane handoff does not replace conversation policy or delegation. A full worker swap would let an open call adopt those changes without renegotiating WebRTC.

- A long-lived media holder owns the phone and provider transports, data channels, audio routing, and call lifecycle. It keeps a bounded local event buffer and remains responsible for mute and hangup while a worker changes. Restarting this holder still ends its calls.
- A reloadable brain worker owns conversation policy, lane dispatch, and delegation. The holder and worker exchange versioned messages over a private Unix socket. Tag messages with call and turn IDs, sequence numbers, and a worker generation. Keep private chat and Telegram data local, and replay only the state the new worker needs.
- Warm a candidate worker and check schema compatibility before switching. At a turn boundary, checkpoint the old worker, replay events after that checkpoint, then switch command ownership to the new generation. Discard stale commands and deduplicate side effects by action ID. If the candidate fails before the switch, keep the old worker. If the new worker fails afterward, keep audio and hangup working and reattach a compatible worker from the latest checkpoint.

Prove the design by swapping workers mid-call on isolated ports. Check continuous audio, unchanged peer connections, ordered turns, and no repeated delegation. Repeat with a rejected checkpoint and a worker crash before and after the switch. Use Level 1 to roll out changes to the media holder itself.

## Call trace events

- `context.sent` records what the adapter sent to the voice, not what the model read.
  `turn_id` is a call-local caller turn number. `0` is call setup. Delayed delegation
  answers keep the requesting turn's ID. `leg` identifies the primary or guest voice.
  The row includes the wire `type`: `session.update` for Grok instructions,
  `signaling.session` for GPT-Live setup instructions, `conversation.item.create`
  for Grok text and tool results, or the GPT-Live context append types.
  Instruction rows contain `instructions_sha256` and `instructions_bytes` over UTF-8.
  Other rows contain the exact `texts` plus `channel` and delegation `did` when applicable.
- `user.reaction` records four booleans per finalized caller turn. `barge_in` uses
  caller audio onset and recent non-silent audio sent to the phone. It estimates
  overlap at the adapter, not at the phone speaker. `repeat` compares token sets
  against the previous three caller turns at Jaccard similarity ≥ 0.6.
  `correction` matches English cues such as "no,", "I meant", and "wait", plus
  Tamil cues such as `இல்ல` or `illa`, `நான் சொன்னது` or `naan sonnadhu`, and
  `காத்திரு` or `kaathiru`. `frustration` matches cues such as "bro", "already told",
  and "what?", plus `டேய்` or `dei` and `ஏற்கனவே சொன்னேன்` or `erkanave sonnen`.
  The phrase table matches Tamil script and case-insensitive romanized forms in the
  same turn. It does not transliterate arbitrary text. These labels are heuristics,
  not judgments about intent.

`chunks()` budgets context appends in UTF-8 bytes, not characters or model tokens.
The byte cap is 500. Tamil-script code points take three bytes each, so the cap
fits at most 166 of them in a chunk with no other characters. The local test
measures encoded bytes and checks that joining chunks recovers the input. The token
bound is inferred from the byte cap, not measured with the provider's tokenizer.

`Z0LIVE_TRACE_AUDIO=1` writes a 16 kHz mono PCM WAV beside the JSONL when caller
frames arrive. It records only caller audio and writes silence for adapter-muted
frames. It is off by default. `HERMES_MOBILE_VOICE_TRACE=0` disables both files.
These files stay local by default. Share call trace data only with providers that
already saw it. Keep Telegram, chat history, and owner messages local.

## Model lanes (fast, medium, slow)

When the voice delegates a question, the fast tier races beside the Hermes turn. The first short, usable fast
answer goes to the voice. Slower tiers get the same call context plus that answer and return a correction or SKIP.
The adapter checks the audio timestamp and transcript before sending one correction. It drops stale corrections
after a newer ask. Hermes is the fallback when no fast answer was heard. Action requests get an acknowledgment;
Hermes handles the action. Answer-lane counts are separate from running background TV agent jobs.

`lane_server.py` (LaunchAgent `com.zer0.z0live.lanes`, 127.0.0.1:8646) makes plain model calls through the
primary profile's logins: the Claude subscription, and a separate Hermes Codex login for GPT
(`HERMES_HOME=~/.hermes/profiles/<profile> hermes auth add openai-codex`). Don't adopt `~/.codex`: GPT-Live uses
that token family, and sharing it logs one of them out. Change the models per call without a restart by
writing `~/.config/z0live/tiers.json` in the shape of `tiers.TIERS`. `Z0LIVE_TIERS=off` in the voice plist
restores the older instant/Fable/relay lanes.

Check one request end to end (real GPT-Live, synthetic speech, real lanes, Hermes faked after 20 s):
`PROBE_HERMES_DELAY=20 PROBE_ASK="Can you find out how deep the Mariana Trench is?" Z0LIVE_TIERS=on ... context_probe.py`;
the receipt's `spoken` lists when each part was said. The trace has `lanes.tier` for model results,
`lanes.spoken` for lines sent to the voice, and `lanes.heard` when the fast line was confirmed in audio and transcript.

### Opt in to the Gemma fast lane

`install.sh` registers `com.zer0.z0live.gemma` when both prerequisites exist:

- Executable `~/.local/opt/llama.cpp/b12527/llama-b12527/llama-server` with Metal support.
- Readable `~/.local/share/z0live/models/gemma4-e4b.gguf` (Gemma 4 E4B Q4_0).

The LaunchAgent uses Metal for all layers, two slots, and an in-memory prompt cache. Verify startup with
`curl -fsS http://127.0.0.1:8650/health`. Expect `{"status":"ok"}`.

The `local` provider in `lane_server.py` reads `Z0LIVE_LOCAL_BASE_URL` at startup. It defaults to
`http://127.0.0.1:8650/v1`. Set a different loopback HTTP API base URL in the lane server's environment only
if needed. `first_s` measures the first visible streamed text; `/v1/ask` returns after generation completes.

After the coordinator deploys the new lane server, use [the proposed tiers file](examples/tiers-gemma.json)
to opt in. It races Gemma against three Haiku 5.5 calls and leaves medium and slow at their repo defaults.
Back up any existing `~/.config/z0live/tiers.json` before replacing it. Restore the previous file to roll
back, or remove the override if you were using the repo defaults. The installer does not edit this file.

To check the text lane without touching the live adapter, start a separate `lane_server.py` under the
Hermes runtime with `Z0LIVE_LANE_PORT=18646`. From `voice-adapter/`, run both checks against that port:

```sh
export Z0LIVE_LANE_URL=http://127.0.0.1:18646/v1/ask
.venv/bin/python slm_bench.py --hosted local:gemma4-e4b
.venv/bin/python bench/gemma_race.py
```

The race check compares the proposed fast tier to the same three Haiku lanes without Gemma. It sends only
fictional context and measures time to the first usable text reply, not time to speech.

To switch it on in one step, run `deploy/macos/apply-when-idle.sh`. It waits until no call is open, checks that
the rolling-restart slots are installed (it runs `install.sh` only if they are not), starts
`com.zer0.z0live.gemma`, restarts `com.zer0.z0live.lanes`, writes the tiers file above (backing up the old one)
and checks one local answer through the lane server. If that check fails, it restores the old tiers file.
`deploy/macos/apply-when-idle.sh --check` only reports open calls: exit 0 when idle, 3 when a call is open.

## Hearing lane results away from the TV

The voice adapter uses the TV server's `/api/needs` presence verdict, which includes
TV app heartbeat age. Missing or stale presence defaults to spoken results. Saying
you're away from the TV, that it's off, or asking to hear results keeps that mode on
for the rest of the call, even if a fresh heartbeat arrives.

“Just tell me the results” reads the existing results for the current call, without
starting another lane or chat run. Results from older requests start with “On your
earlier request”; the adapter reads up to two of those per caller turn and keeps the
rest for later. The `lanes.readback` and `lanes.card_earlier_spoken` trace events list
the card IDs handed to the voice.

## Two voices on one call

When the primary is GPT-Live, choose a guest in `~/.config/z0live/voices.json`. The adapter reads it at the start
of each call. Changing it does not restart or affect an open call.

`{"guest":"grok"}` keeps the regular Grok guest. To make Grok the intent manager and GPT-Live the chief of staff:

```json
{"guest": {"engine": "grok", "role": "intent-manager"}}
```

The intent manager can recommend or redirect priorities, not authorize actions as the caller. The optional
`guest.template` path loads a short, explicitly selected text brief into Grok's instructions; only point it at
material approved for the Grok provider. The adapter does not read or send a whole repo automatically.
`deploy/intent-manager-seed.md` is a work-only seed distilled from z0id `docs/NORTH_STAR_20MIN.md` and
`docs/DIGITAL_IDENTITY.md` (dd52709); it has no chat history or personal data.

**Intent loop (`intent_loop.py`).** With the intent-manager role, the owner starts a bounded loop by naming Grok and
the loop ("Grok, run the intent loop"). Each round: Grok states ONE priority; Hermes gets one run for it (delegation
id = round id `il-<call8>-r<n>`) and must name ONE kanban card; the card is read from the board now (read-only), and
an unverified card never goes to Grok; GPT-Live reads the answer aloud; then Grok is prompted and must say "accept" or
"redirect" (a redirect becomes the next round's priority). After two rounds the loop stops; "Grok, stop the loop"
ends it early. Trace events `intent_loop.armed|round_opened|receipt|primary_read|verdict|done` carry the round ids,
and the round record is written to `~/.local/share/z0live/intent-loop/<call_id>.json` for the TV and Dash to show.
Live acceptance needs both voices (`guest.said` + the primary's reading) per round before `call.closed`, and the same
round ids on the TV and in Dash; a card id alone does not pass. Grok's accept is advice, never the owner's approval.

Both voices receive the same bounded call snapshot (opening brief, recent turns, current live facts and request
ledger) at startup, at periodic recap refreshes, and when GPT-Live's session is renewed. Grok's instructions take
the latest snapshot in place of the previous one. Silent notes carry the voices' replies, and GPT-Live is told
whether Grok's audio actually made it onto the call output. Check `guest.context`, `guest.done` and `guest.played`
in the call trace; a transcript alone does not prove audio played.

For a GPT-Live guest instead:

```json
{"guest": {"engine": "gpt-live", "profile": "tek", "name": "tek", "voice": "ember"}}
```

Address Tek as `tek`, `teknium`, `டெக்`, or `டெக்னியம்`. Both GPT-Live sessions use the host's Codex ChatGPT
login but have separate WebRTC sessions and distinct voices. Tek's voice does not get the primary's brief or
helper lanes. Tek's Hermes gets the call's context with each request: the written brief the primary opened with (the
same one, read once per call, without the voice-only framing), the chat the call opened from and the call's recent
words (`Call.host_context`). Without it, "the glass crash in PR 28" was looked up in the wrong repo
(11-22 film call, take 7). A primary hand-off on the oneshot path (no linked chat) gets the same context.

| Failure | Decision for two GPT-Live sessions |
| --- | --- |
| Tek loses the floor on a breath, pause, or `mm` | One call-local floor tracks the owner, reason, and start time. Provider turn boundaries and word timestamps drive the exchange. Mic onsets do not. An unnamed substantive turn after the reply returns to the primary. An explicit redirect can transfer the floor earlier. After 20 seconds idle, the floor returns to the primary unless Tek still has an answer in progress. Addressing Tek again restarts the 20 seconds. |
| The people on the call talk to each other | When the chat the call opens from says more than one person is at the phone (`This call has two people at the desk, ...`; `call_brief.people`), the floor starts with the people (`people_on_call`). A bot takes it only when named, or with a request (an imperative or a question) that begins while one of its replies plays or within 20 s after one ends; a reply it began after the caller started (and the caller cut off) does not count against it. Any other substantive turn moves it to the people (`people_talk`): neither voice is heard, neither delegates, and both get one silent note that what they said was not heard. A bot that was asked for something earlier takes the floor in the people's next 1.5 s pause to give its answer (`answer_ready`). An idle Tek returns the floor to the people, not to the primary. |
| A name is mentioned but not addressed | Accept a direct address at the start or within an utterance, such as `One thing, Tek, what shipped?`. `Tell Tek later` does not claim the floor. `Hermes, take this` or `back to Hermes` redirects it. A handoff phrase moves the floor only to a known voice name, so `Tek, back to you` and `back to the budget` do not, and it never overrides a direct address to Tek in the same turn. |
| Late guest or primary delegation | A voice delegates only while it holds the floor: a request addressed to Tek never runs in the primary's Hermes, and the reverse. Each answer waits only for its own leg's floor. On that floor it is sent at once, even while the voice is speaking, and a fast lane's guess still waiting is dropped when Hermes's answer for the same request arrives or the caller has asked something newer. An answer is delivered once that voice starts an audible reply; a barge-in does not replay it. If the voice stays silent for 15 seconds after it is free, or the floor moves first, the answer is sent once more, then dropped with `floor.answer_dropped`. The queue lives until the call closes. |
| Both voices answer or a muted reply leaks into the app | One output track selects one leg, never mixes PCM, and keeps a suppressed reply muted through its end. An audible reply keeps playing after the provider's `turn.done` until the output has been quiet for 0.3 s. The same decision filters assistant transcript events before they reach the app or call history. |
| Echo and barge-in | Keep the phone's acoustic echo cancellation. Do not mute the mic during playback. Reject recent matching playback text and short backchannels as interruption evidence. Confirmed caller speech cuts the selected leg's audio and transcript and clears buffered guest PCM. Detection is limited by the subscription provider's transcript delay; the in-process probe does not test room acoustics. |
| Guest transport dies | Keep the primary connected and queue one spoken disconnect notice. Transfer stranded guest answers to the primary with attribution. The guest Hermes host is still separate from the primary's chat. |
| The sessions lose conversational context | Send accepted spoken lines to the other leg as silent developer notes, up to 1,500 characters per reply and 12,000 per destination per call. |
| Two legs cost more CPU | Inspect and meter the mic once before fanning it out. Keep only the latest mic frame per leg. Skip guest resampling off-floor, use a view for peak detection, and reuse silence buffers. A Studio probe sample showed Opus encode/decode and resampling on the media path; it was not a production CPU comparison. |
| A floor change is hard to explain | Read `floor.changed` for the speaker and reason, `floor.barge_in` for interruptions, `floor.answer_queued` / `floor.answer_sent` / `floor.answer_dropped` (with a `reason`) for delivery, and `floor.delegation_dropped` for a request made off the floor. |

In the 11:35 call, Tek claimed `Hey Tek` at 84.736 s. A 35 ms mic burst revoked it before the 87.029 s guest
delegation. The primary speech at 105 s was the result of an older delegation. A silent leg can also keep one
provider turn ID open across multiple exchanges. The adapter separates new speech by provider word timestamps
so an old cumulative final cannot claim the floor again.

Run the guest's API-only Hermes host separately from the primary host on `:8644`. From the repo root:

```sh
Z0LIVE_HERMES_SOURCE="$HOME/.hermes/hermes-agent" \
Z0LIVE_HERMES_BIN="$HOME/.hermes/hermes-agent/.hermes/bin/hermes" \
python3 desktop/hermes_host.py --profile guest
```

This binds `127.0.0.1:18644` and `HERMES_HOME=~/.hermes/profiles/guest` without starting messaging or
schedulers. Use a sandboxed profile made for guests, never the owner's: no memory, skills, MCP, credentials
or host tools (on the Studio, the `guest` profile: `platform_toolsets.api_server: []`, `memory_enabled: false`).
Set `voices.json` `profile` to the same name; the adapter reads `~/.config/z0live/guest-hosts/<profile>.key`. The host creates a private profile-specific API key. The guest uses a fresh Hermes voice session
per call. It never falls back to the primary's chat if its host is unavailable. If you change the host's
`--port`, match it with `Z0LIVE_GUEST_HOST_PORT` in the voice adapter.

**Adding a guest by voice, for one call** (`voice-adapter/guest_join.py`): with `voices.json` at `{}`, say
"add Tek to the call" (also "bring PC in" or "get Tek on the call"). the owner's turn and the voice's delegation of it both
run the same join, at most once in 20 s. Hermes says only "One sec.", the guest's session starts, and the guest
answers in its own voice: "Hi, Tek here." Tek speaks as `ember`, PC as `cove`, and Hermes stays on
`sol`. "Remove Tek from the call" (or "Tek, you can go") ends the guest. Hermes says "Tek is off the call
now." and drops anything Tek had not said yet. `voices.json` is never written. A profile can join only when
it has `guest-hosts/<profile>.key` and a host port: `Z0LIVE_JOIN_HOSTS` (JSON `{name: port}`), else
`~/.config/z0live/join-hosts.json`, else tek on `Z0LIVE_GUEST_HOST_PORT` (18644) plus `ask_bot.hosts()` (pc 18645).
Only one guest can be on a call. Real-session check: `.venv/bin/python live_join_probe.py OUT [tek|pc]` (writes
report.json and phone.wav).

`{"guest": "grok"}` still selects Grok (requires `hermes auth add xai-oauth`; no guest Hermes tools).
`{"guest": ""}` disables the guest. `Z0LIVE_VOICES_FILE` selects an alternate file for a probe without touching
live config. `Z0LIVE_GUEST=off` disables the guest for that adapter process.

To test without the phone, run `voice-adapter/context_probe.py` in-process with the guest host running and an
alternate voices file. Set `HERMES_VOICE_ENGINE=gpt-live`, `PROBE_GAP=15`, `PROBE_LISTEN=55`, and
`PROBE_ASK="Hey, can you hear me? || Tek, what's one thing you shipped this week? || Thanks. What's 12 times 12?"`.
Use `PROBE_PAUSE=0.55` and put `~` inside a turn to insert a 550 ms pause. Use `PROBE_SAVE` and
`PROBE_SAVE_IN` for local phone and caller WAVs. Check both signaling answers and `session.started` events.
Match `guest.delegation.done` against the Tek host session, then check `floor.answer_sent`, the transcript,
and the output audio. Primary and guest delegations both run by default. Set `PROBE_HERMES_FIXTURE=1`
to record primary requests without running them. Guest delegations still use the real Tek host.

## Primary hand-offs and call limits

Every hand-off goes into the chat the call was started from, through the dashboard's `/api/ws`, so it
runs with that chat's context, tools and approvals and shows in the app like a typed message. A call
from a new chat (no app history) falls back to a `hermes chat --oneshot` turn. Those turns never wait
for each other: a turn that lands while the profile's voice session is busy runs beside it in a session
of its own (`delegation.hermes` traces when each run starts), up to `HOST_MAX` (3) per call. On the
chat path a request that lands while the call's chat turn runs goes to a background agent beside it,
up to `SIDE_MAX` (3). Past either bound a request waits in the call's line, first in first out, and
the voice says at once that it hasn't started and its number in line (`delegation.queued`, then
`delegation.dequeued` with `waited_s` when it starts). A queued request gets no "still working on it"
receipt. At most `QUEUE_MAX` (3, `Z0LIVE_QUEUE_MAX`) wait; past that the voice says it can't take the
request now and it never runs (`delegation.refused`). A request past the bound is never submitted
into the busy chat: the dashboard would redirect the running turn, so it got no answer of its own
and the running request got the redirect's words. A request that lands while the chat is busy with a
turn the call didn't start still joins that turn (receipt `steered` or `redirected`) and is answered
by its one final message. The adapter does not resubmit a failed turn because Hermes may
already have acted. The API-only host on 8644 serves the core's lanes, not call hand-offs: a
per-call API conversation ran hand-offs one at a time with no one to approve tools (11-20 night).

### One chat per project group (`topic_sessions.py`)

A background agent is a new `bg_*` session every time: 86 of them on 11-28, most of them cold
repeats of the same few projects. Now each hand-off is sorted into a project group first (z0live
calls, Grok and xAI, TV dashboard, Dash and S Pen, Meetings, Phones and cameras, GPU workstation, Tokens and
routing, Hermes, else `general`). It then runs as a turn of that group's chat, titled
`z0live · <group>`. The chat is found by exact title (`session.list {title}`, which follows a compacted
chat to its newest part) or created once with the group's repo as its folder. Follow-ups see the
group's earlier turns, and the chat shows in the app under its project. A request with no project
word stays in the call's last group for 5 minutes (`Z0LIVE_TOPIC_STICKY_SECONDS`).

A new group chat's first turn gets the anchored chat's memory. Its first turn on each call gets the
call brief. Later turns get only the call's last few lines and the ledger. A turn that lands while
the group chat is busy is queued behind the running turn (`queued: true`); it never steers into it.
Past `Z0LIVE_TOPIC_DEPTH` (2) requests in one group, or when the dashboard refuses before the submit,
the request runs beside the chat as a background agent, as it did before. Traces:
`delegation.topic` (group, why, chat, created, status), `delegation.topic_overflow` and
`delegation.topic_refused`. Groups can be replaced with `~/.config/z0live/topic-groups.json`.
`Z0LIVE_TOPIC_SESSIONS=0` turns the whole feature off.

The guest leg and `ask @bot` key their API-server session by group and day
(`z0live-guest-<group>-<YYYYMMDD>`, `z0live-ask-<caller>-<group>-<YYYYMMDD>`), not by call. If that
session answers 409 (busy), the request falls back to the call's own session.

Check it with `voice-adapter/topic_replay.py <day>`, which counts sessions before and after from the
day's traces and `state.db`, and with `voice-adapter/live_topic_probe.py`, which runs two turns on
the real dashboard in a probe group chat and then archives it.

`HERMES_VOICE_MAX_CALL_SECONDS` defaults to 14400. Each GPT-Live leg uses its own advertised expiry.
The adapter prepares a silent replacement and swaps it in at a quiet boundary if time allows.
The new primary gets the original call brief and a bounded recap. Tek gets its guest persona and a
bounded call-only recap, never the primary's brief (its Hermes gets the call's context with each request). Primary renewal does not touch
Tek's transport. Tek renews independently and keeps the same Tek Hermes session. The phone WebRTC
connection, floor, and answer queues stay in place across both swaps. If Tek's replacement fails and
the old guest disconnects, the primary gives one notice and relays any stranded guest answers.

`HERMES_VOICE_PROVIDER_CAP_SECONDS` can force a shorter provider deadline for a probe. At a 90-second
cap, allow at least 65 seconds before the follow-up ask. Look for `call.renewed`, `guest.renewed`
(if enabled), and spoken recall on the same call.

## Pick the voice model

```sh
bin/z0live engine            # show
bin/z0live engine grok       # Grok Voice (grok-voice-latest) via the server's xAI API key
bin/z0live engine gpt-live   # GPT-Live over the ChatGPT subscription (default)
```

It sets `lanes.voice.actor` in the lanes config (validated write, hot-reloaded); the next call uses it.
Set `XAI_API_KEY` in the service's vault-managed `voice.env` for both the Grok engine and the Grok guest.
Use a key from an xAI API team with Realtime Voice access. Hermes's Grok subscription login does not
substitute for this key. `voice-adapter/xai_secret.py` sends it only to xAI's mint endpoint and uses the
short-lived client secret for the Realtime WebSocket.
`HERMES_VOICE_ENGINE` in the adapter's environment overrides the config.

### The local engine (opt-in, off by default)

```sh
deploy/macos/local-voice.sh on       # start the local voice server, then `z0live engine local`
deploy/macos/local-voice.sh off      # `z0live engine gpt-live`, then stop the server once no call is open
deploy/macos/local-voice.sh status
```

`local` runs the whole voice on the Studio: smart-turn v3.2 endpointing at 200 ms of silence, Liquid
LFM2.5-Audio ASR and TTS, Gemma 4 E4B for the reply (`voice-adapter/local_voice_server.py`, job
`com.zer0.z0live.local-voice`, `ws://127.0.0.1:8656`). On 50 replayed turns it answers in about 0.55 s from speech
end to first audio (GPT-Live: about 1.35 s). Gemma answers small talk and general questions; anything it can't
answer (reply SKIP) goes to Hermes as an `ask_hermes` request and the answer is read out verbatim.

Each call that asks for it is admitted at call start only when the server is up, 1-min load per CPU is at most
0.67, macOS memory pressure is normal and at least 256 MB of swap is free (`Z0LIVE_LOCAL_*` env overrides).
Otherwise that call runs GPT-Live from its first second; the trace says why (`engine.admission`,
`engine.unavailable`). It never switches engines mid-call. `setup` (run by `on`) builds its own venv from
`voice-adapter/local_voice.lock` and copies the models to `~/.local/share/z0live/local-voice/`.

## Verify

Run these checks on the Mac where the proxy is bound to loopback.

```sh
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:9165/api/status          # 200 (dashboard via proxy)
curl -s http://127.0.0.1:9165/api/audio/voice-live/status                          # 401 without a Hermes login
cd voice-adapter && PATH=$PWD/.venv/bin:$PATH PROBE_ASK="What's the capital of Australia?" \
  env -u PYTHONPATH .venv/bin/python context_probe.py /dev/stdin <<< '[]'
```

The probe drives the real subscription voice with synthetic speech: `heard` must match the ask and
`catch_up_speech` must be empty. Real calls leave traces in `~/.local/share/z0live/voice-traces/<day>/`
(`trace_report.py` summarizes them).

## Known gaps (2026-11-19)

- Engines: GPT-Live, Grok Voice and the opt-in local engine (`on_device`) work. Switching engines mid-call is
  not built. The local engine has not been qualified on real phone audio, hard reasoning or tool use.
- The phone app must use `:9165`. Taking over `:9119` means rebinding the dashboard to loopback.
- The semantic-router lanes (`Z0LIVE_SYSTEM_MODEL_URL`) point at the k3s cluster, which is being moved to a Studio control plane.
