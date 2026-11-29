// Mid-call voice swap for direct OpenAI Realtime. A provider session cannot change voice after it has
// spoken, so the page stages a second peer under the same broker session and hands the call over at a
// turn boundary. The page supplies the transport hooks; this module owns ordering and failure handling.
//
// Phases: minting -> staging (candidate connected, mic sender silent, audio muted) -> boundary (wait for a
// quiet turn) -> confirming (candidate owns mic and output; one spoken confirmation) -> committed.
// Any failure before cutover closes the candidate, keeps the old voice and commits `failed` (no preference
// write). Latency: t0 = the page receives the broker's swap grant for the finalized command;
// command_to_cutover_ms = t0 -> output/mic ownership moves to the candidate;
// command_to_confirm_audio_ms = t0 -> the candidate's first output_audio_buffer.started.
export function realtimeVoiceSwap({req, sid, connect, ready, busy, quietFor, cutover, retire, confirm, notify,
  now = () => performance.now(), boundaryMs = 350, readyMs = 15000, boundaryWaitMs = 15000, confirmMs = 10000,
  pollMs = 20}) {
  let current = null;
  const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));
  const label = voice => voice.charAt(0).toUpperCase() + voice.slice(1);
  const live = s => { if (current !== s || s.aborted) throw Error('aborted'); };
  async function until(s, check, ms, reason) {
    const deadline = now() + ms;
    while (true) {
      live(s);
      if (check()) return;
      if (now() >= deadline) throw Error(reason);
      await sleep(pollMs);
    }
  }
  async function commit(s, outcome, reason) {
    const body = {session_id: s.sid, swap_id: s.swap_id, outcome};
    if (reason) body.reason = reason;
    if (s.tCut !== undefined) body.command_to_cutover_ms = Math.round(s.tCut - s.t0);
    if (s.tAudio !== undefined) body.command_to_confirm_audio_ms = Math.round(s.tAudio - s.t0);
    try { return await req('/v1/realtime/swap/commit', body); } catch { return {ok: false, outcome}; }
  }
  async function fail(s, reason, {speak = true} = {}) {
    if (s.settled) return;
    s.settled = true;
    if (current === s) current = null;
    if (s.candidate) retire(s.candidate);
    const receipt = await commit(s, 'failed', reason);
    if (speak) notify("I couldn't switch voices. Your voice setting is unchanged.");
    return receipt;
  }
  async function finish(s) {
    if (s.settled) return;
    s.settled = true;
    clearTimeout(s.confirmTimer);
    if (current === s) current = null;
    const receipt = await commit(s, 'cutover');
    if (receipt?.say) notify(receipt.say);
    return receipt;
  }
  async function start(grant) {
    if (current) return false;
    const s = current = {swap_id: grant.swap_id, voice: grant.voice, sid: sid(), t0: now(), phase: 'minting'};
    try {
      const minted = await req('/v1/realtime/swap', {session_id: s.sid, swap_id: s.swap_id});
      live(s);
      if (minted?.voice !== s.voice || typeof minted.value !== 'string') throw Error('mint_mismatch');
      s.phase = 'staging';
      s.candidate = await connect(minted);
      live(s);
      await until(s, () => ready(s.candidate), readyMs, 'candidate_not_ready');
      s.phase = 'boundary';
      while (true) {
        await until(s, () => !busy() && quietFor() >= boundaryMs, boundaryWaitMs, 'no_turn_boundary');
        // Attaching the microphone is async; the floor may have changed meanwhile, so check again.
        if (await cutover(s.candidate, () => current === s && !s.aborted && !busy())) break;
      }
      s.tCut = now();
      s.phase = 'confirming';
      s.confirmTimer = setTimeout(() => finish(s), confirmMs);
      confirm(s.candidate, `This is ${label(s.voice)}.`);
      return true;
    } catch (err) {
      // A candidate that finished connecting after an abort must still be closed (retire is idempotent).
      if (s.candidate) retire(s.candidate);
      if (!s.settled) await fail(s, err?.message || 'failed', {speak: !s.aborted});
      return false;
    }
  }
  return {
    start,
    get phase() { return current?.phase; },
    get candidate() { return current?.candidate; },
    // Events from the peer that now owns the call (after cutover) for the confirmation turn.
    responseCreated(e) { if (current?.phase === 'confirming' && !current.confirmId) current.confirmId = e.response?.id; },
    audioStarted() { if (current?.phase === 'confirming' && current.tAudio === undefined) current.tAudio = now(); },
    responseDone(e) { if (current?.phase === 'confirming' && current.confirmId && e.response?.id === current.confirmId) finish(current); },
    // Events from a staged candidate that does not own the call yet.
    candidateEvent(e) { if (e.type === 'error' && current && current.phase !== 'confirming') { current.aborted = true; fail(current, 'candidate_error'); } },
    abort(reason) {
      const s = current;
      if (!s) return Promise.resolve();
      if (s.phase === 'confirming') return finish(s); // already cut over: the call is in the new voice
      s.aborted = true;
      return fail(s, reason, {speak: false});
    },
    cancelGrant(grant, reason) { return req('/v1/realtime/swap/commit', {session_id: sid(), swap_id: grant.swap_id, outcome: 'failed', reason}).catch(() => {}); },
  };
}
