#!/usr/bin/env python3
"""Exercise bootstrap-rundeck.sh's config-directory intake without a Proxmox node.

Guards against: a supplied config value being overwritten, a supplied platform public key
that is not the runner's key going unnoticed until guests refuse the runner, a supplied config replacing a
runner config without FORCE_CONFIG=1, an apps/ file the directory does not supply being
dropped, an incomplete directory or an exposed seed file getting past preflight, and the
seed file's content being printed.
"""

import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

import yaml

import sys; from pathlib import Path
sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents
                            if (p / "repo_root.py").is_file())))
from repo_root import ROOT

REPO = ROOT
SCRIPT = REPO / "rundeck/bootstrap-rundeck.sh"
INTAKE = REPO / "rundeck/config-intake.py"
PYTHON = Path.home() / ".venvs/homelab-ansible/bin/python"
failures = []

PROXMOX = """---
# operator's own header
proxmox:
  api_host: "192.0.2.10"   # the operator's choice
  # pool comment
  storage: tank
  nodes:
    pve-a: "192.0.2.10"

# Named networks
networks:
  default:
    bridge: vmbr0
"""
INFRA = """domain: lab.example.com
vaultwarden:
  instance: vaultwarden
  owner_email: owner@example.com
"""


def check(label, condition, detail=""):
    if condition:
        print(f"  ok  {label}")
    else:
        failures.append(label)
        print(f"FAIL {label}" + (f"\n{detail}" if detail else ""))


def intake(*args):
    return subprocess.run([str(PYTHON), str(INTAKE), *args], capture_output=True, text=True)


def defaults():
    return ["--set", "proxmox.yml:proxmox.api_host=198.51.100.1",
            "--set", "proxmox.yml:proxmox.api_user=homelab-infra@pve",
            "--set", "proxmox.yml:proxmox.api_token_id=automation",
            "--set", "proxmox.yml:proxmox.nodes.pve-a=192.0.2.10",
            "--set", "proxmox.yml:proxmox.nodes.pve-b=192.0.2.11",
            "--set", "proxmox.yml:ansible.ssh_public_key=ssh-ed25519 AAAAfixture",
            "--set", "infrastructure.yml:domain=other.example.com"]


def supplied(root):
    source = root / "src"
    (source / "apps").mkdir(parents=True)
    (source / "proxmox.yml").write_text(PROXMOX)
    (source / "infrastructure.yml").write_text(INFRA)
    (source / "apps/grafana.yml").write_text("app:\n  port: 3000\n")
    return source


def test_supplied_config():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        source, dest = supplied(root), root / "config"
        result = intake("apply", "--source", str(source), "--dest", str(dest), *defaults())
        check("supplied config: intake succeeds", result.returncode == 0, result.stderr)
        proxmox = yaml.safe_load((dest / "proxmox.yml").read_text())
        check("supplied config: a value it sets is kept (api_host)",
              proxmox["proxmox"]["api_host"] == "192.0.2.10")
        check("supplied config: a supplied node list is not extended",
              proxmox["proxmox"]["nodes"] == {"pve-a": "192.0.2.10"})
        check("supplied config: keys it leaves out are added",
              proxmox["proxmox"]["api_user"] == "homelab-infra@pve"
              and proxmox["proxmox"]["api_token_id"] == "automation"
              and proxmox["ansible"]["ssh_public_key"] == "ssh-ed25519 AAAAfixture")
        text = (dest / "proxmox.yml").read_text()
        check("supplied config: the operator's comments survive",
              "# the operator's choice" in text and "# Named networks" in text)
        check("supplied config: infrastructure.yml is copied unchanged when complete",
              (dest / "infrastructure.yml").read_text() == INFRA)
        check("supplied config: apps/*.yml is copied",
              (dest / "apps/grafana.yml").read_text() == "app:\n  port: 3000\n")
        check("supplied config: the report names each added key",
              "added proxmox.api_user, proxmox.api_token_id, ansible" in result.stdout,
              result.stdout)


