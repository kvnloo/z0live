# Android handoff preview

When the owner leaves a GPT-Live call in the Hermes Android app, Zero Live on the same phone takes over the call's WebRTC peer. The Call object stays the same, so the provider session, Hermes session, transcript and request ledger stay in memory. Nothing is replayed: queued mobile events are dropped, and audio produced while no peer is attached is lost.

The preview is off unless `Z0LIVE_ANDROID_HANDOFF_PROFILE` names the profile (for example `tek` in `~/.config/z0live/voice.env`). It does not route through z0bridge. It follows the active dashboard-proxy slot, so do not roll the adapter during a trial.

## How each exit is handled

The 11-30 traces show two different exits from the Hermes beta:

- **Home** sends `session.input_audio.mute` and keeps the peer connected. The call is *parked*. Only a takeover request that says the phone left the Hermes app (`left`) may claim it. The Hermes app's peer keeps playing until the replacement sends `handoff.ready`. The adapter closes it at that moment. If the owner unmuted in Hermes before then, the takeover is refused and the original peer stays.
- **X** sends `session.close` and closes the peer. The call is *held* for 20 s. Any takeover from the same phone can claim it. If none arrives, the call closes with its original reason, so the desktop continuation still runs.

## Who may take over

The adapter records the profile, the `Tailscale-User-Login` header and the first `X-Forwarded-For` address on the request that opened the call. `tailscale serve` sets both headers for a tailnet client. A takeover must come from the same login and the same phone address. Zero Live therefore stores only the Studio origin and the profile, never a Hermes login. A process on the Studio's loopback could forge these headers. It could already read the adapter's credentials, so this adds no new exposure. A trace event, `handoff.armed`, marks a call that carried both headers. The login and the address are not traced.

## Testing

Offline: `Z0LIVE_DESKTOP=$PWD/../desktop python -m unittest -v test_mobile_handoff` in `voice-adapter/`. It uses real in-process WebRTC with synthetic audio, not the provider or the phone.

On the phone: install the matching Zero Live debug build, after checking that its signer matches the installed package. Save the origin and profile under *Hermes handoff preview*, then turn on Standby while Zero Live is visible. Confirm the microphone foreground service is running and not recording. Do not change the Hermes beta or the assistant role. Run one call for Home and one for X. In each call, plant a fact and queue a unique request first. Then confirm all of these:

- The call ID is the same before and after.
- One provider session.
- The request runs once and is spoken once.
- The phone never opens Zero Live to resume.

For the gap, measure from the last sample Hermes rendered to the first sample Zero Live rendered, using continuous speech and one clock. The target is under 1.5 s on both paths.
