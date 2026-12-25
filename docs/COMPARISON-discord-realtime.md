# z0live vs a Discord realtime-voice build: capability comparison

*Written 2026-12-05 for [#288](https://github.com/kvnloo/z0live/issues/288).*

This compares z0live (`main` at `669ef8f`) with a separate realtime voice line I built for Discord voice channels
inside a private Hermes fork (`plugins/platforms/discord/`). That build is not public. Its file names are given so
the ideas can be traced. Personal IDs, hosts, and the names of private agents and tools have been removed.

**Summary:** z0live is ahead on floor control, handoff context, endpointing, and release gating. The Discord
build had two narrow ideas z0live lacked, and both are ported in this PR as measurement only:

1. It names the kind of spoken feedback the caller gives on a reply ("too slow", "you cut me off").
2. It flags a voice that offers to hand a request off instead of handing it off.

Neither change affects any release gate. The local build should adopt several of z0live's mechanisms; that list
is kept separately and is not part of this PR.

## Capability table

| # | Capability | z0live | Discord build | Better | Ported |
|---|---|---|---|---|---|
| 1 | Single-voice floor ownership | `guest_floor.Floor` (owner `primary`/`guest`/`people`, traced `floor.changed`). `Call.flush_answers` queues answers until the owner is idle and its last words have played out. The desktop broker holds speech in a SQLite outbox until `floor: quiet` (ARCHITECTURE.md). | The realtime session is the only voice when it exists. Legacy greeting and TTS paths check `realtime_session(gid) is not None`, and the mixer plays speech FIFO instead of summing clips. This is a point fix for two overlapping voices. | **z0live** | No. z0live already has a stronger version. The local build should adopt the "queue until quiet" invariant (tracked outside this PR). |
| 2 | Talker relays to the full agent | The relay uses the caller's own transcribed words. `Protocol.asked` keeps everything the caller said since the voice last answered, and `Protocol.release` appends the model's delegation text only when it adds new words (`mobile_live.py`). `Call.host_context()` attaches the chat the call opened from, the call brief, the last 6 exchanges, the ledger brief and listen-mode context. Status answers must be read verbatim (`check_verbatim`). On the desktop path, a liaison brief falls back to the literal request. | `jarvis.handoff_brief()` sends the user's literal words, the talker's reading of the intent and the last 4 exchanges, and says "do it end to end, no questions". `enforce_no_deflect()` turns a spoken offer ("want me to have it check?") into a real handoff. | **z0live** for the relay itself (literal words, more context). **Discord build** for the no-deflect rule. | Partly. The deflection check is now a rubric diagnostic (`deflections_per_100_turns`). It does not rewrite anything at runtime, because z0live's talker is provider-driven and a rewrite would change chat behavior. |
| 3 | End-of-turn detection | Provider VAD for live legs (`semantic_vad` eagerness high, or `server_vad` 450 ms, in `desktop/z0live_desktop/core.py`). The local cascade runs `local_cascade.Endpointer` with smart-turn v3: it probes at `probe_ms` of silence, then every `step_ms`, and commits at `max_ms`. | `voice_smart_turn.py` runs the same smart-turn v3 model on the STT line, with a single silence threshold of 0.6 s. Its features come from faster-whisper's numpy mel, so it does not depend on `transformers`. | **z0live** (probe/step/max schedule) | No. The local build could switch to the probe/step/max schedule. z0live could drop its `transformers` dependency by using the numpy feature extractor, but that needs a parity check on the mel features first. |
| 4 | Barge-in and interrupt | `GPTGuest.interrupt` cuts the reply when caller speech is substantive, lasts at least 400 ms, is not an echo of the voice's own words, and output was loud within 0.18 s. `cut()` re-queues the sentences the caller never heard ("To finish what I was saying"), and `supersede()` drops them if a new question comes first. The desktop broker also cancels admitted work on a barge-in or "never mind" (`liaison.cancel`, native `/stop`). | `adapter_voice_interrupt.py` uses receiver VAD (RMS above a threshold for 200 ms) to stop every playback path and suppress the rest of the interrupted reply for 30 s. A confirm loop proves the audio actually went quiet (`stop_ms`). The realtime path pauses locally, waits for the server's `speech_started` to confirm, and resumes if it was a cough. | **z0live** (echo rejection, the unheard rest is re-told, work is cancelled). The Discord build measures the stop latency more precisely. | No. A "prove playback went silent" latency row would be a good follow-up issue if z0live wants a barge-in stop SLO. |
| 4b | Backchannels ("mm-hm") | Forbidden on purpose. The persona says not to fill pauses with "mm-hm", `AudioBridge` mutes a stray "Mm-h" before the owner speaks, and `_BACKCHANNEL` filters keep backchannels from taking the floor. | A same-day local prompt change asks the realtime voice to open most replies with "Mm-hm, okay." and to say "Mm-hm?" when the caller trails off. | **z0live.** An extra short utterance is a second turn in the floor model, and it is exactly what listeners hear as talking over them. | No |
| 5 | Fast dispatch | Racing answer lanes (`tiers.py`, `lane_server.py`), route readback, TV/lane/join commands short-circuit Hermes (`host_delegate`), and `turn_preflight`. | `voice_fast_dispatch.py`: regex intents answered from a status cache, or a background agent run. | **z0live** | No |
| 6 | Call recording and per-turn logs | `call_trace.Trace`: private 0600 JSONL, one `user.reaction` per caller turn (barge-in, repeat, correction, frustration, English and Tamil markers). Caller-only WAV is opt-in (`Z0LIVE_TRACE_AUDIO=1`). | `call_recorder.py` records stereo (caller left, exactly what was played right) to mp3 with a retention window. `voice_turn_log.py` writes one row per turn with route, latency stages and a `correction` label: explicit feedback kinds plus negation, repeat and re-ask. | **z0live** for privacy and structure. **Discord build** for named feedback. | **Yes.** `user.reaction` now carries `feedback: cut_off \| slow \| verbose \| wrong \| null`. Recording the voice's own output track is not ported, because z0live keeps its audio caller-only and opt-in on purpose. |
| 7 | Eval, replay and self-improvement | `replay.py`, `floor_sim.py` (seeded multi-party simulator), `rubric/call_rubric.py` (17-metric contract), and `judge_releases.py` (per-release gates with margins). | `voice-eval/`: a golden set from real turns with frozen route labels, replay through the real code path with route/deflect/fallback/over-cap scores, and a ship/reject/trial decision against an A/A noise margin. | **z0live** (deterministic simulator and release judge) | Only the deflection signal. The golden set is personal transcripts and is not portable. |
| 8 | Discord voice surface | Phone and desktop front doors. A second user side already exists: `multi_caller.Room`, which mixes callers and fans the reply out, and `passthru.py`, which tees the voice into a meeting page with an `addressed`/`open`/`listen` floor. Shared rooms belong to `hermes-meetings`; see #288's repo boundaries. | A full Discord voice-channel adapter: receive, Opus/PCM, mixer, join greeting. | n/a | **No.** Per #288, a room/channel surface belongs in `hermes-meetings` or a Hermes core voice-provider seam (RFC #77111), not in z0live. If one is built, it should look like `passthru`/`multi_caller`: mix channel PCM into the input bridge, send output frames to the channel, and let `Floor.people > 1` give "speak only when named". |

## What this PR changes

* `voice-adapter/call_trace.py`: `feedback_label()` gives one label per caller turn for explicit feedback on the
  last reply. `Trace.finish_turn` adds it to `user.reaction` as `feedback`. Ambient turns (listen mode) still
  emit no reaction.
* `rubric/call_rubric.py`: per call, it counts `react_feedback` and `deflections`. A deflection is an assistant
  turn that offers to hand a request off, or claims it lacks access, with no `delegation.start`, `delegation.background`,
  `delegation.receipt` or `lanes.tier` from 5 s before to 15 s after. The aggregate gains
  `feedback_flags_per_100_turns` and `deflections_per_100_turns`. **Neither is in `TARGETS` or `judge_releases.PRIMARY`.**
  They are diagnostics until a baseline exists, the same convention as #283.

## Not done

* No runtime behavior change: prompts, routing and delegation are unchanged.
* No baseline for the two new diagnostics on real calls. That needs owner traces, which are not in the repo.
* No Discord surface, for the reason in row 8.
