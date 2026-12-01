# Android handoff preview

This preview replaces the mobile WebRTC peer on a held GPT-Live call. It keeps the original provider, Hermes session, transcript, and request ledger in memory. It never reads the desktop recap or replays queued mobile events. Audio produced during the gap is not replayed. No guarantee is made that speech during the gap reaches the phone.

The preview is off unless `Z0LIVE_ANDROID_HANDOFF_PROFILE` names the target profile. Discovery and reattachment require a native Hermes bearer for the same verified provider, organization, and user as the original call. The companion needs its own credential; do not extract a token from the Hermes app. Loopback identities are excluded. The preview follows the active dashboard-proxy slot, so do not roll the adapter during a trial. It does not route through z0bridge.

For an offline test, run `Z0LIVE_DESKTOP=$PWD/../desktop python -m unittest -v test_mobile_handoff` in `voice-adapter/` with the adapter dependencies installed. The fixture exercises real in-process WebRTC with synthetic audio, not the provider or phone.

Before rolling out, qualify the standalone debug APK on an idle S25. Verify its signer against the installed package before installing over it. In Zero Live, configure the handoff preview and enable Standby while the app is visible. Confirm that the microphone foreground service is running without recording. Do not change the Hermes beta or assistant role.

Run one call for Home and one for X. Plant a fact and queue a unique request in each call. Confirm a single call ID, original provider and session, one request execution, and one spoken delivery. Confirm the device stays on the expected activity and never opens Zero Live to resume. Measure the time from the last rendered sample on Hermes to the first rendered sample on Zero Live with a continuous-speech sample and a common timebase. The target is under 1.5 seconds on both paths. If either action releases the mic without closing the peer or sending `session.close`, the current preview cannot take over: an accessibility event is a discovery hint, not authority to terminate a live media peer.
