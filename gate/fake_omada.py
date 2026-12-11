#!/usr/bin/env python3
"""A fake `ssh -tt` to a TP-Link Omada standalone switch, for gate/test-network-omada.py.

Passed as omada.py's --ssh. It checks the host key like OpenSSH (see fake_routeros.py) and then
runs an interactive CLI on stdin/stdout: prompts, echo, `enable`, `configure`, contexts
(`interface <type> N/N/N`, `interface vlan N`, `vlan N`), the commands omada.py sends, and
`show running-config` / `show startup-config`. State is the JSON file in FAKE_OMADA_STATE:

  host_key, running / startup (hostname, ntp, vlans, mgmt, gateway, ports), log (every
  command with its connection number), cut_after_change (every login after a change times
  out), unreachable (every login times out, as an adopted switch does for the runner's key),
  inform (the controller URL set by `controller inform-url`), pager (show output stops at "Press any key to continue").

A command the real switch rejects in the issue's notes (`... allowed vlan 1 remove`) fails
with "Invalid parameter".
"""

import json
import os
import re
import sys

PORTS = [f"two-gigabitEthernet 1/0/{n}" for n in range(1, 9)] + \
        [f"ten-gigabitEthernet 1/0/{n}" for n in (9, 10)]


def factory():
    return {"hostname": "TL-SG2210XMP-M2", "ntp": None, "vlans": [1], "gateway": None,
            "mgmt": {"vlan": 1, "address": "192.0.2.13", "mask": "255.255.255.0"},
            "ports": {p: {"member": {"1": "untagged"}, "pvid": 1, "poe": True} for p in PORTS}}


def render(cfg):
    out = ["#", f'hostname "{cfg["hostname"]}"']
    if cfg["ntp"]:
        n = cfg["ntp"]
        out.append(f"system-time ntp {n['timezone']} {' '.join(n['servers'])} {n['interval']}")
    out.append("#")
    out += [f"vlan {v}" for v in cfg["vlans"] if v != 1]
    m = cfg["mgmt"]
    out += ["#", f"interface vlan {m['vlan']}",
            f" ip address {m['address']} {m['mask']}"]
    for name, p in cfg["ports"].items():
        lines = []
        for vlan, kind in sorted(p["member"].items(), key=lambda kv: int(kv[0])):
            if (vlan, kind) != ("1", "untagged"):
                lines.append(f" switchport general allowed vlan {vlan} {kind}")
        if "1" not in p["member"]:
            lines.append(" no switchport general allowed vlan 1")
        if p["pvid"] != 1:
            lines.append(f" switchport pvid {p['pvid']}")
        if not p["poe"]:
            lines.append(" power inline supply disable")
        if lines:
            out += ["#", f"interface {name}"] + lines
    out.append("#")
    if cfg["gateway"]:
        out.append(f"ip route 0.0.0.0 0.0.0.0 {cfg['gateway']}")
    out += ["#", "end"]
    return out


def save(path, state):
    with open(path, "w") as handle:
        json.dump(state, handle)


