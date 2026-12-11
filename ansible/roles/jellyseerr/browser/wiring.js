// Post-Wire Media Stack acceptance: public setup state and the initial browser route.
// Use the direct app endpoint so external SSO does not replace the app response.
module.exports = async ({ page, step, url }) => {
  await step('Jellyseerr reports completed setup', async () => {
    const response = await page.request.get(`${url}/api/v1/settings/public`);
    if (!response.ok() || !(await response.json()).initialized) {
      throw new Error('Jellyseerr first-run setup is incomplete');
    }
  });
  await step('Jellyseerr renders beyond the setup wizard', async () => {
    await page.goto(url);
    await page.locator('body').waitFor();
    await page.waitForURL(target => target.pathname.startsWith('/login'));
    if (!(await page.locator('body').innerText()).trim()) throw new Error('Empty page');
  });
};
