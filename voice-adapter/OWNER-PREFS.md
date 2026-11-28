# Global owner preferences: voice adapter candidate

The primary GPT-Live and Grok paths read owner rules on call setup and on user turns, including already-open calls. Only changed rule snapshots are sent, via GPT-Live developer context / Grok system items. A blank snapshot supersedes older rules, and a GPT-Live transport replacement receives the last snapshot. These are asynchronous context updates: the provider can already be generating a reply when a turn-final update arrives. This does not change voice selection or speaking speed.

The adapter trusts only the dashboard's bearer-verified `user_id` and `provider`, matched against `Z0LIVE_OWNER_USER_ID` and `Z0LIVE_OWNER_AUTH_PROVIDER`. Unset, mismatched, and `loopback` identities leave the adapter inactive. Profile names and client events don't confer owner status. Capture accepts only finalized primary-mic ASR on an authenticated owner call; declared shared microphones, guest legs, active meeting passthrough, mute and approval answers are excluded. Account authentication is not speaker recognition: an undeclared second person on the owner's physical microphone is not distinguishable. Use only where the owner principal is assigned a solo mic.

The service calls `render --surface voice` (normalized rules only) and `capture --source voice --text=<raw ASR>` (blank/empty or JSON receipt) on `~/.local/state/z0int/lib/owner_prefs.py`, with `OWNER_PREFS_HELPER` as a trusted Python-source path override. `OWNER_PREFS_FILE` passes through to the helper. The adapter never passes capture receipts or stored quotes to the model as preferences; it rejects the legacy quote-bearing renderer. The normal provider audio/transcript path is unchanged. The shared helper must implement normalization and high-confidence capture before deployment.

## Offline replay

From `voice-adapter` with the adapter's dependencies installed:

```sh
python -m unittest -v -k owner_prefs test_mobile_live
```

The tests use the actual adapter `/session` route and local WebRTC data channels with synthetic bearer and provider fixtures, a temporary CLI and store, and a captured Grok WebSocket boundary. They don't use a live model or the real store. They observe emitted context, not hosted model adherence or same-reply timing.
