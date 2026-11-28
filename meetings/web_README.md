# Private browser meeting

This is a dedicated HTTPS origin, not a reverse proxy for the Hermes dashboard or LiveKit admin API. The browser serves and uses the upstream LiveKit JS SDK locally (no CDN). Browser signaling is same-origin WSS. LiveKit media is DTLS-SRTP over the Tailscale path. This is **not** application E2EE: the SFU and authorized bot can process media. No Funnel, public reverse proxy, or LiveKit Cloud is required.

## Start and integrate

Use the existing media Python environment (`aiohttp==3.14.5` in `meetings/requirements.txt`) from the repo root. Start a disposable `Meetings` instance with `mode='tailnet'`; for browser-only acceptance use `bot=False` and free signal/UDP ports. For an existing trusted certificate/key pair with SAN matching the Studio's full MagicDNS name:

```sh
<media-python> -m meetings.web --state-dir <private-meeting-state-dir> \
  --hostname <studio-magicdns-name> --port 9443 \
  --cert-file <studio-fullchain.pem> --key-file <studio-key.pem> \
  --notes-dir <private-meeting-state-dir>/notes
```

The Studio's Tailscale IPv4 is discovered at start; foreign `meeting.json` is rejected. The frontend binds only that IPv4, requires actual TLS and a `100.64.0.0/10` source, and ignores forwarding headers. A proper browser-trusted cert is required before claiming phone mic/camera support; no insecure-origin flag or certificate exception counts. Tailscale HTTPS certificates can be obtained with `tailscale cert --cert-file … --key-file … <studio-magicdns-name>` with private output paths; this does **not** configure a Serve/Funnel route, but certificate issuance can disclose the DNS name in public Certificate Transparency logs. Stop the web app with its controller; restart it if the meeting's address, room, keypair or cert changes. CLI starts the gateway only; LiveKit lifecycle remains with the original `Meetings` controller.

```python
from meetings.web import create_app, issue_invite, start_web, verify_token

origin = 'https://studio.example.ts.net:9443'
# In the process that owns the running Meetings instance:
invite = issue_invite(meeting, origin, name='Display name', role='view', ttl_minutes=120)
# Only invite['link'] is needed (deliver privately). No owner link is minted.

# Optional embedded server (async, e.g. with notes callback):
app = create_app(state=meeting.state(), keys=meeting.keys(), origin=origin, notes=read_notes)
runner = await start_web(app, cert_file=cert, key_file=key)
# Upon teardown:
await runner.cleanup()
```

- `issue_invite` accepts `view` (default) and `full`; rejects other roles or TTL outside 1–360 minutes. Returns `{ok, identity, role, room, link, expires_minutes}`; raises `ValueError` for invalid arguments or unowned/non-tailnet meeting. M1's existing tool is unchanged in this lane; its parent integration should call `issue_invite(...)` for configured browser/tailnet invites. Each link is a repeatable room-scoped bearer until token expiry (not one-time, not immediate mid-session revocation). Don't log the link. `/#token=…` avoids putting the guest bearer in the initial page HTTP request; the page clears the fragment and stores nothing persistently. LiveKit signaling still carries the bearer inside WSS; do not enable URL/access logs.
- Owner entry uses the existing `meeting.invite(role='owner')` **only in the trusted local controller**; deliver its `token` through a private credential path, never through a URL or guest mechanism. The HTTPS page accepts it in the masked token field, not as an invite fragment. A `view` JWT can't publish anything, and `full` can publish media but does not acquire bot-owner privileges. Joining starts with mic/camera off. Screen share is available when implemented by the browser; some mobile browsers omit it.
- `GET /api/session` validates an `Authorization: Bearer <LiveKit JWT>` header and returns `{room, identity, role, canPublish, notes}`. `verify_token(token, keys, state, *, now=None) -> dict` checks HS256, issuer, validity window, room and owner-role/identity binding, raising `ValueError` on failure. Do not authorize using unverified browser query/role data.
- Configure `meetings_web_origin` to match the HTTPS origin so `meetings_invite` returns a private browser invite. `--notes-dir` enables the current notes in the web client and owner-authorized archive routes. A missing or invalid bearer gets 401; a guest gets 403. Archive routes use the Authorization header, not a token in the URL. The local store remains available to `meetings_recall` after the call.

## SFU binding and qualification

Use the existing `meetings.server.config_yaml('tailnet', ...)` with LiveKit **1.13.11**. The browser app secures HTTPS/WSS, not the SFU's socket creation. The existing config sets `bind_addresses: [<tailnet IPv4>]` for signal, `rtc.udp_port` (single-port mux), `rtc.ips.includes: [<tailnet IPv4>/32]`, `use_external_ip: false` and `tcp_port: 0`. No TURN/TLS, TCP fallback listener, external IP discovery or port-range mode. The upstream [`webrtc_config.go`](https://github.com/livekit/mediatransportutil/blob/dd8e31a0adc0/pkg/rtcconfig/webrtc_config.go) passes both filters to [`CreateUDPMuxesFromPorts`](https://github.com/livekit/mediatransportutil/blob/dd8e31a0adc0/pkg/transport/createmux.go), which listens per selected IP. TCP fallback would use an unscoped listener if enabled. Browser explicitly sets `rtcConfig.iceServers=[]` to ignore LiveKit's default public STUN list. Native SDK clients need their own check if they must avoid public STUN.

Before release, `lsof -nP -a -p <sfu-pid> -i` must show one signal TCP listener and at least one UDP mux socket on Studio Tailscale IPv4 only. Also inspect the web PID, verify no Funnel mapping on the meeting port, test HTTPS and selected ICE pair from a second tailnet node, and run negative HTTPS/WSS/UDP checks from outside the tailnet (including LAN). Check real browser mic and camera publication, remote playback, view/full access, and actual negotiated AV1/VP8 in browser stats or SFU inspection. Browser config requests AV1 L3T3 with VP8 backup where LiveKit's encoder probe approves AV1; otherwise VP8 simulcast. LiveKit may choose L1T3 for screen sharing and adapts layer selection to subscriber conditions.

## Targeted tests and SDK provenance

```sh
<media-python> -B -m unittest -v meetings.web_test meetings.test_meetings
node --test meetings/web_codec_test.mjs
```

Browser package `livekit-client@2.18.5`: `https://registry.npmjs.org/livekit-client/-/livekit-client-2.18.5.tgz`, npm integrity `sha512-KdKYO/ledQl+iyb2H5SWYOQFYgOwyiWh2QO4BKvbaq/h+4fykui0BWn5LISL0QAmleTHWUXiSBDLzuJFf3pm1w==`. The unchanged `package/dist/livekit-client.umd.js` and upstream Apache-2.0 `package/LICENSE` are in `web_assets/`; startup verifies SHA-256 `4d3190de3ff59244a0aa11a8389f576bc49ab3908c81047ebd9113ce89fd20f2`. Update the local asset, license, HTML name, server pin and test pin together.
