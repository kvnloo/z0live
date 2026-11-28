// Replays the broker's real tool result + clip (fixture written by test_voice_preview.py) through the desktop
// voice window's preview handler and checks the bytes that reach the output sink.
import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import crypto from 'node:crypto';
import '../voice-preview-player.js';
const fx = JSON.parse(fs.readFileSync(process.env.Z0LIVE_PREVIEW_FIXTURE, 'utf8'));
const sha = b => crypto.createHash('sha256').update(b).digest('hex');
const rig = ({busyFor = 0, clip = fx.clip} = {}) => {
  const played = [], calls = [], state = {stops: 0, busy: busyFor};
  const player = globalThis.z0livePreviewPlayer({
    req: async (path, body) => { calls.push([path, body]); return clip; },
    sid: () => fx.sid,
    busy: () => state.busy-- > 0,
    sink: {play: (bytes, meta) => { played.push({bytes, meta}); return 'played'; }, stop: () => state.stops++},
    wait: async () => {}, patienceMs: 1000,
  });
  return {player, played, calls, state};
};
test('plays the exact broker bytes once the call is quiet', async () => {
  const r = rig({busyFor: 3});
  assert.equal(await r.player.offer(fx.tool_result), 'played');
  assert.deepEqual(r.calls, [['/v1/voice/preview', {session_id: fx.sid, voice: 'cedar'}]]);
  assert.equal(r.played.length, 1);
  assert.equal(sha(r.played[0].bytes), fx.wav_sha256);
  assert.equal(r.played[0].bytes.length, fx.wav_bytes);
  assert.equal(r.played[0].meta.voice, 'cedar');
});
test('never plays over a call that stays busy', async () => {
  const r = rig({busyFor: 1e9});
  assert.equal(await r.player.offer(fx.tool_result), 'skipped_busy');
  assert.equal(r.played.length, 0);
});
test('barge-in or end stops it before it starts and after', async () => {
  const r = rig({busyFor: 2});
  const pending = r.player.offer(fx.tool_result);
  r.player.stop();
  assert.equal(await pending, 'cancelled');
  assert.equal(r.played.length, 0);
  assert.equal(r.state.stops, 2);
});
test('a refused or failed render plays nothing', async () => {
  for (const clip of [{ok: false, say: "I couldn't render that sample."}, {ok: true}]) {
    const r = rig({clip});
    assert.equal(await r.player.offer(fx.tool_result), 'unavailable');
    assert.equal(r.played.length, 0);
  }
});
test('results that offer no preview do nothing and never fetch', async () => {
  const r = rig();
  for (const result of [fx.refusal, {ok: true, say: 'Next call uses Cedar.'}, null, {ok: true, preview: {voice: 'cedar'}}]) {
    assert.equal(await r.player.offer(result), 'none');
  }
  assert.equal(r.calls.length, 0);
  assert.equal(r.played.length, 0);
});
