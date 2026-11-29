// Google Meet: a visible guest that the host admits from inside the meeting.
const visible = locator => locator.filter({ visible: true });
const button = (page, name) => visible(page.getByRole('button', { name })).first();

export default {
  name: 'google-meet',
  match: /^https:\/\/meet\.google\.com\//i,
  async join(page, cfg) {
    const guest = visible(page.getByRole('button', { name: /^Continue as guest$/ })
      .or(page.getByText('Continue as guest', { exact: true }))).first();
    const name = visible(page.locator('input[aria-label$="our name" i], input[placeholder$="our name" i]')).first();
    const ask = button(page, /^Ask to join$/);
    const join = button(page, /^(Join now|Join|Join here too)$/);
    const other = button(page, /^Other ways to join$/);
    const inCall = button(page, /Leave call/);
    const refused = visible(page.getByText(/^(You can['’]t join this video call|You can['’]t join this call|Your request to join was denied|Someone denied your request to join)[.!]?$/i)).first();
    const checkRefusal = async () => {
      if (await refused.isVisible()) throw new Error(`Meet refused the join: ${(await refused.innerText()).trim()}`);
    };

    if (!cfg.meetSignedIn) {
      await guest.or(name).or(refused).first().waitFor({ timeout: 25000 });
      await checkRefusal();
      if (await guest.isVisible()) await guest.click({ timeout: 10000 });
      await name.or(refused).first().waitFor({ timeout: 15000 });
      await checkRefusal();
      await name.fill(cfg.name?.trim() || 'z0', { timeout: 10000 });
      await ask.or(join).or(refused).first().waitFor({ timeout: 10000 });
      await checkRefusal();
      // Open-access rooms may offer Join now rather than Ask to join. Never switch identity.
      await (await ask.isVisible() ? ask : join).click({ timeout: 10000 });
    } else {
      await join.or(ask).or(other).or(refused).first().waitFor({ timeout: 25000 });
      await checkRefusal();
      // When this account is already in the call, Join here too is behind Other ways to join.
      // Never pick Switch here: it would move the other session out of the call.
      if (!await join.isVisible() && !await ask.isVisible() && await other.isVisible()) {
        await button(page, /^Got it$/).click({ timeout: 2000 }).catch(() => {});
        await other.click({ timeout: 10000 });
      }
      await visible(join.or(ask)).first().click({ timeout: 10000 });
    }

    const timeout = cfg.meetAdmitTimeoutMs ?? 180000;
    try {
      await inCall.or(refused).first().waitFor({ timeout });
    } catch (e) {
      if (e.name !== 'TimeoutError') throw e;
      throw new Error(`Meet timed out waiting for host admission after ${timeout / 1000} seconds`);
    }
    await checkRefusal();
    await button(page, /^Turn on microphone/).click({ timeout: 3000 }).catch(() => {});
  },
  async share(page) { await page.getByRole('button', { name: /Share screen|Present now/ }).first().click({ timeout: 8000 }); },
  async unshare(page) { await page.getByRole('button', { name: /Stop (sharing|presenting)/ }).first().click({ timeout: 8000 }).catch(() => {}); },
  async leave(page) { await button(page, /Leave call/).click({ timeout: 5000 }).catch(() => {}); },
};
