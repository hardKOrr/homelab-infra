// Submit public-domain Duck and Cover through the paste-a-URL page.
module.exports = async ({ page, step, url }) => {
  const video = 'https://archive.org/download/DuckandC1951/DuckandC1951_512kb.mp4';
  await page.goto(url);
  const oldCanary = page.getByRole('button', {name: 'Remove ed_1024_512kb from queue', exact: true});
  if (await oldCanary.isVisible()) await oldCanary.click();
  await step('download public-domain film through the page', async () => {
    await page.locator('input[placeholder*="URL"]:visible').first().fill(video);
    const response = page.waitForResponse(r => r.url().endsWith('/add'));
    await page.getByRole('button', {name: 'Download', exact: true}).filter({visible: true}).first().click();
    const reply = await (await response).json();
    if (reply.status !== 'ok') throw new Error(JSON.stringify(reply));
    const pending = page.getByRole('button', {name: 'Start download for DuckandC1951_512kb', exact: true});
    if (await pending.isVisible()) await pending.click();
    await page.waitForFunction(() => {
      const r = new XMLHttpRequest();
      r.open('GET', '/history?proof=' + Date.now(), false);
      r.send();
      const h = JSON.parse(r.responseText);
      return h.done.some(v => v.id === 'DuckandC1951_512kb' && v.status === 'finished');
    }, null, {timeout: 240000});
  });
  const history = await page.evaluate(async () => (await fetch('/history', {cache:'no-store'})).json());
  if (!history.done.some(v => v.id === 'DuckandC1951_512kb' && v.status === 'finished')) throw new Error('No completed download: ' + JSON.stringify(Object.fromEntries(Object.entries(history).map(([k,v]) => [k,v.map(x=>({id:x.id,status:x.status}))]))));
  await step('completed files: ' + JSON.stringify(history.done.map(v => ({id:v.id, filename:v.filename, status:v.status}))), async () => {});
};
