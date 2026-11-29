# Mid-call voice swap

## Existing behavior

- `mobile_live.start_subscription` opens the phone adapter's GPT-Live subscription leg (Sol by default; the reviewed preference store supplies the next session's voice). `SubscriptionLeg` already rotates expiring GPT-Live sessions while preserving the phone peer and output clock.
- `grok_leg.py` implements a Grok primary WebSocket; `guest_voice.py` implements a separately configured guest and floor gating. Neither was a replacement for an in-progress GPT-Live primary.
- `lanes.voice.actor` in `~/.z0int/config/z0live-lanes.json` selects the engine at call open. The Studio file read `voice_plan` during inventory. The local candidate never rewrites that file.
- The separate desktop OpenAI Realtime path defaults to Marin; the reviewed preferences affect its next mint, not an existing connection. [OpenAI Realtime Conversations](https://developers.openai.com/api/docs/guides/realtime-conversations) documents that voice cannot change once the session emits audio.

## GPT-Live phone preset handoff

With `Z0LIVE_MIDCALL_VOICE_SWAP=1`, a finalized standalone `Switch to Ember` on a single-voice GPT-Live phone call starts a new subscription leg. The old leg remains active while the candidate establishes its data channel and receives its first media frame. The candidate gets the existing opening persona, recent transcript, and bounded ledger pointers as context rather than new work. At a quiet boundary, the same phone peer selects the candidate and requests one spoken confirmation; the old provider closes. The existing backup-first preference store records the original utterance after successful cutover. A rejected candidate leaves the old voice and preference untouched. `Next call` commands retain their old behavior.

### What the real GPT-Live endpoint does, and how the handoff copes (isolated loopback runs, 11-28)

- **The old voice answers the command itself.** GPT-Live delegates "Switch to Ember" to the client and speaks its own acknowledgement ("One sec.", "Sure, switching now.", "On it"), whose `turn.done` lands ~2.4 s later. The finalized swap command now sets `swap_hush` on the old provider: that reply's audio is zeroed at the phone bridge (`output_swap_hushed` frames), its words stay off the phone transcript and the recap, and its open turn does not hold the cutover. The hush lifts at once when the owner speaks again (`owner_spoke`), when any speakable line is handed to the old provider (worker result, needs line: `line_handed`), or when the switch fails (the old voice then says so audibly). Approval, mute, floor and the post-signaling `voice_swap_allowed()` recheck are unchanged. If the provider starts the acknowledgement before the user turn is final, the frames before the final are heard (observed: 0-6 frames, up to ~120 ms).
- **The new session is seeded during prewarm.** Persona, environment and recap go to the candidate as soon as its session starts (`voice.swap_seeded`); `SubscriptionLeg.seed()` counts each item until its `session.context.appended`. The cutover waits until the candidate is settled: every item acknowledged, no unrouted candidate audio (`speaking()`), and its own unprompted reply ("Mm-h", "Hey", a context echo) over (closed, or silent for 1 s). `SWAP_SETTLE_CAP_S` (3 s) bounds the wait for acknowledgements only; an audible candidate reply is never cut into. Inactive candidate events are traced as `candidate.rx` / `candidate.audio_on`. A pre-cutover reply that finishes after the cutover is kept off the phone unless the model carried it on into new words.
- **Recap.** Swap commands and earlier confirmations are left out of the new voice's recap, and the header no longer says "stay silent" (the third real switch never spoke its confirmation with both present). It asks for the next final message word for word. After a cutover no `session.update` is sent to the new session (the endpoint refuses instruction updates) and environment pushes wait `SWAP_ENV_HOLD_S` (5 s).
- **Latency floor.** The endpoint places every context item on the session's real-time stream (~400 ms per full `MAX_APPEND_BYTES` item, 200 ms for a short one). The 14-item seed queues the confirmation at stream ~5.2-5.4 s, so it cannot be spoken sooner than that after the new session starts, however early the cutover is. Measured on the fixed candidate: finalized command → cutover 1.9-2.0 s, cutover → first new-voice audio 3.8-4.0 s, command → first new-voice audio 5.7-6.0 s. Under 1 s is not reachable with an on-demand session; the remaining lever is a smaller seed (fewer items), which changes what the new voice knows and is the owner's call. Separately, 3 of ~12 real swaps saw the endpoint sit on the queued confirmation for 11-18 s.

Both flags are disabled by default. Native Dash/Bidi calls and guest/duplex or meeting calls are not supported by these handoffs. Qualify with an isolated real-provider test and an output recording; the normal input-only trace WAV cannot prove what the listener heard. The replacement's first media frame may be silence; it is not evidence the confirmation has been spoken. Apply only with `/api/now` reporting `call.live == false` and no voice trace newer than 120 seconds, preserving the prior release for rollback.

## Primary actor handoff (GPT-Live <-> Grok Voice, Grok presets)

`voice-adapter/actor_switch.py`, opt-in with `Z0LIVE_MIDCALL_ACTOR_SWAP=1` (independent of the GPT-Live preset flag). Existing pieces it reuses: `grok_leg.GrokLeg` (Grok primary socket, subscription-dialect events), `SubscriptionLeg`/`Speaker` (replaceable GPT-Live transport, one phone RTP clock), `voice_prefs` (backup-first voices.json), and the `z0live engine` write of `lanes.voice.actor`.

- Commands: a finalized, standalone owner turn such as `Switch to grok_voice`, `Switch to Grok`, `Switch back to GPT Live`, `Switch to voice_plan`; on a Grok call, `Switch to Rex` (or a described voice) changes the Grok preset. `Next call`, hypothetical, negated, partial, guest-profile and delegation-paraphrase wording never starts a handoff. A preset name is never read as an engine change.
- Make-before-break: the candidate (new GrokLeg, or new SubscriptionLeg) is prewarmed inactive. Its input is muted (Grok: `pump()` drops frames; GPT-Live: `Microphone` sends silence) and its output is not routed. Grok is ready on `session.updated`; GPT-Live on data channel + first media frame + connected peer. The cutover waits for a quiet turn boundary (no open user or assistant turn, 350 ms quiet both ways, no approval) and re-checks the call still allows a switch.
- Seed: persona (+ the owner's saved delivery rules) and a bounded recap (the protocol's last 8 turns, max 3,200 chars) + the last 12 request-ledger pointers. The call brief, guest snapshot and environment-only notes are not re-seeded.
- Cutover: the old provider is marked inactive first (its late events, including a Grok socket's `session.closed` or a GPT channel close, are dropped and never close the call), turn state resets, the Speaker's source changes, one `This is the new voice.` is requested in the new voice, then the old provider closes. The Call, handset peer, RTP timestamps, `item_of`, lane state, relay, approvals and floor are the same objects throughout. A switch back to GPT-Live restarts the session-renewal timer; renewals stop while Grok is the primary.
- Save only after success: an actor switch writes `lanes.voice.actor` exactly as `z0live engine` does (only `actor` + the revision tag change; refused when the existing file does not validate, so the owner's lanes are never replaced with defaults). A Grok preset change writes only `voices.grok` through `voice_prefs.apply`. A failed candidate leaves both files byte-identical and says "I couldn't switch voices. Nothing changed."
- Fails closed (spoken "can't switch the live voice on this call; nothing changed", no candidate created): guest/duplex/passthru calls, muted, approvals pending, or a Grok call opened without the flag (no relay/Speaker to swap under). `HERMES_VOICE_ENGINE` still overrides the saved actor at call open (traced).
- Grok preset changes use a new session rather than an in-session `session.update` voice change. A third-party page claims the latter works, but the official xAI Speech-to-Speech page does not state that it does. The new-session path matches GPT-Live and reseeds the same way.

Replay: `python -B -m unittest test_actor_switch` (set `Z0LIVE_ACTOR_SWAP_METRICS=/abs/path.json` to keep the metrics). It covers GPT->Grok->Grok(rex)->GPT on one call, the reverse from a Grok-opened call, a candidate that errors and closes before ready, a refused secret mint, stale callbacks from the failed candidate, the retired GrokLeg and a real retired `SubscriptionLeg`, a turn opened during prewarm (taken by the old voice; cutover waits), the next turn after cutover, an in-flight Hermes worker result (lands once, new voice only), guest profile, unbound partial, `next call`, a disabled flag, unsupported modes and an invalid lanes file.

Metrics separate **padding** (locally generated silence: the track is running) from **speech** (fixture provider PCM following the confirmation request; `GrokOutput.frames` counts the same split live). The fixture's speech delay is a fixed 300 ms (`FIXTURE_REPLY_S`), not a vendor measurement. None of this is handset-audible evidence.

## Desktop direct OpenAI Realtime candidate

Same flag (`Z0LIVE_MIDCALL_VOICE_SWAP=1`, read by the desktop broker). With it unset the broker never advertises the swap and `gesture-client.mjs` behaves as before; the only client difference is the extra `voice_swap` capability string in its mint context.

Flow (`desktop/z0live_desktop/voice_swap.py`, `desktop/realtime-voice-swap.mjs`, `desktop/gesture-client.mjs`):

1. The model calls `set_voice_preference`. The broker reads the owner's **finalized** transcript for the response's input item (the existing `realtime-final:<item>` binding), never the model's arguments. A standalone "switch to / use <voice>" (named or described, no other changes, no "next call") on an eligible call returns a single-use swap grant instead of saving. One grant per input item and one open switch per call.
2. The page answers the old model with a silent `switching` receipt (no continuation, so the old voice says nothing) and posts `POST /v1/realtime/swap`. The broker mints a second credential for the **same broker session id** whose instructions carry the persona, the last 12 transcript lines (≤300 chars each, ≤3000 total) and the last 12 tool-call ledger pointers (name, call id, result recorded or not; no arguments), plus an instruction not to greet, restate or redo them.
3. The candidate connects with a silent audio sender (`addTransceiver`, no track) and a muted output element. It cannot hear, answer or barge in.
4. Cutover happens only once the candidate has its data channel, remote media and a connected peer, **and** the floor is a turn boundary: no response active or being created, no tool call pending, the owner not speaking, no model or preview audio playing, no queued receipts, and 350 ms of quiet. The page then moves the same microphone track onto the candidate sender (`replaceTrack`, so capture and mute state carry over and the mic is never reopened), checks the floor again, unmutes the candidate, mutes and detaches the old output and closes the old provider. Exactly one output element is ever unmuted.
5. The new peer speaks one confirmation (`This is <Voice>.`, `tool_choice: none`). After that response finishes (or after 10 s), the page commits `cutover` and the broker writes the original utterance through the existing backup-first `voice_prefs.apply` store. A replayed commit returns the same receipt and does not write again.

Failure and replay controls: a rejected SDP, no media within 15 s, a provider `error` while staged, no boundary within 15 s, barge-in before the grant arrives, the call ending, a mint failure or an expired grant (30 s to mint, 45 s staged) all close the candidate, keep the old voice and commit `failed`, which never writes a preference. When the switch fails, the old voice says once that it couldn't switch, waiting for a free floor. Events from a retired or staged peer never change call state. In-flight tool results go to the peer that asked for them, and cutover waits for them. Inbox results relay through whichever peer owns the call, once. A tool call from the new peer before the owner has spoken on it is refused as `voice_handoff_replay` without executing. Worker operations, lanes, call ids and the event log stay keyed to the one broker session.

Scope: owner-paired `web` (gesture-client) realtime sessions only. Voice-scoped `z0bridge:` identities cannot reach the swap routes, and Dash/Bidi, attached Hermes calls, the voice-adapter phone path, and guest or duplex calls are out of scope.

Latency definition: t0 = the page receives the broker's grant for the finalized command. `command_to_cutover_ms` = t0 → the candidate owns mic and output. `command_to_confirm_audio_ms` = t0 → the candidate's first `output_audio_buffer.started`. The page reports both in the commit, and the broker stores them in the `voice-swap:<id>` receipt event. Replay numbers are synthetic (faked provider, no network). With an idle floor they mostly reflect the 350 ms quiet hold, so they are not a production or audible-gap measurement.

Desktop replay (real broker in-process, real page callback in a vm, OpenAI transports faked):

```sh
cd desktop && python3 -B -m unittest tests.test_voice_swap
```


## Replay

In `voice-adapter`, use the existing adapter venv and run:

```sh
Z0LIVE_DESKTOP=../desktop HERMES_MOBILE_VOICE_LANES=0 \
Z0LIVE_SWAP_REPLAY_WAV=/absolute/path/voice-swap-fixture.wav \
python -B -m unittest test_voice_swap test_voice_prefs test_mobile_live test_grok_leg test_guest_voice
```

The new three-swap replay drives finalized turns through the real call/protocol and checks continuity of transcript, request mappings, lane state and RTP timestamps, as well as a single confirmation request per swap. The WAV contains tagged synthetic PCM frames, not vendor speech: the replay times finalized-command receipt to the first sampled replacement frame. It does not establish a handset audible gap or confirm the provider spoke the exact line. The focused suite also runs the existing aiortc loopback subscription rotation checks.
