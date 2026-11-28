// One-sentence candidate-voice sample for the desktop voice window (a classic script: gesture-client.mjs injects
// it into the page, desktop/tests/test_voice_preview_player.mjs loads it in Node).
// The sample plays on its own output element: it never touches the call's peer connection, its audio element,
// the saved voice, or the model's conversation, and it only starts once the assistant and the owner are quiet.
globalThis.z0livePreviewPlayer = ({req, sid, busy, sink, wait = ms => new Promise(r => setTimeout(r, ms)), patienceMs = 20000}) => {
  let token = 0, render;
  const decode = b64 => Uint8Array.from(atob(b64), c => c.charCodeAt(0));
  return {
    // `result` is the broker's tool result; only a result that offers a preview endpoint does anything.
    async offer(result) {
      const p = result && result.ok && result.preview;
      if (!p || typeof p.endpoint !== 'string' || typeof p.voice !== 'string') return 'none';
      this.stop();
      const mine = token;
      const controller = new AbortController();
      render = controller;
      let clip;
      try {
        clip = await req(p.endpoint, {session_id: sid(), voice: p.voice}, controller.signal);
      } catch { return mine === token ? 'fetch_failed' : 'cancelled'; }
      finally { if (render === controller) render = undefined; }
      if (mine !== token) return 'cancelled';
      if (!clip || !clip.ok || typeof clip.audio_b64 !== 'string') return 'unavailable';
      for (let waited = 0; busy() && waited < patienceMs; waited += 250) {
        await wait(250);
        if (mine !== token) return 'cancelled';
      }
      if (mine !== token) return 'cancelled';
      if (busy()) return 'skipped_busy';  // the call is mid-turn; a late sample over it is worse than none
      try {
        const outcome = await sink.play(decode(clip.audio_b64), clip);
        return mine === token ? outcome : 'cancelled';
      } catch { return mine === token ? 'playback_failed' : 'cancelled'; }
    },
    stop() { token++; render?.abort(); sink.stop(); },
  };
};
