import assert from 'node:assert/strict';
import test from 'node:test';
import { createRequire } from 'node:module';
import { publishDefaults } from './web_assets/meeting.mjs';

const sdk = createRequire(import.meta.url)('./web_assets/livekit-client-2.18.5.umd.js');

test('pinned SDK exposes the encoder capability probe used by the client', () => {
  assert.equal(sdk.version, '2.18.5');
  assert.equal(typeof sdk.supportsAV1, 'function');
});

test('an AV1-capable sender is configured for L3T3 with VP8 backup', () => {
  const room = new sdk.Room({ publishDefaults: publishDefaults(true) });
  assert.equal(room.options.publishDefaults.videoCodec, 'av1');
  assert.equal(room.options.publishDefaults.scalabilityMode, 'L3T3');
  assert.deepEqual(room.options.publishDefaults.backupCodec, { codec: 'vp8' });
  assert.equal(room.options.publishDefaults.red, true);
});

test('a sender without AV1 uses VP8 simulcast and Opus RED', () => {
  const room = new sdk.Room({ publishDefaults: publishDefaults(false) });
  assert.equal(room.options.publishDefaults.videoCodec, 'vp8');
  assert.equal(room.options.publishDefaults.simulcast, true);
  assert.equal(room.options.publishDefaults.red, true);
});
