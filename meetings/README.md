# Hermes Meetings

A z0live plugin extension for a single private LiveKit room. `meetings_start`, `meetings_invite`, `meetings_status`, and `meetings_leave` manage a stock LiveKit server and a visible z0 participant. The bot uses the z0live phone adapter's `/api/audio/voice-live/session` WebRTC endpoint for the signed `kevin` microphone track and publishes the return audio to LiveKit. There are no changes to LiveKit or the z0live adapter.

## Development setup

- Use LiveKit 1.13.11 and a separate Python 3.13 environment with `meetings/requirements.txt`. The Hermes-side tool handlers use only the standard library. Reuse existing media dependencies or use a venv on a volume with space.
- Set `meetings_bot_python`, `meetings_voice_url` (a `127.0.0.1` HTTP origin), `meetings_voice_bearer_file` (a private file path), and optionally `meetings_profile` in the plugin configuration. Use a development adapter, not the live release. `meetings_start` with `bot: false` starts a room without the voice bridge.
- Loopback is the default for local development. Start and leave are explicit and must run in the same Hermes plugin host; leave before a host reload or restart. No services are installed. Keep the [owner HTTPS gateway](web_README.md) private. For guests without a VPN, see the separate [LiveKit Cloud guest entrypoint](cloud_README.md).
- A trusted, self-hosted upstream LiveKit Meet `/custom` UI accepts the `liveKitUrl` and `token` parameters in the guest link. `meetings_meet_url` defaults to `http://127.0.0.1:3000/custom`; the plugin does not serve that UI or configure TLS. Guest links are bearer credentials and are for private delivery only. `view` cannot publish; `full` can publish media and chat but cannot command the bot. An owner token is deliberately not issued by the chat tool or put in an invite URL; the local Python API can mint one for a trusted SDK client (see the self-test).
- `meetings_guest_asr_url` accepts a loopback LFM2.5-Audio origin despite the legacy config name. It enables speaker-labeled local notes under the active meeting state's `notes/` directory. No audio is saved by Meetings; use a local STT runtime that does not persist request audio. [Notes and recall](notes/README.md) are owner-only. Action extraction is literal and cited; review before acting.
- Guests default to context for local notes only. With [the private guest host configured](guest_README.md), the signed owner can say **“Switch to paired brainstorming mode”** or **“Turn off paired mode.”** In paired mode guests can address “Hermes” or end a request with “please answer me”; replies appear in room chat. A guest is never sent to the owner voice leg. Without local STT, owner audio streams directly and paired mode is unavailable. With local STT, the default still checks each complete owner utterance for local commands before forwarding it. The experimental `--owner-hold-s 1.0` checks a prefix and can start streaming earlier. Prefix recognition can be wrong and send a local command to the voice leg; a streamed utterance cannot also authorize a local approval. Leave this experiment off for normal calls.

## Verification

```sh
python -B -m unittest meetings.test_meetings meetings.latency_test
FFMPEG=/path/to/ffmpeg /path/to/media-python meetings/selftest.py \
  --run /path/to/fresh/private/run \
  --adapter-dir /path/to/dev-z0live/voice-adapter \
  --adapter-python /path/to/adapter-python
```

The harness uses macOS `say`, a real dev z0live adapter, a disposable loopback mock for the dashboard auth check, and a local LFM2.5-Audio runner/model from the z0live model cache. It measures from the last non-silent frame of the question at the publisher to the first loud bot frame at a second participant. Results and fixture recordings go in the run directory. Use test audio only: the owner voice route uses the configured realtime voice provider. No browser/phone, multi-party overlap, lane attachment, notes, E2EE, or remote TLS acceptance is implied by this test.