def main():
    argv = sys.argv[1:]
    state_file = os.environ["FAKE_OMADA_STATE"]
    with open(state_file) as handle:
        state = json.load(handle)
    options = dict(argv[i + 1].split("=", 1) for i, a in enumerate(argv) if a == "-o")
    if "-tt" not in argv:
        print("the CLI runs no command from the ssh command line; use -tt", file=sys.stderr)
        return 255
    material = open(argv[argv.index("-i") + 1], newline="").read()
    if "\r" in material or not material.endswith("\n"):
        print("Load key: error in libcrypto", file=sys.stderr)
        return 255
    state["connections"] = state.get("connections", 0) + 1
    conn = state["connections"]
    if state.get("unreachable") or (state.get("cut_after_change") and state.get("changed")):
        save(state_file, state)
        print("ssh: connect to host: Connection timed out", file=sys.stderr)
        return 255
    known = options["UserKnownHostsFile"]
    alias = options["HostKeyAlias"]
    lines = open(known).read().splitlines() if os.path.exists(known) else []
    recorded = [ln.split(" ", 1)[1] for ln in lines if ln.split(" ", 1)[0] == alias]
    if recorded and state["host_key"] not in recorded:
        print("@@@ WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED! @@@\n"
              "Host key verification failed.")
        return 255
    if not recorded:
        if options.get("StrictHostKeyChecking") == "yes":
            print("Host key verification failed.")
            return 255
        with open(known, "a") as handle:
            handle.write(f"{alias} {state['host_key']}\n")

    run = state["running"]
    level, ctx, privileged = "user", None, False

    def prompt():
        host = run["hostname"].split()[0]
        if level == "user":
            return f"{host}> "
        if ctx:
            return f"{host}(config-{ctx[0]})# "
        return f"{host}(config)# " if level == "config" else f"{host}# "

    def say(text):
        sys.stdout.write(text)
        sys.stdout.flush()

    def readline():
        data = b""
        while True:
            ch = os.read(0, 1)
            if not ch:
                return None
            if ch in (b"\n", b"\r"):  # the real switch ends a command on CR
                return data.decode()
            data += ch

    say(prompt())
    while True:
        command = readline()
        if command is None:
            state["unclean_disconnects"] = state.get("unclean_disconnects", 0) + 1
            break
        command = command.strip()
        state["log"].append([conn, command])
        say(command + "\r\n")
        out = []
        error = False
        words = command.split()
        if not words:
            pass
        elif command == "enable" and level == "user":
            level = "priv"
        elif command == "terminal length 0":
            pass
        elif command == "configure" and level == "priv":
            level = "config"
        elif command == "end" and level == "config":
            level, ctx = "priv", None
        elif command == "exit" and ctx:
            ctx = None
        elif command == "exit" and level == "priv":
            level = "user"
        elif command == "exit" and level == "user":
            state["logouts"] = state.get("logouts", 0) + 1
            break
        elif command in ("show running-config", "show startup-config") and level != "user":
            out = render(run if "running" in command else state["startup"])
            if state.get("pager") and len(out) > 5:
                say("\r\n".join(out[:5]) + "\r\nPress any key to continue (Q to quit)")
                os.read(0, 1)
                say("\r" + " " * 40 + "\r")
                out = out[5:]
        elif command == "show controller" and level == "priv":
            out = ["Cloud-Based Controller Management : Disabled",
                   "Inform URL/IP Address : " + state.get("inform", "")]
        elif command == "copy running-config startup-config" and level == "priv":
            state["startup"] = json.loads(json.dumps(run))
            state["saved"] = state.get("saved", 0) + 1
            out = ["Saving user config...", "OK!"]
        elif level == "config" and not ctx:
            if words[0] == "interface" and words[1:3] == ["vlan"]:
                ctx = ("if", f"vlan {words[3]}")
            elif words[0] == "interface" and len(words) == 3 and " ".join(words[1:]) in PORTS:
                ctx = ("if", " ".join(words[1:]))
            elif words[0] == "vlan" and len(words) == 2 and words[1].isdigit():
                if int(words[1]) not in run["vlans"]:
                    run["vlans"].append(int(words[1]))
                    state["changed"] = True
                ctx = ("vlan", words[1])
            elif words[0] == "hostname":
                run["hostname"] = command.split(None, 1)[1].strip('"')
                state["changed"] = True
            elif words[:2] == ["system-time", "ntp"] and len(words) >= 5:
                run["ntp"] = {"timezone": words[2], "servers": words[3:-1],
                              "interval": int(words[-1])}
                state["changed"] = True
            elif command == "controller discover":
                state["discovery"] = True
            elif words[:2] == ["controller", "inform-url"] and len(words) == 3:
                state["inform"] = words[2] + "?dPort=29810&mPort=0&omadacId=fakecontrollerid"
            elif words[:3] == ["ip", "route", "0.0.0.0"] and len(words) == 5:
                run["gateway"] = words[4]
                state["changed"] = True
            else:
                error = True
        elif level == "config" and ctx and ctx[0] == "if":
            kind = ctx[1]
            if kind.startswith("vlan"):
                match = re.match(r"ip address (\S+) (\S+)$", command)
                if match:
                    run["mgmt"] = {"vlan": int(kind.split()[1]), "address": match[1],
                                   "mask": match[2]}
                    state["changed"] = True
                else:
                    error = True
            else:
                port = run["ports"][kind]
                match = re.match(r"switchport general allowed vlan (\d+) (tagged|untagged)$",
                                 command)
                if match:
                    if int(match[1]) not in run["vlans"]:
                        error = True
                    else:
                        port["member"][match[1]] = match[2]
                elif re.match(r"no switchport general allowed vlan (\d+)$", command):
                    port["member"].pop(words[-1], None)
                elif re.match(r"switchport pvid (\d+)$", command):
                    port["pvid"] = int(words[-1])
                elif command in ("power inline supply enable", "power inline supply disable"):
                    port["poe"] = words[-1] == "enable"
                else:
                    error = True
                state["changed"] = state.get("changed") or not error
        elif level == "config" and ctx and ctx[0] == "vlan":
            error = True
        else:
            error = True
        if error:
            out = ["                      ^", "Error: Invalid parameter."]
        if out:
            say("\r\n".join(out) + "\r\n")
        say(prompt())
    save(state_file, state)
    return 0


if __name__ == "__main__":
    sys.exit(main())
