#!/usr/bin/env python3
"""Read or rewrite the share and download directories of an slskd.yml (Migrate hook).

  migrate-paths.py list <slskd.yml>                    print the directories as JSON
  migrate-paths.py rewrite <slskd.yml> <json map>      replace each by its mapped path

The directories are `directories.downloads`, `directories.incomplete` and each entry of
`shares.directories`; a share may carry a leading `!` (excluded) or `[alias]`, which stay.
Every other line, comment and key order is kept as is.
"""
import json
import re
import sys

KEY = re.compile(r"^(\s*)([\w-]+)\s*:(\s*)(.*?)(\s+#.*)?$")
ITEM = re.compile(r"^(\s*)-(\s+)(.*?)(\s+#.*)?$")
SHARE = re.compile(r"^(['\"]?)(!?)(\[[^\]]*\])?(/[^'\"]*)\1$")


def split_share(value):
    """Return (quote, prefix, path) of a directory value, or None when it names no path."""
    m = SHARE.match(value)
    return (m.group(1), (m.group(2) or "") + (m.group(3) or ""), m.group(4)) if m else None


def main():
    mode, path = sys.argv[1], sys.argv[2]
    moves = json.loads(sys.argv[3]) if mode == "rewrite" else {}
    stack, out, found = [], [], set()
    with open(path, encoding="utf-8", newline="") as f:
        lines = f.read().splitlines(keepends=True)
    for raw in lines:
        body = raw.rstrip("\r\n")
        end = raw[len(body):]
        if not body.strip() or body.lstrip().startswith("#"):
            out.append(raw)
            continue
        item, key = ITEM.match(body), KEY.match(body)
        indent = len((item or key).group(1)) if (item or key) else 0
        while stack and stack[-1][0] >= indent and not (item and stack[-1][0] == indent):
            stack.pop()
        parents = [k.lower() for _, k in stack]
        value, rebuild = None, None
        if key and not item:
            if key.group(4) == "":
                stack.append((indent, key.group(2)))
            elif parents == ["directories"] and key.group(2).lower() in ("downloads", "incomplete"):
                value = key.group(4)
                rebuild = lambda v, k=key: k.group(1) + k.group(2) + ":" + k.group(3) + v + (k.group(5) or "")
        elif item and parents == ["shares", "directories"]:
            value = item.group(3)
            rebuild = lambda v, i=item: i.group(1) + "-" + i.group(2) + v + (i.group(4) or "")
        parts = split_share(value) if value is not None else None
        if parts:
            quote, prefix, old = parts
            found.add(old)
            new = moves.get(old, old)
            if new != old:
                body = rebuild(quote + prefix + new + quote)
        out.append(body + end)
    if mode == "list":
        print(json.dumps(sorted(found)))
    else:
        with open(path, "w", encoding="utf-8", newline="") as f:
            f.write("".join(out))


main()
