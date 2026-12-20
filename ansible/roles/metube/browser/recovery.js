// Recovery canary: a public-domain film queued without starting its download.
module.exports = async ({ page, step, url }) => {
  const target = new URL(url);
  const mode = target.searchParams.get('drill') || 'verify';
  const video = 'https://archive.org/download/DuckandC1951/DuckandC1951_512kb.mp4';
  await page.goto(target.origin);
  const api = async (path, body) => page.evaluate(async ([p, b]) => {
    const r = await fetch(p, b === undefined ? {} : {
      method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(b)
    });
    if (!r.ok) throw new Error(`${p}: ${r.status}`);
    return r.json();
  }, [path, body]);
  await step('queued public-domain download survives recovery', async () => {
    if (mode === 'create') {
      const added = await api('/add', {url: video, quality: 'best', format: 'mp4', auto_start: false});
      if (added.status !== 'ok') throw new Error(JSON.stringify(added));
    }
    const history = await api('/history');
    const queued = [...history.queue, ...history.pending].filter(v => new URL(v.url).pathname.endsWith('/DuckandC1951_512kb.mp4'));
    if (mode === 'fresh') {
      if (queued.length) throw new Error('Queued canary survived Remove');
    } else {
      if (queued.length !== 1) throw new Error(`Expected one queued canary, got ${queued.length}`);
      if (target.searchParams.get('final') === '1') {
        await page.getByRole('button', {name: 'Remove DuckandC1951_512kb from queue', exact: true}).click();
      }
    }
  });
};
