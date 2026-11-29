# Mid-call voice swap: phone GPT-Live candidate

## Existing behavior

- `mobile_live.start_subscription` opens the phone adapter's GPT-Live subscription leg (Sol by default; the reviewed preference store supplies the next session's voice). `SubscriptionLeg` already rotates expiring GPT-Live sessions while preserving the phone peer and output clock.
- `grok_leg.py` implements a Grok primary WebSocket; `guest_voice.py` implements a separately configured guest and floor gating. Neither was a replacement for an in-progress GPT-Live primary.
- `lanes.voice.actor` in `~/.z0int/config/z0live-lanes.json` selects the engine at call open. The Studio file read `voice_plan` during inventory. The local candidate never rewrites that file.
- The separate desktop OpenAI Realtime path defaults to Marin; the reviewed preferences affect its next mint, not an existing connection. [OpenAI Realtime Conversations](https://developers.openai.com/api/docs/guides/realtime-conversations) documents that voice cannot change once the session emits audio.

## This candidate

With `Z0LIVE_MIDCALL_VOICE_SWAP=1`, a finalized standalone `Switch to Ember` on a single-voice GPT-Live phone call starts a new subscription leg. The old leg remains active while the candidate establishes its data channel and receives its first media frame. The candidate gets the existing opening persona, recent transcript, and bounded ledger pointers as context rather than new work. At a quiet boundary, the same phone peer selects the candidate and requests one spoken confirmation; the old provider closes. The existing backup-first preference store records the original utterance after successful cutover. A rejected candidate leaves the old voice and preference untouched. `Next call` commands retain their old behavior.

Not covered: Grok actor/engine changes, public OpenAI Realtime desktop, guest/duplex or meeting calls, or production speech/latency. Disabled by default. This candidate is based on the conflict-resolved preference integration and includes the current main status refresh. Qualify with an isolated real-provider test and an output recording; the normal input-only trace WAV cannot prove what the listener heard. The replacement's first media frame may be silence; it is not evidence the confirmation has been spoken. Apply only with `/api/now` reporting `call.live == false` and no voice trace newer than 120 seconds, preserving the prior release for rollback.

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

## Replay

In `voice-adapter`, use the existing adapter venv and run:

```sh
Z0LIVE_DESKTOP=../desktop HERMES_MOBILE_VOICE_LANES=0 \
Z0LIVE_SWAP_REPLAY_WAV=/absolute/path/voice-swap-fixture.wav \
python -B -m unittest test_voice_swap test_voice_prefs test_mobile_live test_grok_leg test_guest_voice
```

The new three-swap replay drives finalized turns through the real call/protocol and checks continuity of transcript, request mappings, lane state and RTP timestamps, as well as a single confirmation request per swap. The WAV contains tagged synthetic PCM frames, not vendor speech: the replay times finalized-command receipt to the first sampled replacement frame. It does not establish a handset audible gap or confirm the provider spoke the exact line. The focused suite also runs the existing aiortc loopback subscription rotation checks.
