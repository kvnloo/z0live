import assert from 'node:assert/strict';
import test from 'node:test';
import { localToIso, isApprovalNudge, renderApproval } from './web_assets/meeting.mjs';

class Node {
  constructor(tag) { this.tag = tag; this.children = []; this.textContent = ''; this.listeners = {}; }
  append(...n) { this.children.push(...n); }
  replaceChildren() { this.children = []; }
  addEventListener(e, f) { this.listeners[e] = f; }
  all() { return [this, ...this.children.flatMap((c) => c.all())]; }
  text() { return this.all().map((n) => n.textContent).join('\n'); }
}
const doc = { createElement: (t) => new Node(t) };
const envelope = (status, receipt) => ({ request: { id: 'r1', hash: 'h1', status, receipt,
  payload: { cards: [{ title: '<b>Send deck</b>', body: 'Kevin: send deck' }, { title: 'Review', body: 'Avery' }],
    event: { summary: 'Sync', start: '2026-12-01T16:00:00Z', end: '2026-12-01T16:30:00Z' }, board: 'ops', assignee: 'tek', calendar_id: 'cal' } } });

test('explicit zone converts to ISO Z, including DST and invalid input', () => {
  assert.equal(localToIso('2026-12-01', '10:00', 'America/Chicago'), '2026-12-01T16:00:00Z');
  assert.equal(localToIso('2026-07-01', '10:00', 'America/Chicago'), '2026-07-01T15:00:00Z');
  assert.equal(localToIso('2026-12-01', '10:00', 'America/Chicago', 30), '2026-12-01T16:30:00Z');
  assert.equal(localToIso('2026-12-01', '10:00', 'Asia/Kolkata'), '2026-12-01T04:30:00Z');
  assert.equal(localToIso('2026-02-31', '10:00', 'UTC'), null);
  assert.equal(localToIso('2026-12-01', '25:00', 'UTC'), null);
  assert.equal(localToIso('2026-12-01', '10:00', 'Not/AZone'), null);
  assert.equal(localToIso('', '10:00', 'UTC'), null);
});

test('only the z0 bot signal on hermes.approvals is a nudge', () => {
  const bot = { identity: 'z0', attributes: { 'hermes.role': 'bot' } };
  assert.equal(isApprovalNudge('hermes.approvals', bot), true);
  assert.equal(isApprovalNudge('other', bot), false);
  assert.equal(isApprovalNudge('hermes.approvals', { identity: 'guest-a', attributes: { 'hermes.role': 'bot' } }), false);
  assert.equal(isApprovalNudge('hermes.approvals', { identity: 'z0', attributes: { 'hermes.role': 'full' } }), false);
  assert.equal(isApprovalNudge('hermes.approvals', { identity: 'z0' }), false);
  assert.equal(isApprovalNudge('hermes.approvals', undefined), false);
});

test('pending preview shows exact effects, approve tap and spoken hint; text is inert', () => {
  const root = new Node('div');
  let got;
  const button = renderApproval(doc, root, envelope('pending', null), { onApprove: (r) => { got = r; } });
  const text = root.text();
  assert.match(text, /<b>Send deck<\/b>/);
  assert.ok(root.all().every((n) => n.tag !== 'b'));
  assert.match(text, /2026-12-01T16:00:00Z → 2026-12-01T16:30:00Z/);
  assert.match(text, /say “approve”/);
  assert.match(text, /Board: ops/);
  button.listeners.click();
  assert.deepEqual([got.id, got.hash], ['r1', 'h1']);
});

test('partial receipt marks unverified effects and offers no approve', () => {
  const root = new Node('div');
  const button = renderApproval(doc, root, envelope('partial', { cards: ['t_1'], event: null }));
  const text = root.text();
  assert.equal(button, null);
  assert.match(text, /Created: t_1/);
  assert.match(text, /Not created yet/);
  assert.match(text, /not verified/);
});

test('done shows ids; empty envelope is handled', () => {
  const root = new Node('div');
  renderApproval(doc, root, envelope('done', { cards: ['t_1', 't_2'], event: 'evt9' }));
  assert.match(root.text(), /Created: evt9/);
  renderApproval(doc, root, { request: null });
  assert.match(root.text(), /No approval request/);
});
