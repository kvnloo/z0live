# Voice result follow

**Goal.** When an answer cites a result, open the right view and identify the exact card without taking focus from manual browsing.

**Reuse.** `voice-adapter/mobile_live.py` already emits `lanes.card_spoken` and `lanes.card_earlier_spoken` with delegation and lane IDs. These events precede speech submission; they do not prove playback. The TV conductor and renderer own production navigation. Do not add a second production conductor or match transcribed text to card titles.

**Contract.** A trusted adapter provides call epoch, monotonic event sequence, and stable lane IDs. The display resolves IDs against its visible catalog, drops unknown and old-epoch events, and ignores duplicates or lower sequences. Route to the result page and mark only the resolved IDs; use a grouped results view for multiple asks. A confirmed cancellation clears the marker; manual browsing holds the view until the user resumes follow. No transcripts, authorization tokens, or arbitrary destination URLs in the display projection. Remote surfaces receive only results already visible to that principal.

**First slice.** `examples/live-sync/` is an isolated browser replay using synthetic local audio, two result pages, and the existing event names. The replay associates one clip with each event and applies the highlight on actual browser playback start; stop, end, and playback errors clear it. It requires no mic, model, credentials, or production writes. This demonstrates the UI behavior, not production event-to-audio timing.

**Ship gate.** Follow the existing TV rollout. Replay both event types and check duplicate, stale, unknown and manual-focus controls. Then qualify a real call when the TV is idle: record actual output start, chosen page/card, and interruption clearing on the receiving surface. Target p95 ≤500 ms for playback-to-highlight on the same clock; do not confuse a renderer HTTP 200 with voice integration. Disable the existing follow flag to roll back.