def test_existing_and_force():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        source, dest = supplied(root), root / "config"
        (dest / "apps").mkdir(parents=True)
        (dest / "proxmox.yml").write_text("proxmox: {api_host: runner}\n")
        (dest / "infrastructure.yml").write_text("domain: runner.example.com\n")
        (dest / "apps/grafana.yml").write_text("old\n")
        (dest / "apps/rundeck.yml").write_text("runner\n")
        result = intake("apply", "--source", str(source), "--dest", str(dest), *defaults())
        check("existing config without FORCE_CONFIG: nothing is written",
              result.returncode == 0
              and (dest / "proxmox.yml").read_text() == "proxmox: {api_host: runner}\n"
              and (dest / "apps/grafana.yml").read_text() == "old\n")
        check("existing config without FORCE_CONFIG: the report says it was kept",
              "kept the runner's config/ unchanged" in result.stdout, result.stdout)
        result = intake("apply", "--source", str(source), "--dest", str(dest), "--force",
                        *defaults())
        check("FORCE_CONFIG=1: the supplied files replace the runner's",
              result.returncode == 0
              and yaml.safe_load((dest / "proxmox.yml").read_text())["proxmox"]["api_host"]
              == "192.0.2.10"
              and (dest / "apps/grafana.yml").read_text() == "app:\n  port: 3000\n",
              result.stderr)
        check("FORCE_CONFIG=1: an apps file the directory does not supply is kept",
              (dest / "apps/rundeck.yml").read_text() == "runner\n")


def test_missing_key_is_added_and_get():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        source, dest = supplied(root), root / "config"
        (source / "infrastructure.yml").write_text("vaultwarden:\n  instance: vaultwarden\n")
        check("get: an absent key prints nothing",
              intake("get", str(source / "infrastructure.yml"), "domain").stdout.strip() == "")
        result = intake("apply", "--source", str(source), "--dest", str(dest), *defaults())
        infra = yaml.safe_load((dest / "infrastructure.yml").read_text())
        check("a prompted key the directory leaves out is written",
              result.returncode == 0 and infra["domain"] == "other.example.com", result.stderr)
        check("get: a present key prints its value",
              intake("get", str(dest / "infrastructure.yml"),
                     "vaultwarden.instance").stdout.strip() == "vaultwarden")


def test_platform_key():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        source, dest = supplied(root), root / "config"
        text = PROXMOX + "ansible:\n  ssh_public_key: ssh-ed25519 AAAAsaved old-runner\n"
        (source / "proxmox.yml").write_text(text)
        result = intake("apply", "--source", str(source), "--dest", str(dest), *defaults())
        check("a supplied ssh_public_key is kept over the runner's key",
              result.returncode == 0
              and yaml.safe_load((dest / "proxmox.yml").read_text())["ansible"]["ssh_public_key"]
              == "ssh-ed25519 AAAAsaved old-runner", result.stderr)
        result = intake("same-key", str(dest / "proxmox.yml"), "ssh-ed25519 AAAAfixture runner")
        check("a supplied key that is not the runner's key is refused and named",
              result.returncode == 1 and "ansible.ssh_public_key" in result.stderr, result.stderr)
        result = intake("same-key", str(dest / "proxmox.yml"),
                        "ssh-ed25519 AAAAsaved homelab-infra platform key")
        check("the runner's own key matches whatever its comment",
              result.returncode == 0, result.stderr)
        (dest / "proxmox.yml").write_text(PROXMOX)
        result = intake("same-key", str(dest / "proxmox.yml"), "ssh-ed25519 AAAAfixture")
        check("an absent ssh_public_key passes the check", result.returncode == 0, result.stderr)
    text = SCRIPT.read_text()
    check("the script compares the configured key with the runner's before Caddy",
          text.index('config-intake.py" same-key') < text.index("playbooks/apps/caddy.yml"))


def shell_function(name):
    text = SCRIPT.read_text()
    match = re.search(rf"^{name}\(\) \{{.*?^\}}", text, re.S | re.M)
    if not match:
        raise SystemExit(f"{name}() not found in {SCRIPT}")
    return match.group(0)


