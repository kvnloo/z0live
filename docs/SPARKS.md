# Sparks recent-content feed (contract v1)

Elements shows one floating spark made from something the owner recently watched or saw. Tapping it bursts out 4 to 8 idea cards. Elements does **none** of the history reading, ranking or prediction. It renders what z0live returns and reports what the owner did.

Code: `desktop/z0live_desktop/sparks.py`. Tests: `desktop/tests/test_sparks.py`.

```
producers (z0intelligence / flow / recall / browser companion / Sentinel Proxy)
   │ write                                   ▲ tail
   ▼                                         │
<data>/sparks/feed.json            <data>/sparks/interactions.jsonl
   │ read + validate + redact                ▲ append
   ▼                                         │
GET /v1/sparks/recent  ──►  Elements  ──►  POST /v1/sparks/interact
```

z0live is only the broker and privacy boundary. It never scrapes, scores or reorders. Producers decide what is shown and in what order. Taste learning happens in the producers, from `interactions.jsonl`.

## Auth and privacy

- Both routes need the normal device bearer (`Authorization: Bearer <token>` from pairing). No new auth step. A revoked device gets 401. The `z0bridge:` voice scope cannot reach them.
- `<data>/sparks/` is 0700; `feed.json` and `interactions.jsonl` are 0600 (the producer must write the feed 0600).
- Every string from the feed is whitespace-normalised and length-capped. A card or hero whose text matches a credential pattern (bearer tokens, `sk-`, `ghp_`, JWTs, private keys, `sentinel_` placeholders, `password=`/`token=` pairs) is dropped whole.
- URLs are `http(s)` only. Userinfo and fragments are removed. Query parameters whose names look like credentials are removed from thumbnails; `source.url` drops the query entirely. `data:`, `file:` and `javascript:` URLs are dropped.
- Only the fields below pass through. Anything else in the feed is discarded.
- Any missing, oversized (>512 KB) or half-written feed gives `state: "unconnected"`, never a 5xx.

## `GET /v1/sparks/recent[?limit=4..8]`

`limit` defaults to 8 and is clamped to 4..8.

```json
{
  "schema": "z0.sparks.recent.v1",
  "state": "ready",
  "reason": null,
  "generated_at": 1800000000.0,
  "feed_age_s": 60.0,
  "sources_connected": ["youtube", "recall"],
  "hero": {
    "id": "h1", "hook": "That synth video",
    "source": {"kind": "youtube", "label": "YouTube"},
    "thumbnail_url": "https://img.example/h1.jpg",
    "visual_cue": {"glyph": "🎹", "accent": "#d4a24c"}
  },
  "cards": [
    {"id": "c0", "title": "Idea 0", "seed_prompt": "Make a short about idea 0",
     "source": {"kind": "youtube", "label": "YouTube", "url": "https://youtu.be/x0"},
     "thumbnail_url": "https://img.example/0.jpg",
     "visual_cue": {"glyph": "✦"}}
  ]
}
```

`state` drives the whole UI:

| `state` | meaning | Elements shows |
| --- | --- | --- |
| `ready` | `hero` set, `cards` has 1 to 8 items (normally 4+) | the floating spark; tap bursts the cards |
| `empty` | connected, but nothing fresh. `reason`: `no_items` or `stale` (feed older than `Z0LIVE_SPARKS_TTL_SECONDS`, default 24 h) | a calm blank canvas, no spark |
| `unconnected` | no feed, bad feed, or no sources connected. `reason`: `no_feed` or `no_sources`. Carries `setup.hint` | a quiet "connect your history" nudge, no spark |

Rules for the client:

- `hero.thumbnail_url` and `visual_cue` are each optional, but the broker guarantees at least one. `visual_cue.glyph` is a short emoji/character; `accent` is `#rrggbb`.
- `cards[].source.kind` is one of `youtube web x github agent passport recall flow companion other`. `label` and `url` are optional.
- Show `seed_prompt` as the prompt Elements seeds when a card is chosen. It is plain text, up to 600 characters.
- `id`s are opaque (`[A-Za-z0-9_:.-]`, up to 128). The hero may share an id with the first card.
- Ignore unknown fields. Treat a network failure like `unconnected`: show nothing, never an error banner.
- Cache nothing across launches; fetch on open and after a `dismiss`.
- Dismissed ids are hidden per device by the broker, so refetching never resurrects them.

