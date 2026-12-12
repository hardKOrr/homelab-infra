#!/usr/bin/env python3
"""Run the actual frontend canary with an in-memory WebSocket and backup fixture."""
import subprocess
import sys
from pathlib import Path
sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents
                          if (p / 'repo_root.py').is_file())))
from repo_root import ROOT

script = ROOT / 'ansible/roles/zigbee2mqtt/files/drill-canary.js'
harness = r'''
const vm = require('vm'), fs = require('fs');
const [source, action, fault] = process.argv.slice(1);
const assert = require('assert/strict');
const retained = {
 'bridge/groups': action === 'verify' && fault !== 'missing-group' ? [{friendly_name:'drill-proof'}] : [],
 'bridge/info': { config: { advanced: { last_seen: action === 'verify' && fault !== 'missing-setting' ? 'ISO_8601' : 'disable' } } },
 'bridge/state': {state: fault === 'offline' ? 'offline' : 'online'}
};
let output;
class WebSocket {
 constructor() { setImmediate(() => { for (const topic of Object.keys(retained)) this.emit(topic, retained[topic]); }); }
 emit(topic, payload) { this.onmessage({data:JSON.stringify({topic, payload})}); }
 send(raw) {
  const {topic, payload} = JSON.parse(raw);
  if (topic.endsWith('group/add')) retained['bridge/groups'] = [{friendly_name:payload.friendly_name}];
  if (topic.endsWith('options')) retained['bridge/info'].config.advanced.last_seen = payload.options.advanced.last_seen;
  setImmediate(() => {
   this.emit(topic.replace('/request/', '/response/'), {transaction:payload.transaction,status:'ok',data:{}});
   this.emit('bridge/groups',retained['bridge/groups']); this.emit('bridge/info',retained['bridge/info']);
  });
 }
 close() { assert.ok(output.identity); assert.equal(retained['bridge/groups'].length, action === 'fresh' ? 0 : 1); }
}
const backup = {network_key:{key:fault === 'changed-key' ? 'another-private-key' : 'private-key'},pan_id: fault === 'changed-pan' ? 'abcd' : '1234'};
vm.runInNewContext(fs.readFileSync(source,'utf8'), {
 require: name => name === 'fs' ? {readFileSync:() => JSON.stringify(backup)} : require(name),
 process:{argv:['node',action,'proof'],exit:code => process.exit(code)},
 globalThis:{WebSocket},setTimeout,clearTimeout,
 console:{log:line => {output=JSON.parse(line);console.log(line)},error:()=>{}}
});
'''
def run(action, fault=''):
    return subprocess.run(['node', '-e', harness, str(script), action, fault],
                          capture_output=True, text=True, timeout=10)
reference = run('create')
assert reference.returncode == 0, reference.stderr
for action in ('fresh', 'verify'):
    result = run(action)
    assert result.returncode == 0, result.stderr
    assert result.stdout == reference.stdout
for fault in ('missing-group', 'missing-setting', 'offline'):
    assert run('verify', fault).returncode != 0, fault
for fault in ('changed-pan', 'changed-key'):
    assert run('verify', fault).stdout != reference.stdout
print('Zigbee2MQTT recovery: create, fresh, verify, lost canaries, offline radio and changed network key/PAN PASS')
