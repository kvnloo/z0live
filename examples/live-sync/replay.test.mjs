import assert from 'node:assert/strict';
import test from 'node:test';
import {resolve} from './replay.mjs';
const catalog = new Map([['r1','card']]);
const base = {event:'lanes.card_spoken', epoch:7, seq:4, lanes:['r1']};
test('both spoken event kinds resolve the stable ID', () => {
  for (const event of [base.event, 'lanes.card_earlier_spoken']) {
    assert.deepEqual(resolve({...base,event},7,3,catalog), {seq:4,card:'card'});
  }
});
test('old epoch, duplicate, and lower sequence do not move the UI', () => {
  assert.equal(resolve(base,8,0,catalog),null);
  assert.equal(resolve(base,7,4,catalog),null);
  assert.equal(resolve(base,7,5,catalog),null);
});
test('foreign kind, unknown IDs, and malformed or multi-lane inputs do not navigate', () => {
  for (const edit of [{event:'turn.done'}, {lanes:['missing']}, {lanes:['r1','r1']}, {lanes:'r1'}, {seq:4.1}]) {
    assert.equal(resolve({...base,...edit},7,0,catalog),null);
  }
});
