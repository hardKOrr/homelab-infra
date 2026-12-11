// Post-Wire Media Stack acceptance against the direct app endpoint.
module.exports = async ({ page, step, url }) => {
  await step('Maintainerr reports completed media-server setup', async () => {
    const response = await page.request.get(`${url}/api/settings/test/setup`);
    if (!response.ok() || await response.json() !== true) {
      throw new Error('Maintainerr media-server setup is incomplete');
    }
  });
  await step('Maintainerr renders its application', async () => {
    await page.goto(url);
    await page.locator('body').waitFor();
    if (!(await page.locator('body').innerText()).trim()) throw new Error('Empty page');
  });
};
