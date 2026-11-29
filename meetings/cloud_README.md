# Browser guest links with LiveKit Cloud (draft)

The guest opens a normal HTTPS URL. Only the guest app is public; the browser connects directly to LiveKit Cloud for signaling and WebRTC, including managed TURN/TLS where needed. Keep the owner gateway, notes, approval endpoints, and z0live adapter on private interfaces. Google Meet passthrough is unchanged. Cloud carries the room media; this configuration does not enable end-to-end encryption.

## Isolated test setup

Use a dedicated [LiveKit Cloud Build](https://livekit.com/pricing) project with no billing, and a new, unique room name for each meeting. For each state directory used below, put the project's `key` and `secret` in `keys.json` (0600, outside git), and use one trusted room JSON:

```json
{"mode":"cloud","url":"wss://example-project.livekit.cloud","room":"example-unique-room","owner":"example-owner"}
```

Run the guest service as a separate unprivileged account without access to notes, owner credentials, follow-up destinations or the voice adapter. Its project signing key is privileged: use a Meetings-only project and never expose or log that key. The guest service binds `127.0.0.1` only. A separate HTTPS front door on the same machine should pass the guest hostname as `Host`, terminate TLS with a browser-trusted certificate, and proxy **only** that guest origin to this listener. Do not proxy the owner gateway, log authorization headers, or cache the responses.

```sh
python -m meetings.web --cloud-room "$ROOM_JSON" --state-dir "$GUEST_STATE" \
  --public-guest --hostname guests.example.com --port 9444
```

The invite command prints a bearer link, so run it privately (no shared logs). It defaults to a 30-minute join window. `view` can only subscribe; `full` can publish. The link is transferable and expires for new joins; it does not disconnect an existing participant.

```sh
python -m meetings.web --cloud-room "$ROOM_JSON" --state-dir "$ISSUER_STATE" \
  --hostname guests.example.com --issue-guest full --guest-name 'Example guest'
```

For an owner/bot test, mint separate `owner` and `bot` LiveKit JWTs with `meetings.server.mint` using the same project and room. Use the exact configured owner identity and a distinct bot identity; save tokens privately (0600). Start the existing owner web command with `--cloud-room "$ROOM_JSON"` plus its private TLS and notes options. Paste the owner token directly in that private page, never in a link. Then run `meetings.bot` with the Cloud WSS URL, `--token-file`, `--owner`, private voice options, and for live notes/approvals set `--status-file` to `bot-status.json` in the owner web state directory. Start the owner gateway before the bot.

## Acceptance check before rollout

From a browser using ordinary internet access, open the HTTPS invite, join without granting camera/mic by default, then publish and receive synthetic media with a separate peer. Check a normal WebRTC connection and a UDP-restricted connection selecting a TURN/TLS relay. Exercise real audio/video in both directions and verify that guest and unsigned requests cannot access owner routes. A successful HTTPS page load alone does not qualify a join. See [LiveKit Cloud network requirements](https://docs.livekit.io/deploy/admin/firewall).
