# Synthetic voice → result follow replay

Run `python3 examples/live-sync/serve.py` from the repo on macOS. Open the printed loopback URL in a browser and click **Play sample answer**. The first clip highlights Link check; the next opens Reports and highlights Release summary. Clicking a Browse button or Stop cancels playback and clears the highlight. No live integration, account, mic, model, or private data is used. The server generates disposable audio with macOS speech synthesis. Quit the server with Ctrl-C.

Event matching tests: `node --test examples/live-sync/replay.test.mjs`.
