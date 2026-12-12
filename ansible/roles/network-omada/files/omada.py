#!/usr/bin/env python3
"""Check or apply a TP-Link Omada switch's declared configuration, standalone mode, over SSH.

Usage:
  omada.py plan  --state-dir DIR --runner-address IP < device.json
  omada.py apply --state-dir DIR --runner-address IP [--withhold-confirmation] < device.json
  omada.py reach|inform|controller-status --state-dir DIR [--inform-url URL] < device.json

`reach` only logs in (status reachable | unreachable); `inform` sets the controller's inform
URL on the switch; `controller-status` reads `show controller` for timeout diagnostics.
These are driven by omada_ctl.py, which adopts the switch to a controller.

device.json is {"name", "device": network_devices.<name>, "networks": networks:}.
Both modes log in as OMADA_USER with the private key in OMADA_SSH_KEY (neither is printed)
and print one JSON object: changes, refused, status, notes. Exit 0 on success, 3 when the
device or a change is refused, 2 on any other failure.

The switch's CLI runs no command given on the ssh command line, so every call is one
interactive `ssh -tt` session that is driven by prompt (omada_model has the commands). The
host key is pinned by the entry's ssh_host_key, else recorded on first contact in
<state-dir>/known_hosts under the alias hli-<name>; a different key stops the run before
it logs in.

apply, when something differs: refuse a change on the management path (omada_model.guard),
change the running configuration, log in again from the runner within confirm_seconds, read
the running configuration again, and only then `copy running-config startup-config`. If the
runner cannot log in again or the switch still differs, the startup configuration is left
unsaved, so a power cycle restores the last saved configuration. A device in `mode:
controller` is left alone.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import urlsplit

import omada_model as model

PROMPT = re.compile(r"(?:^|\n)[\w.\-]+(?:\(config[\w\-]*\))?[>#] ?$")
PAGER = re.compile(r"Press any key to continue|--More--", re.I)
ERROR = re.compile(r"Invalid parameter|^\s*Error|Unrecognized command|Incomplete command|"
                   r"Ambiguous command|Bad command|Too many parameters", re.I | re.M)
ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\r")


class Refused(Exception):
    pass


class DeviceError(Exception):
    pass


class Session:
    """One interactive CLI login over `ssh -tt`."""

    def __init__(self, *, ssh, host, port, user, key_file, known_hosts, alias, pinned,
                 secrets, timeout=30):
        self.host, self.secrets, self.timeout, self.log = host, secrets, timeout, []
        argv = [ssh, "-tt", "-p", str(port), "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
                "-o", "ControlMaster=no", "-o", "ControlPath=none", "-o", "LogLevel=ERROR",
                # The switch's SSH server is old: RSA keys and group14 only.
                "-o", "HostKeyAlgorithms=+ssh-rsa", "-o", "PubkeyAcceptedAlgorithms=+ssh-rsa",
                "-o", "KexAlgorithms=+diffie-hellman-group14-sha1",
                "-o", f"HostKeyAlias={alias}", "-o", f"UserKnownHostsFile={known_hosts}",
                "-o", "GlobalKnownHostsFile=/dev/null",
                "-o", "StrictHostKeyChecking=" + ("yes" if pinned else "accept-new"),
                "-i", key_file, "-o", "IdentitiesOnly=yes", f"{user}@{host}"]
        self.proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.STDOUT)
        self.buffer, self.lock = "", threading.Lock()
        threading.Thread(target=self._pump, daemon=True).start()
        try:
            if self.wait().rstrip().endswith(">"):
                self.send("enable")
            self.send("terminal length 0", check=False)
        except (DeviceError, Refused):
            self.proc.kill()
            self.proc.wait()
            raise

    def _pump(self):
        while True:
            chunk = os.read(self.proc.stdout.fileno(), 4096)
            if not chunk:
                return
            with self.lock:
                self.buffer += ANSI.sub("", chunk.decode("utf-8", "replace"))

    def scrub(self, text):
        for secret in self.secrets:
            if secret:
                text = text.replace(secret, "***")
        return text

    def wait(self, timeout=None) -> str:
        deadline = time.monotonic() + (timeout or self.timeout)
        while time.monotonic() < deadline:
            with self.lock:
                text = self.buffer
            if "Host key verification failed" in text or "IDENTIFICATION HAS CHANGED" in text:
                raise Refused(f"{self.host}: its SSH host key does not match the one pinned; "
                              "nothing was sent")
            if PROMPT.search(text) and not PAGER.search(text.rsplit("\n", 1)[-1]):
                with self.lock:
                    self.buffer = ""
                return text
            if PAGER.search(text.rsplit("\n", 1)[-1]):
                with self.lock:
                    self.buffer += "\n"
                self.proc.stdin.write(b" ")
                self.proc.stdin.flush()
            if self.proc.poll() is not None and not PROMPT.search(text):
                raise DeviceError(f"{self.host}: ssh ended: {self.scrub(text.strip())[-300:]}")
            time.sleep(0.05)
        raise DeviceError(f"{self.host}: no prompt within {timeout or self.timeout}s: "
                          f"{self.scrub(self.buffer.strip())[-300:]}")

    def send(self, command: str, check=True) -> str:
        self.proc.stdin.write(command.encode() + b"\r")  # the switch runs a command on CR only
        self.proc.stdin.flush()
        text = self.wait(120 if command.startswith("copy ") else None)
        lines = text.split("\n")
        body = "\n".join(lines[1:-1]) if lines and command in lines[0] else "\n".join(lines[:-1])
        self.log.append(command)
        if check and ERROR.search(body):
            raise DeviceError(f"{self.host}: the switch refused `{command}`: "
                              f"{self.scrub(body.strip())[-300:]}")
        return body

    def close(self):
        try:
            if self.proc.poll() is None:
                # EOF alone can leave a real switch's scarce CLI slots occupied.
                self.timeout = 5
                self.send("end", check=False)
                self.send("exit", check=False)  # privileged EXEC -> user EXEC
                self.proc.stdin.write(b"exit\r")  # user EXEC -> logout (no next prompt)
                self.proc.stdin.flush()
                self.proc.wait(timeout=5)
        except (OSError, DeviceError, subprocess.TimeoutExpired):
            pass  # A broken connection must not hide the operation's original failure.
        finally:
            try:
                self.proc.stdin.close()
            except OSError:
                pass
            if self.proc.poll() is None:
                self.proc.kill()
            self.proc.wait()


def private_write(path: str, text: str) -> None:
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as handle:
        handle.write(text)


def read_state(session: Session):
    running = session.send("show running-config")
    startup = session.send("show startup-config")
    return model.parse_config(running), model.parse_config(startup)


def confirm_reach(open_session, seconds: int):
    """A fresh login from the runner, retried until `seconds` pass; None when it never works."""
    deadline = time.monotonic() + seconds
    while True:
        try:
            return open_session()
        except DeviceError:
            if time.monotonic() >= deadline:
                return None
            time.sleep(min(3, max(0.0, deadline - time.monotonic())))


def apply(session, open_session, want, changes, opts, result) -> None:
    session.send("configure")
    result["status"] = "applying"
    try:
        for change in changes:
            if change["context"]:
                session.send(change["context"])
            for command in change["commands"]:
                session.send(command)
            if change["context"]:
                session.send("exit")
        session.send("end")
    except DeviceError as exc:
        raise DeviceError(f"{exc}. The change is in the running configuration only; the "
                          "startup configuration is unsaved, so a power cycle restores it") \
            from None
    session.close()
    result["notes"].append("changed the running configuration")
    if opts.withhold_confirmation:
        result["status"] = "confirmation withheld"
        result["notes"].append("the startup configuration was not saved; a power cycle "
                               "restores it")
        return
    finish(open_session, want, opts, result)


def finish(open_session, want, opts, result) -> None:
    """Confirm reach, check the running configuration, then save it."""
    again = confirm_reach(open_session, opts.confirm)
    if again is None:
        raise DeviceError(f"the runner did not reach {opts.host} within {opts.confirm}s of the "
                          "change; the startup configuration is unsaved, so a power cycle "
                          "restores the last saved configuration")
    try:
        running, _ = read_state(again)
        left = model.diff(want, running)
        if left:
            raise DeviceError("the switch still differs after the change, and the startup "
                              "configuration is unsaved: "
                              + "; ".join(c["describe"] for c in left))
        again.send("copy running-config startup-config")
        _, startup = read_state(again)
        if model.diff(want, startup):
            raise DeviceError("the startup configuration does not match after saving")
    finally:
        again.close()
    result["status"] = "applied"
    result["notes"].append("saved the running configuration to the startup configuration")


def run_device(opts, result: dict) -> dict:
    payload = json.load(sys.stdin)
    opts.name = payload["name"]
    device = payload["device"] or {}
    result.update({"device": opts.name, "mode": opts.mode, "changes": [], "refused": [],
                   "notes": [], "status": "unchanged"})
    if device.get("managed") is not True:
        raise Refused(f"network device {opts.name} is not managed (managed: true is not set); "
                      "nothing was read or changed")
    mode = device.get("mode", "standalone")
    if mode not in ("standalone", "controller"):
        raise Refused(f"network_devices.{opts.name}: mode must be standalone or controller")
    # Driven by omada_ctl.py, whatever the configured mode.
    probing = opts.mode in ("reach", "inform", "controller-status")
    if mode == "controller" and not probing:
        result["status"] = "controller"
        result["notes"].append("mode is controller: the Omada controller owns this switch; "
                               "nothing was read or changed")
        return result
    try:
        want = None if probing else model.compile_desired(device, payload.get("networks") or {})
    except model.ConfigError as exc:
        raise Refused(f"network_devices.{opts.name}: {exc}") from None
    opts.host = str(device["address"])
    opts.confirm = int(device.get("confirm_seconds", 30))
    key = os.environ.get("OMADA_SSH_KEY", "")
    if not key:
        raise DeviceError("OMADA_SSH_KEY is required")
    pinned = device.get("ssh_host_key")
    with tempfile.TemporaryDirectory(prefix="hli-omada-") as tmp:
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

        def open_session():
            return Session(ssh=opts.ssh, host=opts.host, port=int(device.get("ssh_port", 22)),
                           user=os.environ.get("OMADA_USER", "admin"), key_file=key_file,
                           known_hosts=known, alias=alias, pinned=bool(pinned), secrets=[key])

        if opts.mode == "reach":
            try:
                open_session().close()
                result["status"] = "reachable"
            except DeviceError as exc:
                result["status"], result["notes"] = "unreachable", [str(exc)]
            return result
        if opts.mode == "inform":
            # Firmware appends its own discovery query, and '?' invokes CLI help.
            host = urlsplit(opts.inform_url if "://" in opts.inform_url
                            else "//" + opts.inform_url).hostname
            if not host or not re.fullmatch(r"[A-Za-z0-9.-]+", host):
                raise Refused("controller inform URL needs an IPv4 address or hostname")
        session = open_session()
        try:
            if opts.mode == "controller-status":
                result["controller_output"] = session.send("show controller").strip()
                return result
            if opts.mode == "inform":
                # Point the switch at its controller; the controller then lists it as pending.
                session.send("configure")
                session.send(f"controller inform-url {host}")
                session.send("controller discover")
                session.send("end")
                result["status"] = "applied"
                return result
            running, startup = read_state(session)
            changes = model.diff(want, running)
            result["changes"] = [c["describe"] for c in changes]
            result["refused"] = model.guard(changes, want, running)
            unsaved = not changes and bool(model.diff(want, startup))
            if unsaved:
                result["notes"].append("the running configuration matches but the startup "
                                       "configuration does not: apply saves it")
                result["changes"] = ["startup configuration: unsaved changes"]
            if not changes and not unsaved:
                return result
            result["status"] = "differs"
            if result["refused"]:
                raise Refused("refusing: these changes alter the runner's path to "
                              f"{opts.host}: " + "; ".join(result["refused"]))
            if opts.mode != "apply":
                return result
            if unsaved and opts.withhold_confirmation:
                result["status"] = "confirmation withheld"
                result["notes"].append("the startup configuration was left unsaved")
            elif unsaved:
                session.close()
                finish(open_session, want, opts, result)
            else:
                apply(session, open_session, want, changes, opts, result)
        finally:
            session.close()
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("mode", choices=["plan", "apply", "reach", "inform", "controller-status"])
    parser.add_argument("--state-dir", required=True)
    parser.add_argument("--runner-address", default="")
    parser.add_argument("--withhold-confirmation", action="store_true")
    parser.add_argument("--inform-url", default="")
    parser.add_argument("--ssh", default="ssh")
    opts = parser.parse_args()
    result = {}
    try:
        run_device(opts, result)
        code = 0
    except (Refused, model.ConfigError) as exc:
        result["error"], code = str(exc), 3
    except (DeviceError, OSError, ValueError, KeyError) as exc:
        result["error"], code = f"{type(exc).__name__}: {exc}", 2
    print(json.dumps(result, indent=1, sort_keys=True))
    return code


if __name__ == "__main__":
    sys.exit(main())
