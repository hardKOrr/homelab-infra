#!/usr/bin/env python3
"""Read or rewrite the absolute folder settings of a sabnzbd.ini (Migrate hook).

  migrate-paths.py list <sabnzbd.ini>                  print the folder values as JSON
  migrate-paths.py rewrite <sabnzbd.ini> <json map>    replace each by its mapped path

A folder setting is a `*_dir` key or `password_file`, or a category's `dir`; a relative
value is relative to SABnzbd's own folders and stays. Every other line is kept as is.
"""
import json
import re
import sys

LINE = re.compile(r"^(\s*)((?:\w+_dir)|password_file|dir)(\s*=\s*)(.*?)(\s*)$")


def unquote(v):
    return v[1:-1] if len(v) > 1 and v[0] == v[-1] and v[0] in "\"'" else v


def main():
    mode, path = sys.argv[1], sys.argv[2]
    moves = json.loads(sys.argv[3]) if mode == "rewrite" else {}
    out, found = [], set()
    with open(path, encoding="utf-8", newline="") as f:
        for raw in f.read().splitlines(keepends=True):
            body = raw.rstrip("\r\n")
            end = raw[len(body):]
            m = LINE.match(body)
            if m and unquote(m.group(4)).startswith("/"):
                old = unquote(m.group(4))
                found.add(old)
                new = moves.get(old, old)
                if new != old:
                    body = m.group(1) + m.group(2) + m.group(3) + new + m.group(5)
            out.append(body + end)
    if mode == "list":
        print(json.dumps(sorted(found)))
    else:
        with open(path, "w", encoding="utf-8", newline="") as f:
            f.write("".join(out))


main()
