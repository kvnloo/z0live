// Join the response and the asynchronous ASR result by the provider's input item ID.
export function realtimeVoiceTurn({record, submit, waitMs = 2500}) {
  let committed, response, generation = 0;
  const items = new Map();
  const unconfirmed = {ok: false, say: "I couldn't confirm what you said. No voice setting changed."};
  function item(id) {
    if (!items.has(id)) {
      if (items.size >= 16) items.delete(items.keys().next().value);
      let finish;
      const ready = new Promise(resolve => { finish = resolve; });
      items.set(id, {id, ready, finish, recording: false});
    }
    return items.get(id);
  }
  function observe(e) {
    switch (e.type) {
      case 'input_audio_buffer.speech_started':
        generation++;
        committed = response = undefined;
        break;
      case 'input_audio_buffer.committed':
        if (e.item_id) committed = item(e.item_id);
        break;
      case 'response.created':
        response = committed && {id: e.response.id, input: committed, used: false};
        committed = undefined; // inbox and tool continuation responses must not inherit it
        break;
      case 'conversation.item.input_audio_transcription.completed':
      case 'conversation.item.input_audio_transcription.failed': {
        if (!e.item_id) break;
        const input = item(e.item_id);
        if (input.recording) break;
        input.recording = true;
        if (!e.transcript?.trim()) input.finish(false);
        else Promise.resolve().then(() => record(input.id, e.transcript)).then(
          ack => input.finish(ack?.ok === true), () => input.finish(false));
        break;
      }
    }
  }
  async function apply(e, body) {
    const turn = response, start = generation;
    if (!turn || turn.id !== e.response_id || turn.used) return unconfirmed;
    turn.used = true;
    let timeout;
    try {
      const ready = await Promise.race([turn.input.ready,
        new Promise(resolve => { timeout = setTimeout(resolve, waitMs, false); })]);
      if (!ready || generation !== start) return unconfirmed;
      return submit({...body, input_item_id: turn.input.id});
    } finally { clearTimeout(timeout); }
  }
  return {observe, apply};
}
