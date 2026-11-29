import assert from 'node:assert/strict';
import { createRequire } from 'node:module';
import { join } from 'node:path';
import { after, before, test } from 'node:test';
import recipe from '../recipes/google-meet.mjs';

const { chromium } = createRequire(join(process.env.Z0_PLAYWRIGHT_DIR, 'fixture.cjs'))('playwright');
let browser;
before(async () => { browser = await chromium.launch({ channel: 'chromium' }); });
after(async () => { await browser?.close(); });

async function fixture(run, outcome = 'admit') {
  const page = await browser.newPage();
  try {
    await page.setContent(`<button onclick="this.remove(); document.querySelector('section').hidden=false">Continue as guest</button>
      <section hidden><input aria-label="Enter your name"><button disabled id="ask">Ask to join</button></section>
      <div id="state"></div><button id="admit" hidden>Host admits</button><button id="leave" hidden>Leave call</button>
      <button id="mic" hidden>Turn on microphone</button>
      <script>
        const field = document.querySelector('input'), el = id => document.getElementById(id);
        field.oninput = () => { el('ask').disabled = !field.value; };
        el('ask').onclick = () => {
          document.querySelector('section').hidden = true;
          el('state').textContent = ${JSON.stringify(outcome)} === 'deny' ? "You can't join this video call" : 'Waiting for host';
          el('admit').hidden = ${JSON.stringify(outcome)} !== 'admit';
        };
        el('admit').onclick = () => { el('admit').hidden = true; el('leave').hidden = false; el('mic').hidden = false; };
        el('mic').onclick = () => { el('mic').textContent = 'Turn off microphone'; };
      </script>`);
    await run(page);
  } finally { await page.close(); }
}

test('guest enters the configured name and stays pending until the host admits', () => fixture(async page => {
  let settled = false;
  const pending = recipe.join(page, { name: "z0 (test assistant)", meetAdmitTimeoutMs: 15000 });
  pending.then(() => { settled = true; }, () => { settled = true; });
  await page.getByText('Waiting for host').waitFor({ timeout: 5000 });
  assert.equal(await page.locator('input').inputValue(), 'z0 (test assistant)');
  // Baseline marks the leg joined ~5.5s after asking, while the host still hasn't admitted.
  await new Promise(resolve => setTimeout(resolve, 6200));
  assert.equal(settled, false, 'join settled before host admission');
  await page.getByRole('button', { name: 'Host admits' }).click();
  await pending;
  assert.equal(await page.getByRole('button', { name: 'Turn off microphone' }).count(), 1);
}));

test('guest defaults to z0 and times out without an admit', () => fixture(async page => {
  await assert.rejects(recipe.join(page, { meetAdmitTimeoutMs: 500 }), /timed out waiting for host admission/i);
  assert.equal(await page.locator('input').inputValue(), 'z0');
}, 'timeout'));

test('guest reports exact refusal without assuming why or suggesting an account fallback', () => fixture(async page => {
  await assert.rejects(recipe.join(page, { name: 'z0', meetAdmitTimeoutMs: 5000 }), {
    message: "Meet refused the join: You can't join this video call",
  });
}, 'deny'));
