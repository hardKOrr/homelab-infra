// Recovery drill API probe, run by tasks/drill-canary.yml inside the app's Node runtime.
// Input JSON on stdin keeps retained credentials out of command arguments and output.
const assert = require('node:assert/strict');
const crypto = require('node:crypto');

async function main(input) {
  let token;
  async function api(path, method = 'GET', body, allowed = [200]) {
    const response = await fetch(`http://127.0.0.1:80${path}`, {
      method,
      headers: {'Content-Type': 'application/json', ...(token ? {Authorization: `Bearer ${token}`} : {})},
      ...(body === undefined ? {} : {body: JSON.stringify(body)}),
      signal: AbortSignal.timeout(120000)
    });
    assert(allowed.includes(response.status), `${method} ${path}: HTTP ${response.status}`);
    const text = await response.text();
    try { return JSON.parse(text); } catch { return null; }
  }
  const login = await api('/login', 'POST', {username: input.username, password: input.password});
  token = login.user.accessToken;
  assert(token, 'Login must return an accessToken');
  const name = `recovery-drill-${input.id}`;
  const position = 10 + crypto.createHash('sha256').update(input.id).digest().readUInt16BE(0) / 10000;
  const libraries = (await api('/api/libraries')).libraries;
  const library = libraries.find(l => l.mediaType === 'book' && l.folders.some(f => f.fullPath === '/audiobooks'));
  assert(library, 'Deploy must create the mounted book library');
  if (input.action === 'create') await api(`/api/libraries/${library.id}/scan`, 'POST');
  let items = [];
  for (let attempt = 0; attempt < (input.action === 'create' ? 30 : 1); attempt++) {
    items = (await api(`/api/libraries/${library.id}/items?limit=100`)).results;
    if (items.some(i => i.media.duration > position && i.media.numAudioFiles > 0)) break;
    if (input.action === 'create') await new Promise(resolve => setTimeout(resolve, 2000));
  }
  items.sort((a, b) => a.path.localeCompare(b.path));
  if (input.action === 'fresh') {
    const user = await api('/api/me');
    assert.equal(user.mediaProgress.length, 0, 'Fresh install must have no listening progress');
    assert(!user.bookmarks.some(b => b.title === name), 'Fresh install must have no drill bookmark');
    console.log('Fresh instance: both canaries absent');
    return;
  }
  const item = items.find(i => i.media.duration > position && i.media.numAudioFiles > 0);
  assert(item, 'Scan must list a playable lab audiobook; put a LibriVox book under audiobooks');
  if (input.action === 'create') {
    await api(`/api/me/progress/${item.id}`, 'PATCH', {
      currentTime: position, duration: item.media.duration,
      progress: position / item.media.duration, isFinished: false
    });
    await api(`/api/me/item/${item.id}/bookmark`, 'POST', {time: 5, title: name});
  }
  const progress = await api(`/api/me/progress/${item.id}`);
  const bookmarks = (await api(`/api/me/bookmarks/${item.id}`)).bookmarks;
  assert.equal(progress.currentTime, position, 'Listening position must restore exactly');
  assert.equal(progress.duration, item.media.duration);
  assert.equal(progress.isFinished, false);
  assert.deepEqual(bookmarks.filter(b => b.title === name).map(b => [b.time, b.title]), [[5, name]],
    'Named bookmark must restore exactly');
  console.log(`API lists audiobook: ${item.media.metadata.title}; listening position=${position}; bookmark=${name} at 5s`);
}

let data = '';
process.stdin.on('data', chunk => { data += chunk; });
process.stdin.on('end', () => main(JSON.parse(data)).catch(error => {
  console.error(error.message);
  process.exitCode = 1;
}));