Errors: `401` bad bearer; `400` `limit` not an integer.

## `POST /v1/sparks/interact`

```json
{"spark_id": "c2", "event": "seed", "event_id": "8f3a…", "position": 2, "card_ids": ["c0", "c1", "c2"]}
```

| field | required | notes |
| --- | --- | --- |
| `spark_id` | yes | hero or card id |
| `event` | yes | `expand` (burst opened; use the hero id), `tap` (card opened), `seed` (card used to seed a prompt or action), `dismiss` (owner swiped it away) |
| `event_id` | no | client-generated id. A retry with the same id for the same device is recorded once (`duplicate: true`) |
| `position` | no | integer 0..63, where the card sat |
| `card_ids` | no | up to 8 ids that were visible, so producers know what was passed over |

Unknown fields are refused with 400. Reply: `{"ok": true, "recorded": true, "duplicate": false}`. Send it fire-and-forget; a failure must not block the UI. An unknown `spark_id` is still recorded, with `known: false`.

The broker stamps `ts`, `device` and `surface: "elements"` itself, so a client cannot backdate or impersonate.

## Producer contract: `feed.json` (`z0.sparks.feed.v1`)

Default `<data>/sparks/feed.json` (`$XDG`-style `Z0LIVE_DATA` dir; override with `Z0LIVE_SPARKS_FEED`). Write it atomically (temp file then rename) with mode 0600.

```json
{
  "schema": "z0.sparks.feed.v1",
  "generated_at": 1800000000,
  "sources_connected": ["youtube", "recall"],
  "hero": {"id": "h1", "hook": "…", "source": {"kind": "youtube"}, "thumbnail_url": "…", "visual_cue": {"glyph": "🎹"}},
  "cards": [{"id": "c0", "title": "…", "seed_prompt": "…", "source": {"kind": "youtube", "url": "…"}, "thumbnail_url": "…"}]
}
```

- `sources_connected` is the list of source kinds the owner has actually linked. Empty means the owner has not connected history yet, so the client shows `unconnected`.
- `cards` are already ranked. The broker keeps your order, drops invalid or duplicate cards, and caps at 8.
- `hero.hook` ≤ 90 chars; `title` ≤ 80; `seed_prompt` ≤ 600. If `hero` is missing the first card is used.
- Never put raw page text, cookies, tokens or full browsing history in the feed. It is a display projection only. The broker's redaction is a safety net, not the plan.

## Consumer contract: `interactions.jsonl`

One JSON object per line, append-only, rotated to `interactions.jsonl.1` at 5 MB:

```json
{"device":"dev_…","event":"seed","event_id":"8f3a","known":true,"position":2,"spark_id":"c2","surface":"elements","ts":1800000123.4}
```

z0intelligence, flow and recall tail this file (track your own offset; the rotation keeps one prior file). Read-only for them: the broker is the only writer. Suggested use: `seed` and `tap` are positive signals, `dismiss` is negative, `expand` with no `tap` means the hook landed but the cards did not, and `card_ids` minus the chosen id are passed-over items.

## Environment

| variable | default | meaning |
| --- | --- | --- |
| `Z0LIVE_SPARKS_FEED` | `<data>/sparks/feed.json` | feed path |
| `Z0LIVE_SPARKS_TTL_SECONDS` | `86400` | feed age after which `state` becomes `empty/stale` |

## Elements checklist (thin client)

1. On open: `GET /v1/sparks/recent`. `ready` → show the spark from `hero`; anything else → calm empty canvas.
2. Tap the spark → burst `cards`; send `expand` for `hero.id` with `card_ids`.
3. Tap a card → `tap`; use it → `seed` with `seed_prompt` as the composer seed; swipe away → `dismiss`.
4. No history access, ranking or ML in the app. If it feels like the app needs to decide something, the producer should decide it.
