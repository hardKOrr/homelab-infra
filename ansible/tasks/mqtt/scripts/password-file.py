#!/usr/bin/env python3
"""Broker guest helper, invoked by password-file.yml with a JSON request on stdin.

Only the broker image's mosquitto_passwd writes hashes. A directory lock covers both
membership inspection and mutation across simultaneous consumer Deploy/Remove jobs.
"""
import fcntl
import json
from pathlib import Path
import re
import subprocess
import sys


def reconcile(request):
    username = request['username']
    container = request['container']
    if not all(re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*', v) for v in (username, container)):
        raise ValueError('Invalid MQTT instance name')
    state = request['state']
    if state not in ('present', 'absent'):
        raise ValueError('Invalid MQTT login state')
    path = Path(request['path'])
    # A missing password file is a broken broker, never permission to replace its state.
    with open(path.parent / '.mqtt-logins.lock', 'a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        present = any(line.split(':', 1)[0] == username for line in path.read_text().splitlines())
        changed = present != (state == 'present')
        if changed:
            args = ['docker', 'exec', container, 'mosquitto_passwd']
            if state == 'present':
                password = request['password']
                if not password or '\n' in password or '\r' in password or '\x00' in password:
                    raise ValueError('Invalid MQTT password')
                args += ['-b', '/mosquitto/data/passwd', username, password]
            else:
                args += ['-D', '/mosquitto/data/passwd', username]
            subprocess.run(args, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        # Retry the reload even when no edit is needed after a previously interrupted run.
        subprocess.run(['docker', 'kill', '--signal=HUP', container], check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return {'changed': changed}


if __name__ == '__main__':
    print(json.dumps(reconcile(json.load(sys.stdin))))