def preflight(config_dir):
    harness = "\n".join([
        "set -euo pipefail",
        "die() { printf 'DIE %s\\n' \"$*\"; exit 1; }",
        "info() { printf 'INFO %s\\n' \"$*\"; }",
        'LAB_CONFIG_DIR="${1:-}"',
        'SEED_FILE="${LAB_CONFIG_DIR:+$LAB_CONFIG_DIR/seed/secrets.json}"',
        shell_function("config_dir_preflight"),
        "config_dir_preflight",
        "echo PASSED",
    ])
    return subprocess.run(["bash", "-c", harness, "_", config_dir],
                          capture_output=True, text=True)


def test_preflight():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        result = preflight("")
        check("without a config directory: preflight passes silently",
              result.returncode == 0 and result.stdout.strip() == "PASSED", result.stdout)

        source = supplied(root)
        result = preflight(str(source))
        check("with a complete config directory: preflight passes",
              result.returncode == 0 and "PASSED" in result.stdout, result.stdout)

        (source / "infrastructure.yml").unlink()
        (source / "proxmox.yml").unlink()
        result = preflight(str(source))
        check("with missing files: preflight stops and names each one",
              result.returncode != 0
              and f"{source}/proxmox.yml" in result.stdout
              and f"{source}/infrastructure.yml" in result.stdout, result.stdout)

        source = supplied(root / "seeded")
        seed = source / "seed/secrets.json"
        seed.parent.mkdir()
        seed.write_text(json.dumps({"dns": {"api_key": "fixture-seed-value-Hq4"}}))
        seed.chmod(0o644)
        result = preflight(str(source))
        check("with a seed readable by others: preflight stops and names it",
              result.returncode != 0 and str(seed) in result.stdout, result.stdout)
        check("with a seed readable by others: its value is not printed",
              "fixture-seed-value-Hq4" not in result.stdout + result.stderr)
        seed.chmod(0o600)
        result = preflight(str(source))
        check("with a private seed: preflight passes",
              result.returncode == 0 and "PASSED" in result.stdout, result.stdout)


def test_script_rules():
    text = SCRIPT.read_text()
    keep = text.index('if ct_file_exists "$CONFIG_PROXMOX" && ct_file_exists "$CONFIG_INFRA"')
    branch = text.index('elif [ -n "$LAB_CONFIG_DIR" ]; then', keep)
    check("an existing runner config is checked before LAB_CONFIG_DIR is copied",
          keep < branch < text.index("intake_config_dir\n", branch))
    check("preflight runs before the runner is created",
          text.index("\nconfig_dir_preflight\n") < text.index('log "Create container $VMID"'))
    # The seed file is only tested, stat-ed, streamed over stdin or pushed; never read
    # into the script or echoed.
    allowed = re.compile(r'(\[ (-[ef]|-n) "\$SEED_FILE" \]|stat -L -c \'%a\' "\$SEED_FILE"'
                         r'|< "\$SEED_FILE"|push_file "\$SEED_FILE"|^SEED_FILE=)')
    risky = [line.strip() for line in text.splitlines()
             if "$SEED_FILE" in line and not allowed.search(line.strip())
             and not re.search(r'\b(die|info|warn)\b', line)]
    check("the seed file's content is never read into the script or printed", not risky,
          "\n".join(risky))
    # Since #1118, Import Seed Secrets imports a seed.json left in Vault mode instead.
    check("root cleanup after cutover leaves seed.json to Import Seed Secrets",
          '"$LAB_ETC/secrets.d/dns.env" "$LAB_SSH_KEY"; do' in text)


def main():
    if not PYTHON.exists():
        print(f"bootstrap config intake test: {PYTHON} is missing", file=sys.stderr)
        return 1
    test_supplied_config()
    test_existing_and_force()
    test_missing_key_is_added_and_get()
    test_preflight()
    test_platform_key()
    test_script_rules()
    if failures:
        print(f"bootstrap config intake test: {len(failures)} failure(s)")
        return 1
    print("bootstrap config intake test: all checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
