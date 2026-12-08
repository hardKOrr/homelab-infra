#!/usr/bin/env python3
"""Check or apply a MikroTik RouterOS 7 switch's declared configuration over SSH.

Usage:
  routeros.py plan  --state-dir DIR --runner-address IP < device.json
  routeros.py apply --state-dir DIR --runner-address IP [--withhold-confirmation] < device.json
  routeros.py bootstrap --host H --port P --user U [--identity FILE] --name NAME \
      --public-key-file FILE

device.json is {"name", "device": network_devices.<name>, "networks": networks:}.
plan and apply log in as ROUTEROS_USER (default homelab-infra) with the private key in
ROUTEROS_SSH_KEY; apply also needs ROUTEROS_BACKUP_PASSWORD. Neither value is printed.
They print one JSON object: changes, refused, status and notes. Exit 0 on success, 3 when
the device or a change is refused, 2 on any other failure.

The switch's SSH host key is pinned by the entry's ssh_host_key, else recorded on first
contact in <state-dir>/known_hosts under the alias hli-<name>; a different key stops the run
before it logs in. apply, when anything differs: refuse a change on the management path
(routeros_model.guard), save `/export show-sensitive` to <state-dir>/<name>/exports/ (mode
0600, never printed), save a password-protected binary backup on the switch, add scheduler
entry hli-rollback that loads that backup after rollback_seconds and removes itself, apply
the change in one command line, confirm the runner can log in again within
confirm_seconds, and only then remove the entry and the backup. Without that confirmation
the entry stays and the switch reloads its prior configuration (and reboots) by itself.

bootstrap adds user homelab-infra and imports the public key as homelab-infra@<name>. A key
of that name already on the switch stops the run before anything changes unless its `key`
material or SHA256 `fingerprint` shows it is the one given.
"""

from __future__ import annotations

import argparse
import base64
import datetime
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time

import routeros_model as model

SCHEDULER = "hli-rollback"
BACKUP_PREFIX = "hli-rollback-"
DONE = "HLI-DONE"
GUARD_TABLES = ("/ip address", "/interface vlan", "/interface bridge", "/interface bridge port",
                "/ip route", "/ip arp", "/interface bridge host", "/system scheduler")
SINGLETONS = {"/system identity", "/system clock", "/system ntp client"}


class Refused(Exception):
    pass


class DeviceError(Exception):
    pass


def quote(value) -> str:
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, (list, tuple)):
        value = ",".join(str(v) for v in value)
    text = str(value).replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$")
    return f'"{text}"'


def args_of(props: dict) -> str:
    return " ".join(f"{k}={quote(v)}" for k, v in props.items())


class Session:
    """One RouterOS login; every call is a separate `ssh` exec of one command line."""

    def __init__(self, *, ssh, host, port, user, key_file, known_hosts, alias, pinned,
                 secrets, timeout=60):
        self.ssh, self.host, self.port, self.user = ssh, host, port, user
        self.key_file, self.known_hosts, self.alias = key_file, known_hosts, alias
        self.pinned, self.secrets, self.timeout = pinned, secrets, timeout

    def scrub(self, text: str) -> str:
        for secret in self.secrets:
            if secret:
                text = text.replace(secret, "***")
        return text

    def argv(self, command: str) -> list[str]:
        argv = [self.ssh, "-T", "-p", str(self.port), "-o", "BatchMode=yes",
                "-o", "ConnectTimeout=10", "-o", "ControlMaster=no", "-o", "ControlPath=none",
                "-o", "LogLevel=ERROR"]
        if self.alias:
            argv += ["-o", f"HostKeyAlias={self.alias}"]
        if self.known_hosts:
            argv += ["-o", f"UserKnownHostsFile={self.known_hosts}",
                     "-o", "GlobalKnownHostsFile=/dev/null",
                     "-o", "StrictHostKeyChecking=" + ("yes" if self.pinned else "accept-new")]
        else:
            argv += ["-o", "StrictHostKeyChecking=accept-new"]
        if self.key_file:
            argv += ["-i", self.key_file, "-o", "IdentitiesOnly=yes"]
        return argv + [f"{self.user}@{self.host}", command]

    def run(self, commands: list[str], *, expect_done=True, timeout=None) -> str:
        line = "; ".join(commands + ([f':put "{DONE}"'] if expect_done else []))
        try:
            proc = subprocess.run(self.argv(line), capture_output=True, text=True,
                                  timeout=timeout or self.timeout, stdin=subprocess.DEVNULL)
        except subprocess.TimeoutExpired as exc:
            raise DeviceError(f"{self.host}: no answer within {exc.timeout}s") from None
        err = self.scrub(proc.stderr.strip())
        if "Host key verification failed" in err or "IDENTIFICATION HAS CHANGED" in err:
            raise Refused(f"{self.host}: its SSH host key does not match the one pinned for "
                          f"{self.alias} ({self.known_hosts}); nothing was sent")
        if proc.returncode != 0:
            raise DeviceError(f"{self.host}: ssh exited {proc.returncode}: {err[-400:]}")
        out = proc.stdout
        if expect_done and DONE not in out:
            raise DeviceError(f"{self.host}: RouterOS stopped before the end of the command "
                              f"line: {self.scrub(out.strip())[-600:]}")
        return out

    def read(self, paths: list[str]) -> dict:
        commands = []
        for i, path in enumerate(paths):
            verb = "get" if path in SINGLETONS else "print detail as-value"  # plain print omits e.g. bridge vlan tagged/untagged
            commands += [f':put "HLI-READ {i}"', f":put [:serialize to=json [{path} {verb}]]"]
        out = self.run(commands)
        found, current = {}, None
        for raw in out.splitlines():
            text = raw.strip()
            if text.startswith("HLI-READ "):
                current = int(text.split()[1])
                found[current] = []
            elif text == DONE:
                current = None
            elif current is not None and text:
                found[current].append(text)
        tables = {}
        for i, path in enumerate(paths):
            body = "".join(found.get(i, [])) or ("{}" if path in SINGLETONS else "[]")
            try:
                tables[path] = json.loads(body, parse_float=_number)
            except json.JSONDecodeError:
                raise DeviceError(f"{self.host}: {path} did not read as JSON: "
                                  f"{self.scrub(body)[:300]}") from None
        return tables


