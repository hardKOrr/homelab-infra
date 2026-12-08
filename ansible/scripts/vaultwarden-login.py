#!/usr/bin/env python3
"""Read or write config/vaultwarden.yml, the vaulted automation login for direct runs.

    vaultwarden-login.py read <file> [edge-output]
        print shell exports for BW_CLIENTID, BW_CLIENTSECRET and BW_PASSWORD,
        and write the stored edge copy to edge-output when requested and present
    vaultwarden-login.py write <file>
        store those three variables as inline Ansible Vault values, plus the edge
        copy taken from the file named by HOMELABINFRA_VAULT_FILE when set

The file is what lets lab-run.sh unlock Vaultwarden without Rundeck: an operator or agent
supplies only the Ansible Vault password, and the existing Vaultwarden preflight does the
rest. Vaultwarden stays the canonical store for every other secret.

The file also keeps an edge copy: the platform items of the Vaultwarden contract (Proxmox,
runner, reverse proxy, DNS, ...), without any application's credentials. Caddy serves
BW_SERVER, so Caddy's own deploy and removal cannot depend on reaching it; lab-run.sh uses
this copy for those runs only, and only when Vaultwarden does not answer. Every write takes
it fresh from a verified Vaultwarden session, so Vaultwarden stays the source of truth.

The Ansible Vault password comes from, in order:

  1. LAB_VAULT_PASSWORD — a job runner's secure option, passed through the environment;
  2. Ansible's own sources: ANSIBLE_VAULT_IDENTITY_LIST (`label@prompt`, or
     `label@<file or executable>`) and ANSIBLE_VAULT_PASSWORD_FILE;
  3. a prompt on the controlling terminal, when there is one.

`read` prints only the login export lines. `write` prints `unchanged` or `written`.
A rotation keeps the previous
file under config/.backups/, like every other config write.
"""

import json
import os
import shlex
import sys
import tempfile
import time

import yaml

FIELDS = (("bw_clientid", "BW_CLIENTID"),
          ("bw_clientsecret", "BW_CLIENTSECRET"),
          ("bw_password", "BW_PASSWORD"))
EDGE_FIELD = "edge_vault"
# Contract groups holding per-application and per-device credentials; the edge copy
# leaves them out.
APP_GROUPS = ("apps", "media", "network-devices")
BACKUPS_KEPT = 20
HEADER = """\
# Vaultwarden automation login for direct lab-run.sh operation. Written by the
# Vaultwarden Login File job (playbooks/maintenance/vaultwarden-login-file.yml);
# each value is encrypted with the operator's Ansible Vault password.
"""


class LoginError(Exception):
    pass


def vault_secrets() -> list:
    # ansible.parsing.vault rather than ansible.cli: the CLI package refuses to import
    # unless stdout is blocking, and lab-run captures this script's stdout.
    from ansible import constants as C
    from ansible.errors import AnsibleError
    from ansible.parsing.dataloader import DataLoader
    from ansible.parsing.vault import PromptVaultSecret, VaultSecret, get_file_vault_secret

    password = os.environ.get("LAB_VAULT_PASSWORD", "")
    if password:
        return [("default", VaultSecret(password.encode()))]

    sources = []
    for identity in C.DEFAULT_VAULT_IDENTITY_LIST or []:
        label, _, source = identity.rpartition("@")
        sources.append((label or C.DEFAULT_VAULT_IDENTITY, source))
    if C.DEFAULT_VAULT_PASSWORD_FILE:
        sources.append((C.DEFAULT_VAULT_IDENTITY, C.DEFAULT_VAULT_PASSWORD_FILE))
    if not sources:
        try:
            with open("/dev/tty"):
                sources.append((C.DEFAULT_VAULT_IDENTITY, "prompt"))
        except OSError:
            raise LoginError(
                "no Ansible Vault password source. Set ANSIBLE_VAULT_PASSWORD_FILE or "
                "ANSIBLE_VAULT_IDENTITY_LIST=lab@prompt, or run from a terminal.") from None

    secrets = []
    loader = DataLoader()
    for label, source in sources:
        if source in ("prompt", "prompt_ask_vault_pass"):
            secret = PromptVaultSecret(vault_id=label, prompt_formats=["Vault password: "])
        else:
            secret = get_file_vault_secret(filename=source, vault_id=label, loader=loader)
        try:
            secret.load()
        except AnsibleError as error:
            raise LoginError(f"Ansible Vault password source {label}: {error}") from None
        secrets.append((label, secret))
    return secrets


class _VaultLoader(yaml.SafeLoader):
    pass


_VaultLoader.add_constructor("!vault", lambda loader, node: ("vault", loader.construct_scalar(node)))


