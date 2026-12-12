#!/usr/bin/env python3
"""Exercise the API canary against fresh, restored and deliberately damaged app state."""
import json
import subprocess
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from repo_root import ROOT

probe = (ROOT / 'ansible/roles/audiobookshelf/files/drill-canary.js').read_text()
# Run the actual probe, replacing only HTTP. State remains between each probe invocation.
harness = r'''
const fs = require('node:fs');
const state = {progress: null, bookmarks: []};
global.fetch = async (url, options) => {
  const path = new URL(url).pathname;
  const body = options.body && JSON.parse(options.body);
  let response = null;
  if (path === '/login') response = {user: {accessToken: 'fake'}};
  else if (path === '/api/libraries') response = {libraries: [{id: 'lib', mediaType: 'book', folders: [{fullPath: '/audiobooks'}]}]};
  else if (path.endsWith('/items')) response = {results: [{id: 'book', path: '/audiobooks/test', media: {duration: 120, numAudioFiles: 1, metadata: {title: 'Lab book'}}}]};
  else if (path === '/api/me') response = {mediaProgress: state.progress ? [state.progress] : [], bookmarks: state.bookmarks};
  else if (path === '/api/me/progress/book') {
    if (options.method === 'PATCH') state.progress = body;
    response = state.progress;
  } else if (path === '/api/me/item/book/bookmark') state.bookmarks = [body];
  else if (path === '/api/me/bookmarks/book') response = {bookmarks: state.bookmarks};
  else if (!path.endsWith('/scan')) throw Error(`Unexpected endpoint ${path}`);
  return {status: 200, text: async () => JSON.stringify(response)};
};
(async () => {
  const input = {id: 'd-test', username: 'root', password: 'fake'};
  await main({...input, action: 'fresh'});
  await main({...input, action: 'create'});
  const saved = structuredClone(state);
  await main({...input, action: 'verify'});
  state.progress.currentTime++;
  await require('node:assert/strict').rejects(main({...input, action: 'verify'}), /Listening position/);
  Object.assign(state, structuredClone(saved));
  state.bookmarks[0].time++;
  await require('node:assert/strict').rejects(main({...input, action: 'verify'}), /Named bookmark/);
  Object.assign(state, structuredClone(saved));
  await require('node:assert/strict').rejects(main({...input, action: 'fresh'}), /Fresh install/);
  console.log('PASS: fresh, round trip, corrupted progress, corrupted bookmark, stale fresh state');
})().catch(e => {console.error(e); process.exitCode = 1;});
'''
result = subprocess.run(['node', '-e', probe.split("let data = '';")[0] + harness], text=True, capture_output=True)
print(result.stdout, end='')
if result.returncode:
    print(result.stderr, file=sys.stderr)
    sys.exit(result.returncode)
