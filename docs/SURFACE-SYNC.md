# Surface sync: Cast / Follow Me

z0live keeps one in-memory record of what the owner is looking at on each surface:

- Elements on the phone
- the Ripple Desk on the big screen
- Taku
- the bare phone

What it does:

- **Follow Me.** Live voice reads the freshest focus, so "what's failing here?" needs no project name.
- **Cast / Pull.** One tap or one spoken line moves a focus onto another surface. Subscribers hear about it over SSE right away.

Code: `desktop/z0live_desktop/surface_sync.py`. Tests: `desktop/tests/test_surface_sync.py`.

## Attention state

```
{ surface: "elements"|"ripple"|"taku"|"phone",
  thread_id?, pr_url?, repo?, artifact_url?, board?, title?,
  updated_at, actor }
```

- **`updated_at` and `actor`.** z0live stamps these itself (`actor` is the device id from the bearer token). Values a client sends are ignored.
- **`repo`.** Filled in from a GitHub `pr_url` when it is missing.
- **Rejected input (400).** Unknown fields, non-http(s) URLs, non-GitHub PR URLs and path-like ids.
- **Expiry.** A focus expires after `Z0LIVE_SURFACE_TTL_SECONDS` (default 1800).
- **Memory only.** A restart forgets focus until a surface publishes again. Nothing is written to disk.

## HTTP

Every route needs the existing device bearer: `Authorization: Bearer <token>` from pairing. There is no new auth step.

| Route | Body / query | Reply |
| --- | --- | --- |
| `POST /v1/surface/focus` | the attention state | `{ok, version, state}` |
| `GET /v1/surface/focus` | `?surface=` optional | `{version, focus: {surface: state}, current}` |
| `GET /v1/surface/focus?after=N&wait=S` | long poll, `S` ≤ 30 | `{version, events, gap, focus, current}` |
| `POST /v1/surface/cast` | `{target, from?}` or `{target, state}` | `{ok, version, from, state}`. 404 when there is nothing to cast. |
| `GET /v1/surface/stream?surface=ripple` | SSE. Supports `Last-Event-ID`. | see below |

`cast` rules:

- With `from`: moves that surface's focus to `target`.
- With `state`: casts that state as given.
- With neither: moves the freshest focus that is not already on `target`.

### SSE frames

```
: z0live surface connected
id: 7
event: focus                  # first frame: snapshot {version, surface, focus}
data: {...}

id: 8
event: cast                   # {id, kind:"cast", target, from, state}
data: {...}
```

- **Filtering.** `?surface=` keeps only events that land on that surface.
- **Heartbeat.** One every 10 s. It re-checks the bearer and closes the stream if the device was revoked.
- **Reconnect.** A client that falls more than 256 events behind gets a fresh snapshot.
- **Client limit.** At most 16 streams. The 17th gets 429.

## Voice

These phrases are handled before any Hermes work (route `surface:cast`):

- "throw this on Ripple", "put it up on the big screen", "cast that to the desk": cast to Ripple
- "send this to my phone", "pull it to phone", "move this back to Elements": cast to Elements

Two more voice hooks:

- **Hermes requests.** Every Hermes request from a live call carries one line naming the current focus.
- **Realtime sessions.** A realtime session mints with `surface_focus` in its context.

A focus change during a call is pushed to open calls as silent context.

## Clients

**Elements**: `apps/mobile/src/z0/surface-sync.ts`

- `publishFocus` (debounced)
- `castToRipple(target?)`
- `pullToPhone()`
- `follow(onCast)`, which long-polls because React Native fetch cannot stream.

**Ripple**: `canvas/src/desk/surfaceSync.ts`. It bridges z0live SSE to the HQ stage's window events:

- An incoming cast fires `ripple:voice-command` with `{verb: "focus_card", target}`.
- `ripple:stage-focus` is published back to `POST /v1/surface/focus`.
- Pairing: `?z0live=<origin>#z0token=<token>`. The token is stored once and then removed from the URL.

## Live check

```
python3 desktop/scripts/surface_sync_e2e.py --ripple <ripple checkout> --elements <elements checkout>
```

The script:

1. Starts a throwaway broker: temp data dir, random loopback port, never `:8791`.
2. Pairs two devices.
3. Subscribes Ripple's bridge.
4. Has the Elements client publish and cast.
5. Prints the cast latency (budget 150 ms), measured from z0live receiving the Elements cast request to the Ripple stage dispatch.