def load(path: str, secrets: list) -> dict:
    from ansible.parsing.vault import VaultLib

    try:
        with open(path, encoding="utf-8") as handle:
            document = yaml.load(handle, Loader=_VaultLoader) or {}
    except (OSError, yaml.YAMLError) as error:
        raise LoginError(f"cannot read {path}: {error}") from None
    if not isinstance(document, dict):
        raise LoginError(f"{path} must be a mapping")
    vault = VaultLib(secrets)
    values = {}
    for key, _ in FIELDS:
        value = document.get(key)
        if not (isinstance(value, tuple) and value[0] == "vault"):
            raise LoginError(f"{path}: {key} must be an inline !vault value")
        try:
            values[key] = vault.decrypt(value[1].encode()).decode()
        except Exception:  # noqa: BLE001 — several Ansible error types; none may echo data
            raise LoginError(f"{path}: {key} could not be decrypted with the supplied "
                             "Ansible Vault password") from None
        if not values[key]:
            raise LoginError(f"{path}: {key} is empty")
    key = EDGE_FIELD
    value = document.get(key)
    if value is not None:
        if not (isinstance(value, tuple) and value[0] == "vault"):
            raise LoginError(f"{path}: {key} must be an inline !vault value")
        try:
            values[key] = vault.decrypt(value[1].encode()).decode()
        except Exception:  # noqa: BLE001
            raise LoginError(f"{path}: {key} could not be decrypted with the supplied "
                             "Ansible Vault password") from None
    return values


def edge_copy(contract_json: str) -> str:
    try:
        contract = json.loads(contract_json)
    except json.JSONDecodeError:
        raise LoginError("the runtime contract is not JSON") from None
    if not isinstance(contract, dict):
        raise LoginError("the runtime contract must be a mapping")
    edge = {key: value for key, value in contract.items() if key not in APP_GROUPS}
    for required in ("proxmox", "runner"):
        if not edge.get(required):
            raise LoginError(f"the Vaultwarden contract has no {required} item")
    return json.dumps(edge, sort_keys=True, separators=(",", ":"))


def read(path: str, edge_output: str = "") -> None:
    values = load(path, vault_secrets())
    if edge_output and values.get(EDGE_FIELD):
        try:
            descriptor = os.open(edge_output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                handle.write(values[EDGE_FIELD])
        except OSError as error:
            raise LoginError(f"cannot write the runtime edge copy: {error}") from None
    for key, env in FIELDS:
        print(f"export {env}={shlex.quote(values[key])}")


def backup(path: str) -> None:
    directory = os.path.join(os.path.dirname(path), ".backups")
    os.makedirs(directory, mode=0o700, exist_ok=True)
    name = os.path.basename(path)
    target = os.path.join(directory, f"{name}.{time.strftime('%Y%m%dT%H%M%S')}")
    with open(path, "rb") as source:
        data = source.read()
    descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "wb") as handle:
        handle.write(data)
    kept = sorted(entry for entry in os.listdir(directory) if entry.startswith(f"{name}."))
    for stale in kept[:-BACKUPS_KEPT]:
        os.unlink(os.path.join(directory, stale))


def write(path: str) -> None:
    from ansible.parsing.vault import VaultLib

    wanted = {key: os.environ.get(env, "") for key, env in FIELDS}
    missing = [env for key, env in FIELDS if not wanted[key]]
    if missing:
        raise LoginError("missing from the environment: " + ", ".join(missing))
    secrets = vault_secrets()
    contract_file = os.environ.get("HOMELABINFRA_VAULT_FILE", "")
    if contract_file:
        try:
            with open(contract_file, encoding="utf-8") as handle:
                wanted[EDGE_FIELD] = edge_copy(handle.read())
        except (OSError, UnicodeError) as error:
            raise LoginError(f"cannot read the runtime contract: {error}") from None

    # Reruns keep the existing file. One the current password cannot read is replaced:
    # the caller has just proved these inputs unlock Vaultwarden.
    # A write without a contract keeps the edge copy already stored.
    if os.path.exists(path):
        try:
            existing = load(path, secrets)
            if not contract_file and EDGE_FIELD in existing:
                wanted[EDGE_FIELD] = existing[EDGE_FIELD]
            if existing == wanted:
                print("unchanged")
                return
        except LoginError:
            pass
        backup(path)

    vault = VaultLib(secrets)
    secret = secrets[0][1]
    lines = [HEADER]
    for key in wanted:
        ciphertext = vault.encrypt(wanted[key], secret).decode()
        lines.append(f"{key}: !vault |\n")
        lines.extend(f"  {line}\n" for line in ciphertext.splitlines())

    descriptor, temporary = tempfile.mkstemp(prefix=".vaultwarden.", dir=os.path.dirname(path) or ".")
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write("".join(lines))
        os.replace(temporary, path)
    except BaseException:
        if os.path.exists(temporary):
            os.unlink(temporary)
        raise

    if load(path, secrets) != wanted:
        raise LoginError(f"{path} did not read back the values just written")
    print("written")


def main() -> int:
    args = sys.argv[1:]
    if not ((len(args) in (2, 3) and args[0] == "read")
            or (len(args) == 2 and args[0] == "write")):
        print("usage: vaultwarden-login.py read <file> [edge-output] | write <file>", file=sys.stderr)
        return 2
    try:
        (read if args[0] == "read" else write)(*args[1:])
    except LoginError as error:
        print(f"vaultwarden-login: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