def _number(text: str):
    """RouterOS serializes integers as 10.000000; keep whole numbers whole."""
    value = float(text)
    return int(value) if value.is_integer() else value


def command_for(change: dict) -> str:
    path, action = change["path"], change["action"]
    if action == "add":
        return f"{path} add {args_of(change['props'])}"
    if action == "remove":
        return f"{path} remove {change['id']}"
    target = "" if change.get("id") is None else f" {change['id']}"
    return f"{path} set{target} {args_of(change['props'])}"


def plan(session: Session, sections: list[dict]) -> tuple[list[dict], dict]:
    paths = sorted({s["path"] for s in sections} | set(GUARD_TABLES))
    tables = session.read(paths)
    return model.ordered(model.diff(sections, tables)), tables


def private_write(path: str, text: str) -> None:
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as handle:
        handle.write(text)


def confirm_reach(session: Session, seconds: int) -> bool:
    deadline = time.monotonic() + seconds
    while True:
        try:
            if "HLI-REACH" in session.run([':put "HLI-REACH"'], timeout=20):
                return True
        except DeviceError:
            pass
        if time.monotonic() >= deadline:
            return False
        time.sleep(min(5, max(0.0, deadline - time.monotonic())))


def apply(session, sections, path, opts, result) -> None:
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    export = session.run(["/export show-sensitive"], expect_done=False)
    saved = os.path.join(opts.state_dir, opts.name, "exports", f"{stamp}.rsc")
    private_write(saved, export)
    result["export"] = saved
    password = opts.backup_password
    name = f"{BACKUP_PREFIX}{stamp}"
    session.run([f"/system backup save name={quote(name)} password={quote(password)} "
                 "dont-encrypt=no"])
    files = session.read(["/file"])["/file"]
    backup = next((f.get("name") for f in files
                   if str(f.get("name", "")).endswith(f"{name}.backup")), None)
    if not backup:
        raise DeviceError(f"the switch did not keep backup {name}.backup; nothing was changed")
    on_event = (f'/system scheduler remove [find where name="{SCHEDULER}"]; '
                f"/system backup load name={quote(backup)} password={quote(password)}")
    session.run([f"/system scheduler add name={quote(SCHEDULER)} interval={opts.rollback}s "
                 "policy=ftp,reboot,read,write,policy,test,password,sensitive "
                 f"on-event={quote(on_event)}"])
    if not any(s.get("name") == SCHEDULER
               for s in session.read(["/system scheduler"])["/system scheduler"]):
        raise DeviceError(f"scheduler entry {SCHEDULER} was not added; nothing was changed")
    result["rollback"] = {"backup": backup, "seconds": opts.rollback}
    result["status"] = "applying"
    try:
        session.run([command_for(c) for c in result["_changes"]])
    except DeviceError as exc:
        raise DeviceError(f"{exc}. Scheduler entry {SCHEDULER} loads {backup} "
                          f"within {opts.rollback}s") from None
    if opts.withhold_confirmation:
        result["status"] = "confirmation withheld"
        result["notes"].append(f"the switch loads {backup} and reboots within {opts.rollback}s")
        return
    if not confirm_reach(session, opts.confirm):
        raise DeviceError(f"the runner did not reach {opts.host} within {opts.confirm}s of the "
                          f"change; scheduler entry {SCHEDULER} loads {backup} within "
                          f"{opts.rollback}s of it")
    remaining = [s for s in session.read(["/system scheduler"])["/system scheduler"]
                 if s.get("name") == SCHEDULER]
    if not remaining:
        raise DeviceError(f"scheduler entry {SCHEDULER} already fired; the switch is loading "
                          f"{backup}")
    session.run([f'/system scheduler remove [find where name="{SCHEDULER}"]',
                 f'/file remove [find where name={quote(backup)}]'])
    result["status"] = "applied"
    after, _ = plan(session, sections)
    if after:
        raise DeviceError("the switch still differs after the change: "
                          + "; ".join(model.describe(c) for c in after))


