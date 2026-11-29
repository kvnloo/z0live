// Three-switch replay and failure controls for the desktop mid-call OpenAI Realtime voice swap.
// Runs the real page callback from gesture-client.mjs in a vm against the real broker that
// test_voice_swap.py serves in-process (provider mint mocked there). OpenAI SDP and data channels are
// faked here; there is no microphone, credential, network or physical audio device. Synthetic text only.
import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';
import {webcrypto} from 'node:crypto';

const BASE = process.env.REPLAY_BASE, TOKEN = process.env.REPLAY_TOKEN, VOICES = process.env.REPLAY_VOICES;
const OUT = process.env.REPLAY_OUT;
if (!BASE || !TOKEN || !VOICES) throw Error('run through test_voice_swap.py (REPLAY_BASE/REPLAY_TOKEN/REPLAY_VOICES)');
const load = file => fs.readFileSync(new URL('../' + file, import.meta.url), 'utf8');
const client = load('gesture-client.mjs');
const pageCallback = client.match(/await page\.evaluate\((\(\{base,token\}\)=>\{[\s\S]*?\n\}),\{base,token\}\);/)[1];
const realFetch = globalThis.fetch;
const sleep = ms => new Promise(r => setTimeout(r, ms));
const prefsBytes = () => { try { return fs.readFileSync(VOICES, 'utf8'); } catch { return ''; } };
const savedVoice = () => { try { return JSON.parse(prefsBytes()).primary?.voices?.realtime; } catch { return undefined; } };
const label = v => v.charAt(0).toUpperCase() + v.slice(1);
const latencies = [];

async function until(check, what, ms = 4000) {
  const deadline = Date.now() + ms;
  while (Date.now() < deadline) { if (await check()) return; await sleep(5); }
  assert.fail('timed out waiting for ' + what);
}

