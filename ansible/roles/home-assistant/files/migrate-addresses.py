#!/usr/bin/env python3
"""Migrate hook helper: point Home Assistant's config entries at moved services.

Usage: migrate-addresses.py <storage-dir> '{"source address": {"host": ..., "port": ...}}'

Each key is a source `host` or `host:port`; each value is the homelab-infra instance's
address. In .storage/core.config_entries, a `host` field (with its `port` beside it) and
every URL that names a mapped address is rewritten; `host:port` wins over `host`. Entries
that name any other address are left byte-for-byte alone. Prints the number of rewritten
values.
"""
import json
import re
import sys
from pathlib import Path

URL = re.compile(r"(://(?:[^/@\s]*@)?)([^/:\s@\]]+|\[[^\]]+\])(?::(\d+))?")


def main():
    mapping = json.loads(sys.argv[2])
    path = Path(sys.argv[1]) / "core.config_entries"
    if not path.is_file():
        print(0)
        return
    doc = json.loads(path.read_text())
    count = 0

    def lookup(host, port):
        for key in ((f"{host}:{port}",) if port not in (None, "") else ()) + (host,):
            if key in mapping:
                return mapping[key]
        return None

    def new_port(target, port):
        return target["port"] if target.get("port") not in (None, "") else port

    def rewrite_string(text):
        nonlocal count

        def sub(m):
            nonlocal count
            target = lookup(m.group(2), m.group(3))
            if target is None:
                return m.group(0)
            count += 1
            port = new_port(target, m.group(3))
            return m.group(1) + target["host"] + (f":{port}" if port not in (None, "") else "")

        return URL.sub(sub, text)

    def walk(node):
        nonlocal count
        if isinstance(node, dict):
            host = node.get("host")
            if isinstance(host, str):
                target = lookup(host, node.get("port"))
                if target is not None:
                    node["host"] = target["host"]
                    if "port" in node:
                        node["port"] = type(node["port"])(new_port(target, node["port"]))
                    count += 1
            for key, value in node.items():
                if key == "host" and isinstance(value, str):
                    continue
                node[key] = walk(value)
            return node
        if isinstance(node, list):
            return [walk(item) for item in node]
        if isinstance(node, str) and "://" in node:
            return rewrite_string(node)
        return node

    doc = walk(doc)
    if count:
        path.write_text(json.dumps(doc, indent=2) + "\n")
    print(count)


main()