def run_device(opts, result: dict) -> dict:
    payload = json.load(sys.stdin)
    opts.name = payload["name"]
    device = payload["device"] or {}
    result.update({"device": opts.name, "mode": opts.mode, "changes": [], "refused": [],
                   "notes": [], "status": "unchanged"})
    if device.get("managed") is not True:
        raise Refused(f"network device {opts.name} is not managed (managed: true is not set); "
                      "nothing was read or changed")
    try:
        sections = model.compile_sections(device, payload.get("networks") or {})
    except model.ConfigError as exc:
        raise Refused(f"network_devices.{opts.name}: {exc}") from None
    opts.host = str(device["address"])
    opts.rollback = int(device.get("rollback_seconds", 300))
    opts.confirm = int(device.get("confirm_seconds", max(30, opts.rollback // 2)))
    if opts.rollback < 60 or not 0 < opts.confirm < opts.rollback:
        raise Refused(f"network_devices.{opts.name}: rollback_seconds must be at least 60 and "
                      "confirm_seconds below it")
    key = os.environ.get("ROUTEROS_SSH_KEY", "")
    opts.backup_password = os.environ.get("ROUTEROS_BACKUP_PASSWORD", "")
    if not key or (opts.mode == "apply" and not opts.backup_password):
        raise DeviceError("ROUTEROS_SSH_KEY and, to apply, ROUTEROS_BACKUP_PASSWORD are required")
    pinned = device.get("ssh_host_key")
    with tempfile.TemporaryDirectory(prefix="hli-routeros-") as tmp:
        key_file = os.path.join(tmp, "id")
        # Vaultwarden hands hidden fields back with CRLF line endings; OpenSSH rejects them.
        private_write(key_file, key.replace("\r\n", "\n").replace("\r", "\n").strip() + "\n")
        alias = f"hli-{opts.name}"
        if pinned:
            known = os.path.join(tmp, "known_hosts")
            private_write(known, f"{alias} {pinned}\n")
        else:
            known = os.path.join(opts.state_dir, "known_hosts")
            os.makedirs(opts.state_dir, mode=0o700, exist_ok=True)
        session = Session(ssh=opts.ssh, host=opts.host, port=int(device.get("ssh_port", 22)),
                          user=os.environ.get("ROUTEROS_USER", "homelab-infra"),
                          key_file=key_file, known_hosts=known, alias=alias,
                          pinned=bool(pinned), secrets=[key, opts.backup_password])
        changes, tables = plan(session, sections)
        result["changes"] = [model.describe(c) for c in changes]
        path = model.management_path(opts.host, opts.runner_address, tables)
        result["notes"] += path["notes"]
        result["refused"] = model.guard(changes, path)
        if any(e.get("name") == SCHEDULER for e in tables.get("/system scheduler") or []):
            pending = (f"scheduler entry {SCHEDULER} from an earlier run is still on the switch "
                       "and will load that run's backup; wait for it, or remove it after "
                       "checking the switch")
            if opts.mode == "apply":
                raise Refused(pending)
            result["notes"].append(pending)
        if not changes:
            return result
        result["status"] = "differs"
        if result["refused"]:
            raise Refused("refusing: these changes alter the runner's path to "
                          f"{opts.host}: " + "; ".join(result["refused"]))
        if opts.mode == "apply":
            result["_changes"] = changes
            apply(session, sections, path, opts, result)
    return result


def key_fingerprint(body: str) -> str:
    """The OpenSSH SHA256 fingerprint of a public key's base64 body, without the prefix."""
    try:
        digest = hashlib.sha256(base64.b64decode(body)).digest()
    except ValueError:
        return ""
    return base64.b64encode(digest).decode().rstrip("=")


def same_key(stored: dict, body: str) -> bool | None:
    """Whether a /user ssh-keys entry holds the given key: True or False from its key
    material or SHA256 fingerprint, None when RouterOS shows neither. Type and bit length
    are never identity: two different RSA 4096 keys share both."""
    material = stored.get("key") or stored.get("public-key")
    if material:
        return body in str(material).split()
    fingerprint = str(stored.get("fingerprint") or "").removeprefix("SHA256:").rstrip("=")
    if fingerprint:
        return fingerprint == key_fingerprint(body)
    return None


def bootstrap(opts) -> dict:
    with open(opts.public_key_file, encoding="utf-8") as handle:
        parts = handle.read().split()
    if len(parts) < 2 or not parts[0].startswith(("ssh-", "ecdsa-")):
        raise Refused(f"{opts.public_key_file} is not an OpenSSH public key")
    owner = f"homelab-infra@{opts.name}"
    session = Session(ssh=opts.ssh, host=opts.host, port=opts.port, user=opts.user,
                      key_file=opts.identity, known_hosts=None, alias=None,
                      pinned=False, secrets=[])
    tables = session.read(["/user", "/user ssh-keys"])
    result = {"device": opts.name, "changes": [], "status": "unchanged"}
    named = [k for k in tables["/user ssh-keys"] if k.get("key-owner") == owner]
    matches = [same_key(k, parts[1]) for k in named]
    if False in matches:
        raise Refused(f"{opts.name} already holds a key named {owner} that differs from the "
                      "one given; nothing was changed. Remove that key on the device, or "
                      "give the public key it already trusts")
    if None in matches:
        raise Refused(f"{opts.name} already holds a key named {owner}, and RouterOS shows "
                      "neither its key nor its fingerprint, so it cannot be confirmed to be "
                      "the one given; nothing was changed. Remove that key on the device "
                      "and run again")
    user = next((u for u in tables["/user"] if u.get("name") == "homelab-infra"), None)
    if user is None:
        password = os.urandom(24).hex()  # never used: the account logs in with its key
        session.run([f'/user add name="homelab-infra" group=full password={quote(password)} '
                     f'comment="homelab-infra runner login for {opts.name}"'])
        result["changes"].append("added user homelab-infra (group full)")
    elif user.get("group") != "full" or model.norm(user.get("disabled")) == "yes":
        session.run(['/user set [find where name="homelab-infra"] group=full disabled=no'])
        result["changes"].append("set user homelab-infra to group full, enabled")
    keys = [k for k in tables["/user ssh-keys"] if k.get("user") == "homelab-infra"
            and k.get("key-owner") == owner]
    if not keys:
        with tempfile.TemporaryDirectory(prefix="hli-routeros-") as tmp:
            local = os.path.join(tmp, "hli-homelab-infra.pub")
            private_write(local, f"{parts[0]} {parts[1]} {owner}\n")
            scp = [opts.scp, "-P", str(opts.port), "-o", "BatchMode=yes",
                   "-o", "StrictHostKeyChecking=accept-new"]
            if opts.identity:
                scp += ["-i", opts.identity, "-o", "IdentitiesOnly=yes"]
            proc = subprocess.run(scp + [local, f"{opts.user}@{opts.host}:hli-homelab-infra.pub"],
                                  capture_output=True, text=True, stdin=subprocess.DEVNULL)
            if proc.returncode != 0:
                raise DeviceError(f"copying the public key failed: {proc.stderr.strip()[-400:]}")
        session.run(['/user ssh-keys import public-key-file="hli-homelab-infra.pub" '
                     'user="homelab-infra"'])
        result["changes"].append(f"imported the runner's public key ({owner})")
    if result["changes"]:
        result["status"] = "changed"
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("mode", choices=["plan", "apply", "bootstrap"])
    parser.add_argument("--state-dir")
    parser.add_argument("--runner-address", default="")
    parser.add_argument("--withhold-confirmation", action="store_true")
    parser.add_argument("--ssh", default="ssh")
    parser.add_argument("--scp", default="scp")
    parser.add_argument("--host")
    parser.add_argument("--port", type=int, default=22)
    parser.add_argument("--user", default="admin")
    parser.add_argument("--identity")
    parser.add_argument("--name")
    parser.add_argument("--public-key-file")
    opts = parser.parse_args()
    result = {}
    try:
        if opts.mode == "bootstrap":
            if not (opts.host and opts.name and opts.public_key_file):
                parser.error("bootstrap needs --host, --name and --public-key-file")
            result = bootstrap(opts)
        else:
            if not opts.state_dir:
                parser.error("plan and apply need --state-dir")
            run_device(opts, result)
        code = 0
    except (Refused, model.ConfigError) as exc:
        result["error"], code = str(exc), 3
    except (DeviceError, OSError, ValueError, KeyError) as exc:
        result["error"], code = f"{type(exc).__name__}: {exc}", 2
    result.pop("_changes", None)
    print(json.dumps(result, indent=1, sort_keys=True))
    return code


if __name__ == "__main__":
    sys.exit(main())