async function call({sdpFail = [], noTrack = [], timing = {readyMs: 600, boundaryWaitMs: 900, confirmMs: 1500},
  delay = {}} = {}) {
  const pcs = [], audios = [], posts = [], state = {};
  const mic = {id: 'mic', enabled: true, stopped: false, stop() { this.stopped = true; }};
  const stream = {getTracks: () => [mic], getAudioTracks: () => [mic]};
  let microphoneOpens = 0, sdp = 0, rid = 0;
  class FakeAudio {
    constructor() { this.muted = false; this.srcObject = null; this.paused = true; audios.push(this); }
    async play() { this.paused = false; }
    pause() { this.paused = true; }
  }
  class FakePC {
    constructor() { this.n = pcs.length; this.closed = false; this.connectionState = 'new'; this.senders = []; this.sent = []; pcs.push(this); }
    addTrack(t) { this.senders.push({track: t}); }
    addTransceiver() { const s = {track: null, async replaceTrack(t) { s.track = t; }}; this.senders.push(s); return {sender: s}; }
    createDataChannel() {
      const pc = this;
      this.dc = {readyState: 'connecting', onopen: null, onmessage: null,
        send(raw) { const e = JSON.parse(raw); pc.sent.push(e); if (e.type === 'response.create') pc.respond(e); }};
      return this.dc;
    }
    async createOffer() { return {sdp: 'offer'}; }
    async setLocalDescription() {}
    async setRemoteDescription() {
      setTimeout(() => {
        if (this.closed) return;
        this.dc.readyState = 'open'; this.dc.onopen?.();
        if (!noTrack.includes(this.n)) { this.connectionState = 'connected'; this.ontrack?.({streams: [{id: 'remote' + this.n}]}); }
      }, 5);
    }
    close() { this.closed = true; this.connectionState = 'closed'; if (this.dc) this.dc.readyState = 'closed'; }
    emit(e) { return this.dc.onmessage({data: JSON.stringify(e)}); }
    // The provider answers each response.create with one spoken response (closed providers say nothing).
    async respond(create) {
      const id = 'resp' + this.n + '_' + (++rid), said = create.response?.instructions || '(continuation)';
      for (const e of [{type: 'response.created', response: {id}}, {type: 'output_audio_buffer.started'},
        {type: 'response.output_audio_transcript.done', item_id: id + 'i', content_index: 0, transcript: said.slice(0, 120)},
        {type: 'output_audio_buffer.stopped'}, {type: 'response.done', response: {id, status: 'completed'}}]) {
        await sleep(8);
        if (this.closed) return;
        await this.emit(e);
      }
    }
    creates() { return this.sent.filter(e => e.type === 'response.create'); }
    outputs() { return this.sent.filter(e => e.type === 'conversation.item.create').map(e => ({call_id: e.item.call_id, ...JSON.parse(e.item.output)})); }
  }
  const ctx = vm.createContext({
    window: {}, document: {querySelector: s => s === '#state' ? state : {}},
    navigator: {mediaDevices: {getUserMedia: async () => { microphoneOpens++; return stream; }}},
    RTCPeerConnection: FakePC, Audio: FakeAudio, URL, Blob, atob, crypto: webcrypto, AbortSignal, AbortController,
    setTimeout, clearTimeout, clearInterval, setInterval: (fn, ms) => setInterval(fn, ms === 2500 ? 100 : ms),
    performance, z0liveSwapTiming: timing,
    fetch: async (url, options = {}) => {
      if (url === 'https://api.openai.com/v1/realtime/calls') {
        const n = sdp++;
        return sdpFail.includes(n) ? {ok: false, text: async () => ''} : {ok: true, text: async () => 'answer'};
      }
      const path = new URL(url).pathname, body = options.body && JSON.parse(options.body);
      const entry = {path, body, at: performance.now()};
      posts.push(entry);
      if (delay[path]) await sleep(delay[path]);
      const r = await realFetch(url, options);
      entry.status = r.status;
      entry.result = await r.clone().json().catch(() => null);
      entry.doneAt = performance.now();
      return r;
    },
  });
  vm.runInContext(load('voice-preview-player.js'), ctx);
  vm.runInContext(load('realtime-voice-turn.mjs').replace('export function realtimeVoiceTurn', 'globalThis.z0liveRealtimeVoiceTurn = function'), ctx);
  vm.runInContext(load('realtime-voice-swap.mjs').replace('export function realtimeVoiceSwap', 'globalThis.z0liveRealtimeVoiceSwap = function'), ctx);
  vm.runInContext(`(${pageCallback})({base:${JSON.stringify(BASE)},token:${JSON.stringify(TOKEN)}})`, ctx);
  await ctx.window.z0live.toggle();
  const session = posts.find(p => p.path === '/v1/realtime/session').result;
  assert.equal(session.voice_swap, true, 'broker must advertise the swap (flag on in this replay)');
  let n = 0;
  // One finalized owner turn whose response calls set_voice_preference (plus optional extra calls).
  async function turn(pc, words, {args, extra = [], interrupt} = {}) {
    const k = ++n, item = `in${pcs.indexOf(pc)}_${k}`, resp = `user${k}`;
    await pc.emit({type: 'input_audio_buffer.speech_started', item_id: item});
    await pc.emit({type: 'input_audio_buffer.speech_stopped', item_id: item});
    await pc.emit({type: 'input_audio_buffer.committed', item_id: item});
    await pc.emit({type: 'conversation.item.input_audio_transcription.completed', item_id: item, transcript: words});
    await pc.emit({type: 'response.created', response: {id: resp}});
    const calls = [pc.emit({type: 'response.function_call_arguments.done', response_id: resp, call_id: 'voice' + k,
      name: 'set_voice_preference', arguments: JSON.stringify(args ?? {request: words})})];
    for (const [i, name] of extra.entries())
      calls.push(pc.emit({type: 'response.function_call_arguments.done', response_id: resp, call_id: `x${k}_${i}`, name, arguments: '{}'}));
    if (interrupt) await interrupt();
    await pc.emit({type: 'response.done', response: {id: resp, status: 'completed'}});
    return {k, done: Promise.all(calls)};
  }
  const commits = () => posts.filter(p => p.path === '/v1/realtime/swap/commit');
  const unmuted = () => audios.filter((a, i) => !a.muted && pcs[i] && !pcs[i].closed);
  return {pcs, audios, posts, mic, state, ctx, turn, commits, unmuted, sid: session.session_id,
    microphoneOpens: () => microphoneOpens, end: () => ctx.window.z0live.end()};
}

