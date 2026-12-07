#!/usr/bin/env python3
"""Run database-client.sh against shims that reproduce Redis error replies and a stalled sync: load fails and the target is promoted again.

The static assertions are in gate/proofs/redis/test-redis-kubernetes-config.py.

Guards against: database-client.sh misreading Redis error replies or hanging on a stalled server.
"""

from pathlib import Path
import subprocess

from jinja2 import Environment, StrictUndefined
import yaml
from ansible.parsing.dataloader import DataLoader
from ansible.template import Templar

import sys
sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents
                            if (p / "repo_root.py").is_file())))  # noqa: E402
from repo_root import ROOT as ROOT  # noqa: E402
ROLE = ROOT / "ansible/roles/redis"


def read(path):
    return (ROOT / path).read_text(encoding="utf-8")


def load(path):
    return yaml.safe_load(read(path))



# ── Error replies fail the script: redis-cli exits 0 on them unless -e is passed ───────
import os, tempfile
with tempfile.TemporaryDirectory(prefix="redis-client-") as tmp:
    bin_dir = Path(tmp)
    # A fake server: answers ok, except the command named in FAIL_ON, which gets an error
    # reply. Like the real client it exits non-zero on that reply only when given -e.
    (bin_dir / "redis-cli").write_text(
        '#!/bin/sh\nflag=0; for a in "$@"; do [ "$a" = -e ] && flag=1; done\n'
        'case " $* " in *" $FAIL_ON "*) echo "(error) ERR injected"; [ "$flag" = 1 ] && exit 1; exit 0 ;; esac\n'
        'case " $* " in *" DBSIZE "*) echo 3 ;; *" ping "*) echo PONG ;; *" ACL LIST "*) echo "user default on nopass"; echo "user old on nopass" ;; '
        '*" ACL USERS "*) echo default ;; *" INFO "*) echo master_link_status:up ;; esac\nexit 0\n')
    (bin_dir / "redis-server").write_text("#!/bin/sh\nexec sleep 30\n")
    (bin_dir / "redis-check-rdb").write_text("#!/bin/sh\nexit 0\n")
    (bin_dir / "hostname").write_text("#!/bin/sh\necho 10.42.0.9\n")
    for tool in bin_dir.iterdir():
        tool.chmod(0o755)
    point = bin_dir / "redis.rdb"
    point.write_text("rdb")
    (bin_dir / "redis.acl").write_text("user default on nopass\nuser app on nopass ~* +@all\n")
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "DB_ENGINE": "redis",
           "DB_HOST": "cache", "DB_PORT": "6379", "DB_USER": "default", "DB_PASSWORD": "x"}
    script = str(ROOT / "ansible/tasks/database/scripts/database-client.sh")

    def run(action, fail_on, *args):
        return subprocess.run(["sh", script, action, *args], env={**env, "FAIL_ON": fail_on},
                              capture_output=True, text=True, timeout=120)

    assert run("server-load", "NONE", str(point)).returncode == 0
    for command in ("REPLICAOF NO ONE", "SETUSER", "DELUSER", "SAVE"):
        result = run("server-load", command, str(point))
        assert result.returncode != 0 and "complete" not in result.stdout, (command, result)
    # A full sync that never finishes must leave the target promoted again, not replicating.
    (bin_dir / "calls").write_text("")
    cli_text = (bin_dir / "redis-cli").read_text()
    (bin_dir / "redis-cli").write_text(cli_text.replace(
        "case \" $* \" in *\" $FAIL_ON \"*)",
        "echo \"$*\" >> " + str(bin_dir / "calls") + "\ncase \" $* \" in *\" INFO \"*) [ -n \"$STALL\" ] && echo master_link_status:down && exit 0 ;; esac\n"
        "case \" $* \" in *\" $FAIL_ON \"*)", 1))
    stalled = subprocess.run(["sh", script, "server-load", str(point)],
                             env={**env, "FAIL_ON": "NONE", "STALL": "1", "SYNC_WAIT": "2"},
                             capture_output=True, text=True, timeout=300)
    assert stalled.returncode != 0
    calls = (bin_dir / "calls").read_text().splitlines()
    assert any("REPLICAOF 10.42.0.9 6390" in c for c in calls)
    assert calls[-1].endswith("REPLICAOF NO ONE"), calls[-3:]
    assert run("server-dump", "ACL LIST", str(bin_dir / "out.rdb")).returncode != 0
    assert run("server-inspect", "NONE").stdout.strip() == "3 keys, 1 ACL users"
    # A bad DBSIZE reply must not be reported as a count.
    assert run("server-inspect", "DBSIZE").returncode != 0

print('redis-kubernetes behavior checks passed')
