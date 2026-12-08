#!/usr/bin/env python3
"""A fake `ssh` to a RouterOS 7 switch, for gate/test-network-devices.py.

The suite passes this file as routeros.py's --ssh (and --scp). State lives in the JSON file
named by FAKE_ROUTEROS_STATE:

  host_key   the key the switch presents; checked against -o UserKnownHostsFile under
             -o HostKeyAlias the way OpenSSH does (accept-new records, yes refuses unknown)
  tables     {menu path: list of items with .id, or one property mapping}
  log        every statement run, in order, with the connection number
  cut_after_change  when true, every connection after a configuration change times out

It understands the statements routeros.py writes: `:put "x"`, `:put [:serialize to=json
[<menu> print detail as-value|get]]`, `/export show-sensitive`, `<menu> add|set|remove`, and
`/system backup save`. Anything else fails the way RouterOS reports a bad command.
"""

import json
import os
import re
import sys

ARG = re.compile(r'([A-Za-z0-9.-]+)=("(?:[^"\\]|\\.)*"|\S+)')
CONFIG_MENUS_EXCLUDED = ("/system scheduler", "/system backup", "/file")


def split_top(line, sep=";"):
    out, depth, quoted, cur, i = [], 0, False, "", 0
    while i < len(line):
        ch = line[i]
        if quoted:
            cur += ch
            if ch == "\\":
                cur += line[i + 1]
                i += 1
            elif ch == '"':
                quoted = False
        elif ch == '"':
            quoted, cur = True, cur + ch
        elif ch == "[":
            depth, cur = depth + 1, cur + ch
        elif ch == "]":
            depth, cur = depth - 1, cur + ch
        elif ch == sep and depth == 0:
            out.append(cur.strip())
            cur = ""
        else:
            cur += ch
        i += 1
    if cur.strip():
        out.append(cur.strip())
    return out


def unquote(value):
    if value.startswith('"') and value.endswith('"'):
        return re.sub(r"\\(.)", r"\1", value[1:-1])
    return value


def main():
    argv = sys.argv[1:]
    state_file = os.environ["FAKE_ROUTEROS_STATE"]
    with open(state_file) as handle:
        state = json.load(handle)
    if os.path.basename(sys.argv[0]).startswith("scp") or "-P" in argv:
        state.setdefault("uploads", []).append(open(argv[-2]).read())
        save(state_file, state)
        return 0
    options = dict(argv[i + 1].split("=", 1) for i, a in enumerate(argv) if a == "-o")
    command = argv[-1]
    if "-i" in argv:  # like OpenSSH: a key file with CR or no final newline does not load
        material = open(argv[argv.index("-i") + 1], newline="").read()
        if "\r" in material or not material.endswith("\n"):
            print(f'Load key "{argv[argv.index("-i") + 1]}": error in libcrypto', file=sys.stderr)
            return 255
    state["connections"] = state.get("connections", 0) + 1
    if state.get("cut_after_change") and state.get("changed"):
        save(state_file, state)
        print("ssh: connect to host: Connection timed out", file=sys.stderr)
        return 255
    known = options.get("UserKnownHostsFile")
    if known:
        alias = options.get("HostKeyAlias")
        lines = open(known).read().splitlines() if os.path.exists(known) else []
        recorded = [line.split(" ", 1)[1] for line in lines if line.split(" ", 1)[0] == alias]
        if recorded and state["host_key"] not in recorded:
            print("@@@ WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED! @@@\n"
                  "Host key verification failed.", file=sys.stderr)
            return 255
        if not recorded:
            if options.get("StrictHostKeyChecking") == "yes":
                print("Host key verification failed.", file=sys.stderr)
                return 255
            with open(known, "a") as handle:
                handle.write(f"{alias} {state['host_key']}\n")
    out = []
    for statement in split_top(command):
        state.setdefault("log", []).append([state["connections"], statement])
        if not run(state, statement, out):
            out.append(f"bad command name ({statement[:40]})")
            break
    save(state_file, state)
    print("\n".join(out))
    return 0


def save(path, state):
    with open(path, "w") as handle:
        json.dump(state, handle)


def find(items, selector):
    if selector.startswith("*"):
        return [i for i in items if i[".id"] == selector]
    match = re.match(r'\[find where (\S+)=("(?:[^"\\]|\\.)*"|\S+)\]', selector)
    key, value = match.group(1), unquote(match.group(2))
    return [i for i in items if str(i.get(key)) == value]


def run(state, statement, out):
    tables = state["tables"]
    if statement.startswith(":put "):
        rest = statement[5:]
        read = re.match(r"\[:serialize to=json \[(/.+?) (print detail as-value|get)\]\]$", rest)
        if read:
            text = json.dumps(tables.get(read.group(1), {} if read.group(2) == "get" else []))
            # RouterOS writes integers in a list as 10.000000
            out.append(re.sub(r'("vlan-ids": \[)(\d+)(\])', r"\1\2.000000\3", text))
        else:
            out.append(unquote(rest))
        return True
    if statement == "/export show-sensitive":
        out.append("# fake export\n" + json.dumps(tables))
        return True
    match = re.match(r"(/[a-z /-]+?) (add|set|remove|save|import)\b ?(.*)$", statement)
    if not match:
        return False
    path, verb, rest = match.groups()
    if path == "/system backup" and verb == "save":
        args = {k: unquote(v) for k, v in ARG.findall(rest)}
        tables.setdefault("/file", []).append({".id": "*f%d" % len(tables.get("/file", [])),
                                               "name": args["name"] + ".backup"})
        state["backup_password"] = args["password"]
        return True
    target = tables.setdefault(path, [])
    if not path.startswith(CONFIG_MENUS_EXCLUDED) and verb in ("add", "set", "remove"):
        state["changed"] = True
    if verb == "add":
        state["next_id"] = state.get("next_id", 100) + 1
        item = {".id": "*%X" % state["next_id"]}
        item.update({k: unquote(v) for k, v in ARG.findall(rest)})
        target.append(item)
    elif verb == "remove":
        for item in find(target, rest.strip()):
            target.remove(item)
    elif verb == "set":
        selector = ""
        if rest.startswith("*") or rest.startswith("[find"):
            selector = rest[:rest.index("]") + 1] if rest.startswith("[") else rest.split()[0]
            rest = rest[len(selector):]
        args = {k: unquote(v) for k, v in ARG.findall(rest)}
        items = [target] if isinstance(target, dict) else find(target, selector)
        for item in items:
            item.update(args)
    elif verb == "import":
        args = {k: unquote(v) for k, v in ARG.findall(rest)}
        key = state.get("uploads", [""])[-1].split()
        tables.setdefault("/user ssh-keys", []).append(
            {".id": "*K1", "user": args["user"], "key-owner": key[-1] if key else "",
             "key-type": key[0][4:] if key else "", "key": key[1] if len(key) > 1 else ""})
    return True


if __name__ == "__main__":
    sys.exit(main())
