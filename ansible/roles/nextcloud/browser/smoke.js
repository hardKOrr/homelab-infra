// Sign in through the canonical proxy URL and inspect the admin overview's own checks.
// Uses the retained Vaultwarden admin login; emits only check names and severities.
module.exports = async ({ page, step, url, secrets }) => {
  await step('retained administrator signs in through the trusted domain', async () => {
    await page.goto(`${url}/login`);
    await page.fill('input[name=user]', secrets.admin_user);
    await page.fill('input[name=password]', secrets.admin_password);
    await page.locator('button[type=submit], input[type=submit]').first().click();
    await page.waitForURL(u => !u.pathname.includes('/login'));
  });

  await step('admin overview reports healthy proxy, cache and background jobs', async () => {
    const result = page.waitForResponse(r => r.url().includes('/settings/ajax/checksetup') && r.request().method() === 'GET', { timeout: 120000 });
    await page.goto(`${url}/settings/admin/overview`);
    const response = await result;
    if (!response.ok()) throw new Error(`overview checks returned ${response.status()}`);
    const body = await response.json();
    const checks = [];
    const walk = (value, path = '') => {
      if (!value || typeof value !== 'object') return;
      if ('severity' in value) checks.push({ ...value, key: path });
      else for (const [key, child] of Object.entries(value)) walk(child, `${path}/${key}`);
    };
    walk(body);
    if (!checks.length) throw new Error('overview returned no setup checks');
    const relevant = checks.filter(c => /forwarded|proxy|trusted.?domain|memcache|memory.?cache|cron|background.?job/i.test(JSON.stringify(c)));
    for (const category of [/forwarded|proxy/i, /memcache|memory.?cache/i, /cron|background.?job/i]) {
      if (!relevant.some(c => category.test(JSON.stringify(c)))) throw new Error(`overview lacks ${category} checks`);
    }
    const bad = relevant.filter(c => /error|warning/i.test(String(c.severity)));
    if (bad.length) throw new Error(`setup warnings: ${bad.map(c => `${c.key}: ${c.severity}`).join(', ')}`);
    console.log(`overview: ${relevant.map(c => `${c.key}=${c.severity}`).join(', ')}`);
  });
};
