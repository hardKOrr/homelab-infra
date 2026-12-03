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
source = parser.add_mutually_exclusive_group()
source.add_argument("--seed", type=Path, help="Replace the package's first-boot config")
source.add_argument("--edge-config", type=Path, help="Read desired srv0 listeners from the base config")
args = parser.parse_args()

try:
    with args.autosave.open() as source:
        config = json.load(source)
        metadata = os.fstat(source.fileno())
except FileNotFoundError:
    print("unchanged")
else:
    admin = {"listen": args.listener}
    replace_stock = args.seed is not None and config == PACKAGED_CONFIG
    srv0 = config.get("apps", {}).get("http", {}).get("servers", {}).get("srv0")
    listen = None
    if args.edge_config is not None and srv0 is not None:
        base = json.loads(args.edge_config.read_text())
        listen = base["apps"]["http"]["servers"]["srv0"]["listen"]
    replace_listeners = listen is not None and srv0.get("listen") != listen
    if config.get("admin") == admin and not replace_stock and not replace_listeners:
        print("unchanged")
    else:
        if not args.check:
            if replace_stock:
                config = json.loads(args.seed.read_text())
            if replace_listeners:
                srv0["listen"] = listen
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
