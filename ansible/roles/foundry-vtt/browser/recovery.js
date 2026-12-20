// Recovery world is created through Setup, then rediscovered by a fresh browser after restore.
// Usage: browser-check with ?drill=create|fresh|verify&id=<run>.
module.exports = async ({ page, step, url, secrets }) => {
  const target = new URL(url);
  const mode = target.searchParams.get('drill') || 'verify';
  const id = `recovery-${(target.searchParams.get('id') || 'drill').toLowerCase()}`;
  const click = async text => page.getByText(text, { exact: true }).first().evaluate(e => e.click());
  await step('open administrator setup', async () => {
    await page.setViewportSize({ width: 1600, height: 1000 });
    await page.goto(target.origin);
    await page.waitForTimeout(3000);
    if (await page.locator('input[name=agree]').count()) {
      await page.locator('input[name=agree]').check();
      await page.locator('button[name=accept]').click();
      await page.waitForTimeout(3000);
    }
    if (await page.locator('input[name=adminPassword]').count()) {
      await page.locator('input[name=adminPassword]').fill(secrets.admin_key);
      await page.locator('button[type=submit]').click();
    }
    await page.getByText('Game Worlds', { exact: true }).waitFor();
    await page.waitForTimeout(3000);
    if (await page.getByText('Decline Sharing', { exact: true }).count()) await click('Decline Sharing');
  });
  if (mode === 'create') {
    await step('install the free worldbuilding system', async () => {
      await click('Game Systems');
      if (await page.locator('[data-package-id=worldbuilding]').count()) return;
      await click('Install System');
      await page.locator('input[name=manifestURL]').fill('https://raw.githubusercontent.com/foundryvtt/worldbuilding/master/system.json');
      await page.locator('[data-action=installUrl]').evaluate(e => e.click());
      await page.waitForTimeout(20000);
      await page.goto(`${target.origin}/setup`);
      await page.getByText('Game Worlds', { exact: true }).waitFor();
    });
    await step('create the canary world through Setup', async () => {
      await click('Game Worlds');
      await click('Create World');
      await page.locator('input[name=title]').fill(id);
      await page.locator('input[name=id]').fill(id);
      await page.locator('select[name=system]').selectOption('worldbuilding');
      await page.locator('form').filter({ has: page.locator('input[name=title]') }).locator('button[type=submit]').evaluate(e => e.click());
      await page.locator(`input[name=title]`).waitFor({ state: 'hidden' });
    });
  }
  await step(mode === 'fresh' ? 'fresh install has no canary world' : 'Setup lists the recovered world', async () => {
    await click('Game Worlds');
    const world = page.locator(`[data-package-id="${id}"]`);
    if (mode === 'fresh') {
      if (await world.count()) throw new Error('canary survived Remove');
    } else await world.first().waitFor();
  });
};