test('three consecutive switches keep one call, one mic, one output and confirm once each', async () => {
  // get_context outlasts the candidate's staging, so cutover has to wait for it.
  const c = await call({delay: {'/v1/tools/get_context': 600}, timing: {readyMs: 600, boundaryWaitMs: 3000, confirmMs: 1500}});
  const plan = [['Switch to Cedar.', 'cedar'], ['Use Sage, please.', 'sage'], ['Change your voice to Verse.', 'verse']];
  for (const [index, [words, voice]] of plan.entries()) {
    const old = c.pcs[c.pcs.length - 1];
    const extra = index === 2 ? ['get_context'] : [];
    const t0 = performance.now(), mark = old.sent.length;
    const {k} = await c.turn(old, words, {extra});
    const swapOutput = () => old.outputs().find(o => o.call_id === 'voice' + k);
    await until(() => swapOutput(), 'switching receipt');
    assert.deepEqual({...swapOutput(), call_id: undefined}, {call_id: undefined, ok: true, kind: 'swap', voice, status: 'switching', say: ''});
    const candidate = await (async () => { await until(() => c.pcs.length === index + 2, 'candidate peer'); return c.pcs[index + 1]; })();
    // Staged: silent sender and muted output while the old peer still owns the call.
    assert.equal(candidate.senders[0].track, null);
    assert.equal(c.audios[index + 1].muted, true);
    await until(() => candidate.senders[0].track === c.mic, 'cutover');
    const cutAt = performance.now();
    if (index === 2) {
      // The in-flight tool result went to the peer that asked for it, before cutover, with its continuation.
      const ctxOut = old.outputs().find(o => o.call_id === `x${k}_0`);
      assert.ok(ctxOut && ctxOut.ok !== false, 'get_context result delivered to the originating peer');
      const resultPost = c.posts.find(p => p.path === '/v1/tools/get_context');
      assert.ok(resultPost.doneAt < cutAt, 'cutover waited for the in-flight tool');
      assert.equal(old.sent.slice(mark).filter(e => e.type === 'response.create').length, 1, 'one continuation, in the old voice');
    } else {
      assert.equal(old.sent.slice(mark).filter(e => e.type === 'response.create').length, 0, 'no continuation or receipt in the old voice');
    }
    assert.equal(old.closed, true, 'old provider closed');
    assert.equal(c.audios[index].srcObject, null);
    assert.deepEqual(c.unmuted(), [c.audios[index + 1]], 'exactly one audio output owner');
    await until(() => savedVoice() === voice && c.commits().at(-1)?.result, 'preference persisted');
    const confirmations = c.pcs.flatMap(pc => pc.creates()).filter(e => e.response?.instructions?.includes(`This is ${label(voice)}.`));
    assert.equal(confirmations.length, 1, 'one confirmation in the new voice');
    assert.equal(candidate.creates()[0].response.instructions.includes(`This is ${label(voice)}.`), true);
    const commit = c.commits().at(-1);
    assert.equal(commit.result.outcome, 'cutover');
    assert.equal(commit.result.saved, true);
    latencies.push({swap: index + 1, voice, command_to_cutover_ms: commit.body.command_to_cutover_ms,
      command_to_confirm_audio_ms: commit.body.command_to_confirm_audio_ms, harness_turn_to_cutover_ms: Math.round(cutAt - t0)});
    // Stale events from the retired provider change nothing.
    await old.emit({type: 'response.created', response: {id: 'stale'}});
    await old.emit({type: 'response.function_call_arguments.done', response_id: 'stale', call_id: 'stale' + k, name: 'ask_z0', arguments: '{"question":"stale"}'});
    await old.emit({type: 'output_audio_buffer.started'});
    // The new peer has not heard the owner yet: a model-initiated tool call is a replay and is refused.
    await candidate.emit({type: 'response.created', response: {id: 'replay' + k}});
    await candidate.emit({type: 'response.function_call_arguments.done', response_id: 'replay' + k, call_id: 'replay' + k, name: 'ask_z0', arguments: '{"question":"redo it"}'});
    await candidate.emit({type: 'response.done', response: {id: 'replay' + k, status: 'completed'}});
    assert.equal(candidate.outputs().find(o => o.call_id === 'replay' + k)?.suppressed, 'voice_handoff_replay');
    assert.equal(c.posts.some(p => p.path === '/v1/tools/ask_z0'), false, 'no duplicate or stale work request');
    if (index === 0) {
      // A work result published after cutover is relayed once, by the new voice only.
      await until(() => candidate.creates().some(e => e.response?.instructions?.includes('Build finished')), 'inbox relay on the new peer', 6000);
      assert.equal(c.pcs.slice(0, 1).some(pc => pc.creates().some(e => e.response?.instructions?.includes('Build finished'))), false);
      await sleep(60);
    }
  }
  assert.equal(c.microphoneOpens(), 1, 'microphone acquired once');
  assert.equal(c.mic.stopped, false);
  const sids = new Set(c.posts.flatMap(p => Array.isArray(p.body) ? p.body.map(e => e.session_id) : p.body?.session_id ? [p.body.session_id] : []));
  assert.deepEqual([...sids], [c.sid], 'one logical broker call');
  assert.equal(c.posts.filter(p => p.path === '/v1/realtime/session').length, 1);
  await c.end();
  assert.equal(c.mic.stopped, true);
  assert.equal(c.pcs.every(pc => pc.closed), true);
  if (OUT) fs.writeFileSync(OUT, JSON.stringify({latencies}, null, 1));
});

async function failure(name, opts, drive) {
  test(name, async () => {
    const before = prefsBytes();
    const c = await call(opts);
    await drive(c);
    assert.equal(prefsBytes(), before, 'no preference write on a failed candidate');
    assert.equal(c.pcs[0].closed, false, 'original voice keeps the call');
    assert.deepEqual(c.unmuted(), [c.audios[0]]);
    assert.equal(c.pcs[0].senders[0].track, c.mic);
    await c.end();
  });
}
const notice = pc => pc.creates().filter(e => e.response?.instructions?.includes("couldn't switch voices"));

