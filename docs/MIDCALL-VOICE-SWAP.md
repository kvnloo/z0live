# Mid-call voice swap: phone GPT-Live candidate

## Existing behavior

- `mobile_live.start_subscription` opens the phone adapter's GPT-Live subscription leg (Sol by default; the reviewed preference store supplies the next session's voice). `SubscriptionLeg` already rotates expiring GPT-Live sessions while preserving the phone peer and output clock.
- `grok_leg.py` implements a Grok primary WebSocket; `guest_voice.py` implements a separately configured guest and floor gating. Neither was a replacement for an in-progress GPT-Live primary.
- `lanes.voice.actor` in `~/.z0int/config/z0live-lanes.json` selects the engine at call open. The Studio file read `voice_plan` during inventory. The local candidate never rewrites that file.
- The separate desktop OpenAI Realtime path defaults to Marin; the reviewed preferences affect its next mint, not an existing connection. [OpenAI Realtime Conversations](https://developers.openai.com/api/docs/guides/realtime-conversations) documents that voice cannot change once the session emits audio.

## This candidate

With `Z0LIVE_MIDCALL_VOICE_SWAP=1`, a finalized standalone `Switch to Ember` on a single-voice GPT-Live phone call starts a new subscription leg. The old leg remains active while the candidate establishes its data channel and receives its first media frame. The candidate gets the existing opening persona, recent transcript, and bounded ledger pointers as context rather than new work. At a quiet boundary, the same phone peer selects the candidate and requests one spoken confirmation; the old provider closes. The existing backup-first preference store records the original utterance after successful cutover. A rejected candidate leaves the old voice and preference untouched. `Next call` commands retain their old behavior.

Not covered: Grok actor/engine changes, public OpenAI Realtime desktop, guest/duplex or meeting calls, or production speech/latency. Disabled by default. This candidate is based on the conflict-resolved preference integration and includes the current main status refresh. Qualify with an isolated real-provider test and an output recording; the normal input-only trace WAV cannot prove what the listener heard. The replacement's first media frame may be silence; it is not evidence the confirmation has been spoken. Apply only with `/api/now` reporting `call.live == false` and no voice trace newer than 120 seconds, preserving the prior release for rollback.

## Replay

In `voice-adapter`, use the existing adapter venv and run:

```sh
Z0LIVE_DESKTOP=../desktop HERMES_MOBILE_VOICE_LANES=0 \
Z0LIVE_SWAP_REPLAY_WAV=/absolute/path/voice-swap-fixture.wav \
python -B -m unittest test_voice_swap test_voice_prefs test_mobile_live test_grok_leg test_guest_voice
```

The new three-swap replay drives finalized turns through the real call/protocol and checks continuity of transcript, request mappings, lane state and RTP timestamps, as well as a single confirmation request per swap. The WAV contains tagged synthetic PCM frames, not vendor speech: the replay times finalized-command receipt to the first sampled replacement frame. It does not establish a handset audible gap or confirm the provider spoke the exact line. The focused suite also runs the existing aiortc loopback subscription rotation checks.
