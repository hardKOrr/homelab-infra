// Recovery hook: node -e <this file> create|fresh|verify <drill-id>.
// Use the frontend API for a group and an application setting. Never emit radio secrets.
const fs = require('fs');
const crypto = require('crypto');
const assert = require('assert/strict');
const [action, id] = process.argv.slice(1);
const name = `drill-${id}`;
const Socket = globalThis.WebSocket || require('/app/node_modules/ws');
const socket = new Socket('ws://127.0.0.1:8080/api');
const retained = {};
const pending = new Map();
let sequence = 0;
const deadline = setTimeout(() => { console.error('Frontend API timed out'); process.exit(1); }, 45000);
function request(topic, payload) {
  const transaction = `drill-${++sequence}`;
  return new Promise((resolve, reject) => {
    pending.set(transaction, { resolve, reject });
    socket.send(JSON.stringify({ topic: `bridge/request/${topic}`, payload: { ...payload, transaction } }));
  });
}
const watchers = [];
function waitFor(check) {
  if (check()) return Promise.resolve();
  return new Promise(resolve => watchers.push({ check, resolve }));
}
let started = false;
socket.onmessage = async ({ data }) => {
  try {
    const message = JSON.parse(data);
    const response = pending.get(message.payload?.transaction);
    if (response && message.topic.startsWith('bridge/response/')) {
      pending.delete(message.payload.transaction);
      if (message.payload.status !== 'ok') response.reject(new Error('Frontend request failed'));
      else response.resolve(message.payload.data);
    }
    retained[message.topic] = message.payload;
    for (const watcher of watchers.splice(0)) {
      if (watcher.check()) watcher.resolve();
      else watchers.push(watcher);
    }
    if (started || !retained['bridge/info'] || !retained['bridge/groups'] || !retained['bridge/state']) return;
    started = true;
    assert.equal(retained['bridge/state'].state, 'online');
    if (action === 'create') {
      await request('group/add', { friendly_name: name });
      await request('options', { options: { advanced: { last_seen: 'ISO_8601' } } });
      await waitFor(() => retained['bridge/groups'].some(group => group.friendly_name === name)
        && retained['bridge/info'].config.advanced.last_seen === 'ISO_8601');
    } else {
      const groups = retained['bridge/groups'];
      const lastSeen = retained['bridge/info'].config.advanced.last_seen;
      assert.equal(groups.some(group => group.friendly_name === name), action === 'verify');
      assert.equal(lastSeen, action === 'verify' ? 'ISO_8601' : 'disable');
    }
    // Read the coordinator's persisted recovery identity without logging either value.
    const backup = JSON.parse(fs.readFileSync('/app/data/coordinator_backup.json', 'utf8'));
    assert.ok(backup.network_key.key && backup.pan_id);
    const identity = crypto.createHash('sha256').update(JSON.stringify({ key: backup.network_key.key, pan: backup.pan_id })).digest('hex');
    console.log(JSON.stringify({ identity }));
    clearTimeout(deadline);
    socket.close();
  } catch (error) {
    console.error('Zigbee2MQTT canary failed; check frontend state and the private coordinator backup.');
    process.exit(1);
  }
};
socket.onerror = () => { console.error('Frontend WebSocket failed'); process.exit(1); };