failure('candidate SDP rejected: old voice stays and says so once', {sdpFail: [1]}, async c => {
  await c.turn(c.pcs[0], 'Switch to Coral.');
  await until(() => notice(c.pcs[0]).length === 1, 'failure notice');
  assert.equal(c.commits().at(-1).body.outcome, 'failed');
  assert.equal(c.commits().at(-1).result.saved, false);
  await sleep(50);
  assert.equal(notice(c.pcs[0]).length, 1);
});

failure('candidate never produces media: closed after the ready deadline', {noTrack: [1]}, async c => {
  await c.turn(c.pcs[0], 'Switch to Coral.');
  await until(() => c.commits().length === 1, 'failed commit', 3000);
  assert.equal(c.commits()[0].body.reason, 'candidate_not_ready');
  assert.equal(c.pcs[1].closed, true);
  await until(() => notice(c.pcs[0]).length === 1, 'failure notice');
});

failure('no turn boundary: owner keeps talking, switch abandoned, notice waits for the floor', {}, async c => {
  await c.turn(c.pcs[0], 'Switch to Coral.', {interrupt: async () => {}});
  await until(() => c.pcs.length === 2, 'candidate');
  await c.pcs[0].emit({type: 'input_audio_buffer.speech_started', item_id: 'long'});
  await until(() => c.commits().length === 1, 'failed commit', 3000);
  assert.equal(c.commits()[0].body.reason, 'no_turn_boundary');
  assert.equal(c.pcs[1].closed, true);
  assert.equal(notice(c.pcs[0]).length, 0, 'never spoken over the owner');
  await c.pcs[0].emit({type: 'input_audio_buffer.speech_stopped', item_id: 'long'});
  await c.pcs[0].emit({type: 'response.created', response: {id: 'answer'}});
  await c.pcs[0].emit({type: 'response.done', response: {id: 'answer', status: 'completed'}});
  await until(() => notice(c.pcs[0]).length === 1, 'deferred notice');
});

failure('candidate error event while staged', {noTrack: [1], timing: {readyMs: 3000}}, async c => {
  await c.turn(c.pcs[0], 'Switch to Coral.');
  await until(() => c.pcs.length === 2 && c.pcs[1].dc?.readyState === 'open', 'staged candidate');
  await c.pcs[1].emit({type: 'error', error: {code: 'server_error'}});
  await until(() => c.commits().length === 1, 'failed commit');
  assert.equal(c.commits()[0].body.reason, 'candidate_error');
  assert.equal(c.pcs[1].closed, true);
});

failure('barge-in while the grant is in flight cancels it without a candidate', {delay: {'/v1/tools/set_voice_preference': 150}}, async c => {
  const {done} = await c.turn(c.pcs[0], 'Switch to Coral.', {interrupt: async () => {
    await sleep(60);
    await c.pcs[0].emit({type: 'input_audio_buffer.speech_started', item_id: 'barge'});
  }});
  await done;
  await until(() => c.commits().length === 1, 'grant cancelled');
  assert.equal(c.commits()[0].body.reason, 'barge_in');
  assert.equal(c.pcs.length, 1, 'no candidate minted');
  assert.equal(c.posts.some(p => p.path === '/v1/realtime/swap'), false);
});

failure('model-only override: tool arguments ask for a voice the owner never said', {}, async c => {
  const {done} = await c.turn(c.pcs[0], 'What is on my calendar?', {args: {request: 'Switch to Coral.'}});
  await done;
  await sleep(50);
  assert.equal(c.pcs.length, 1);
  assert.equal(c.posts.some(p => p.path === '/v1/realtime/swap'), false);
});

test('ending the call while a candidate is staged commits failed and closes everything', async () => {
  const before = prefsBytes();
  const c = await call({noTrack: [1], timing: {readyMs: 5000}});
  await c.turn(c.pcs[0], 'Switch to Coral.');
  await until(() => c.pcs.length === 2, 'staged candidate');
  await c.end();
  const commit = c.commits().at(-1);
  assert.equal(commit.body.reason, 'call_ended');
  const endIndex = c.posts.findIndex(p => p.path === `/v1/sessions/${c.sid}/end`);
  assert.ok(c.posts.indexOf(commit) < endIndex, 'candidate settled before the call ended');
  assert.equal(c.pcs.every(pc => pc.closed), true);
  assert.equal(notice(c.pcs[0]).length, 0);
  assert.equal(c.mic.stopped, true);
  assert.equal(prefsBytes(), before);
});
