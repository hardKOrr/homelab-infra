#!/usr/bin/env python3
"""Uptime Kuma's sign-in heartbeat pushes are dropped before frames are accumulated.

Failure: on a lab Kuma with a long history the accumulate step took 25-32s, the session
passed the server's ping timeout, and the next call got "Session ID unknown" (400), failing
every Deploy's wiring and check-wiring. Only monitorList, notificationList and
acknowledgements are read by callers, so the heartbeat pushes are filtered out.
"""
import re
import sys
from pathlib import Path

import yaml

sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents
                            if (p / "repo_root.py").is_file())))
from repo_root import ROOT  # noqa: E402

tasks = yaml.safe_load((ROOT / "ansible/tasks/kuma/poll-once.yml").read_text())
expr = next(t for t in tasks if t["name"] == "Kuma poll | Split the batch into frames")[
    "ansible.builtin.set_fact"]["kuma_batch"]
pattern = re.search(r"reject\('match', '([^']+)'\)", expr).group(1)

for dropped in ('42["heartbeatList",1,[]]', '42["importantHeartbeatList",1,[]]',
                '42["uptime",1,24,1]', '42["avgPing",1,3]', '42["heartbeat",{}]'):
    assert re.match(pattern, dropped), dropped
for kept in ('42["monitorList",{}]', '42["notificationList",[]]', '430[{"ok":true}]',
             '43[{"ok":true}]', '2', '1', '40{"sid":"x"}'):
    assert not re.match(pattern, kept), kept
print("ok")
