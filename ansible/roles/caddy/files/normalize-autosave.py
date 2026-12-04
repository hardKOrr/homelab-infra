#!/usr/bin/env python3
"""Keep Caddy's autosaved config and reconcile managed listeners."""

import argparse
import json
import os
from pathlib import Path
import stat
import tempfile


# Exact output of adapting the package's /etc/caddy/Caddyfile. Matching the
# entire config preserves all customized routes, including servers with no admin key.
PACKAGED_CONFIG = {
    "apps": {
        "http": {
            "servers": {
                "srv0": {
                    "listen": [":80"],
                    "routes": [{
                        "handle": [
                            {"handler": "vars", "root": "/usr/share/caddy"},
                            {"handler": "file_server", "hide": ["/etc/caddy/Caddyfile"]},
                        ],
                    }],
                },
            },
        },
    },
}


parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("autosave", type=Path)
parser.add_argument("listener")
parser.add_argument("--check", action="store_true")
base_options = parser.add_mutually_exclusive_group()
base_options.add_argument("--seed", type=Path, help="Replace the package's first-boot config")
base_options.add_argument("--edge-config", type=Path, help="Recover or reconcile srv0 from the base config")
args = parser.parse_args()

try:
    with args.autosave.open() as source:
        config = json.load(source)
        metadata = os.fstat(source.fileno())
except FileNotFoundError:
    print("unchanged")
else:
    admin = {"listen": args.listener}
    changed = config.get("admin") != admin
    if args.seed is not None and config == PACKAGED_CONFIG:
        config = json.loads(args.seed.read_text())
        changed = True
    if args.edge_config is not None:
        base = json.loads(args.edge_config.read_text())
        apps = config.setdefault("apps", {})
        servers = apps.setdefault("http", {}).setdefault("servers", {})
        desired_apps = base["apps"]
        desired = desired_apps["http"]["servers"]["srv0"]
        srv0 = servers.get("srv0")
        if srv0 is None:
            servers["srv0"] = desired
            # Keep the TLS policy path available for Deploy's later reconciliation.
            tls = apps.setdefault("tls", desired_apps["tls"])
            automation = tls.setdefault("automation", {})
            automation.setdefault("policies", desired_apps["tls"]["automation"]["policies"])
            changed = True
        elif srv0.get("listen") != desired["listen"]:
            srv0["listen"] = desired["listen"]
            changed = True
    if not changed:
        print("unchanged")
    else:
        if not args.check:
            config["admin"] = admin
            with tempfile.NamedTemporaryFile(
                mode="w", dir=args.autosave.parent, delete=False
            ) as output:
                temp_path = Path(output.name)
                try:
                    os.fchown(output.fileno(), metadata.st_uid, metadata.st_gid)
                    os.fchmod(output.fileno(), stat.S_IMODE(metadata.st_mode) & 0o660)
                    json.dump(config, output)
                    output.flush()
                    os.fsync(output.fileno())
                    os.replace(temp_path, args.autosave)
                finally:
                    temp_path.unlink(missing_ok=True)
        print("changed")
