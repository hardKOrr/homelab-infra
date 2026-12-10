#!/usr/bin/env bash
# bootstrap-rundeck.sh — stand up the whole homelab-infra runner from nothing.
#
# Run this ON a Proxmox node, as root. By default it builds the automation runner, Caddy
# and HTTPS Vaultwarden, enrolls Vaultwarden, cuts over to Vault mode and runs Bootstrap
# Platform — the whole baseline lab from one command, with no step needing a human.
#
#   ./bootstrap-rundeck.sh
#   CT_IP=10.20.4.10/20 CT_GW=10.20.0.1 ./bootstrap-rundeck.sh  # skip the prompts
#   LAB_DOMAIN=lab.example.com NONINTERACTIVE=1 ./bootstrap-rundeck.sh
#   # fully unattended, first run to finished lab:
#   LAB_DOMAIN=lab.example.com VAULTWARDEN_OWNER_EMAIL=owner@example.com \
#     CLOUDFLARE_API_TOKEN=... NONINTERACTIVE=1 ./bootstrap-rundeck.sh
#   DEPLOY_VAULTWARDEN=0 ./bootstrap-rundeck.sh  # runner-only recovery
#   LAB_CONFIG_DIR=/root/lab-config ./bootstrap-rundeck.sh  # build from a prepared config/
#   Optional outbound mail: LAB_MAIL_PROVIDER=none (default) or smtp.
#   smtp inputs: LAB_MAIL_HOST, LAB_MAIL_PORT=587, LAB_MAIL_ENCRYPTION=starttls,
#   LAB_MAIL_FROM_ADDRESS, LAB_MAIL_FROM_NAME=Homelab, LAB_MAIL_USERNAME (From default).
#   LAB_MAIL_PASSWORD: hidden prompt or root-private env file, never command arguments.
#   Synthetic owner identities do not require working mail. See README.md input guide.
#
# This is the first of the platform's two bootstrap layers:
#
#   1. THIS SCRIPT, on a PVE node — builds the runner and everything the UI needs to
#      exist: the LXC, Java, Rundeck, an ansible venv, the repo clone, the platform's
#      Proxmox credential, the authored config, Key Storage, the project and the jobs.
#      It invokes normal playbooks to deploy Caddy and then Vaultwarden in Seed mode.
#   2. ENROLLMENT/CUTOVER — Vaultwarden Enrollment registers the owner and automation
#      accounts with generated master passwords and stages the automation API key;
#      Vaultwarden Cutover imports and verifies every seed secret, those passwords included.
#   3. BOOTSTRAP PLATFORM — reconciles Caddy/Vaultwarden, runs each baseline the config
#      turns on (node networking, network devices, host firewall, OPNsense base rules),
#      then builds Ntfy, Authentik, Uptime Kuma, Prometheus + Grafana and PBS.
#
# Layers 2 and 3 are ordinary Rundeck jobs. This script runs them through the Rundeck API
# once Vaultwarden answers at its HTTPS name; otherwise run them from the UI, in order.
#
# What it produces:
#   - This node's apt switched from the enterprise repos to pve-no-subscription, and the
#     subscription dialog removed (NODE_REPOS=0 skips; NODE_REPOS_ONLY=1 does only this)
#   - Unprivileged Debian 13 LXC, tagged _+lab so the platform manages it like
#     any other guest it created — PBS backs it up, Lab Status reports it
#   - OpenJDK 21 + Rundeck 6.x, a random admin password, a non-expiring API token
#   - ansible-core 2.18 in a venv, with the collections pinned in ansible/requirements.yml
#   - A clone of this repo at /var/lib/rundeck/homelab-infra
#   - A dedicated homelab-infra@pve Proxmox user with a scoped role, and its API token —
#     captured in-process and written to Key Storage, never to a config file
#   - A dedicated ed25519 keypair the platform connects to its guests with
#   - config/proxmox.yml, config/infrastructure.yml and config/apps/rundeck.yml, authored
#     from what this node can discover plus a handful of prompts — or, with LAB_CONFIG_DIR,
#     copied from the operator's prepared config directory (see "Config directory" below)
#   - The Rundeck project, every job in rundeck/jobs/, and staged Key Storage
#
# Idempotent throughout: re-running converges an existing container, never rotates a
# password or token you already have, and never overwrites an answered prompt.
#
# Credentials are written inside the container to /root/.rundeck-bootstrap (0600) and
# summarised at the end. Re-runs read that file back rather than issuing new secrets.

# Private intake must remain quiet even when invoked with bash -x.
set +x
set -euo pipefail

# ── Tunables ───────────────────────────────────────────────────────────────────
# The runner's own identity is deliberately EMPTY here. It is asked in Preflight, with
# defaults read off this node, because it is the one address in the lab the platform
# cannot allocate for itself: every other guest gets an IP from allocate-ip.py, which does
# not exist until this container does. A constant here silently claims one lab's address
# in every lab, and the operator only finds out once the container is built. Setting any
# of these in the environment still skips its prompt, so the scripted path is unchanged.
#
# VMID IS NOT ONE OF THEM, and is not asked. Every guest this platform creates takes its
# VMID from its address — ansible/tasks/proxmox/ip-to-vmid-guest.yml, the `168<oct3><oct4>`
# rule — so a Proxmox id is a readable statement of where the guest lives, and finding a
# guest from an address (or the reverse) needs no lookup table. Asking for the runner's
# VMID separately, defaulted to `pvesh get /cluster/nextid`, held the one guest holding the
# platform's own control plane to a weaker standard than every guest it goes on to create:
# a fresh bootstrap landed the runner at 100 while the lab it was about to build addressed
# everything else by rule. It is derived from CT_IP below, by the same arithmetic, and
# gate/test-vmid-from-ip.sh fails if the two implementations ever disagree.
#
# Setting VMID in the environment still overrides, for a lab that has a reason. The
# override is reported against the derived value rather than accepted in silence.
VMID="${VMID:-}"
CT_HOSTNAME="${CT_HOSTNAME:-}"
CT_IP="${CT_IP:-}"
CT_GW="${CT_GW:-}"
# The runner must resolve before config/ exists. In a segmented lab, inherit
# no management-only resolver from the PVE host. CT_DNS overrides LAB_NET_DNS;
# otherwise use the runner gateway, which hosts DNS in the default setup.
CT_DNS="${CT_DNS:-}"
# Defaulted (vmbr0) in Preflight, after LAB_CONFIG_DIR's apps/rundeck.yml may supply it.
CT_BRIDGE="${CT_BRIDGE:-}"
# VLAN tag for the runner's own interface, and the tag written into the authored
# `networks.default`. 0 means untagged, which is every flat lab. A segmented lab puts the
# runner on the SHARED network — the one that reaches every estate — because the runner is
# lab-scoped: it drives Caddy, the vault, PBS and both estates' apps. See the network block
# this script authors for how the shared and per-estate networks are declared.
CT_VLAN="${CT_VLAN:-}"
# Sizing defaults apply only to creation. Existing guests are discovered below;
# an override on a rerun must match reality (bootstrap never resizes the runner).
CT_CORES="${CT_CORES:-}"
CT_MEMORY="${CT_MEMORY:-}"
CT_SWAP="${CT_SWAP:-}"
CT_DISK="${CT_DISK:-}"
# Left empty on purpose: resolved below from what this node can actually hold a container
# rootfs on. Hardcoding a pool name here would name one lab's storage in everyone's script.
CT_STORAGE="${CT_STORAGE:-}"

TEMPLATE_STORAGE="${TEMPLATE_STORAGE:-local}"
TEMPLATE="${TEMPLATE:-debian-13-standard_13.6-1_amd64.tar.zst}"

REPO_URL="${REPO_URL:-https://github.com/hardKOrr/homelab-infra}"
REPO_BRANCH="${REPO_BRANCH:-master}"

# The tags this container carries, in the platform's tag grammar (ansible/inventory/
# proxmox.yml has the whole contract):
#
#   _+lab      the exact ownership sentinel. configure-pbs.yml builds its vzdump vmid list
#              by filtering on it, and status.yml, guest-maintenance.yml and
#              check-native-updates.yml all reach the runner through the `lab_managed`
#              inventory group derived from it — so tagging this container is what puts the
#              host holding the platform's own config inside the platform's own backup and
#              reporting.
#   _-debian   the declared machine fact; the container is built from a Debian template.
#   _rundeck   the application tag: this guest hosts the Rundeck instance.
#
MANAGED_TAGS="${MANAGED_TAGS:-_+lab;_-debian;_rundeck}"

# Proxmox credential. The platform gets its own user and its own scoped role rather than
# borrowing root@pam: a real privilege reduction, and bootstrap is the only moment it is
# cheap to make. privsep 0 means the token carries the user's privileges rather than a
# further-restricted subset — the scoping lives in the role, where it is inspectable.
PVE_USER="${PVE_USER:-homelab-infra@pve}"
PVE_ROLE="${PVE_ROLE:-HomelabInfra}"
PVE_TOKEN_NAME="${PVE_TOKEN_NAME:-automation}"

# Node package repositories. A fresh Proxmox install points apt at the subscription-only
# enterprise repositories, which answer 401 without a subscription, so the node cannot
# update. NODE_REPOS=1 (default) switches THIS node to pve-no-subscription and removes the
# web UI's "No valid subscription" dialog; set 0 for a lab that holds a subscription.
# NODE_REPOS_ONLY=1 does just that step and exits — copy the script to each other node in
# the cluster and run it there, since the rest of this script only touches one node.
NODE_REPOS="${NODE_REPOS:-1}"
NODE_REPOS_ONLY="${NODE_REPOS_ONLY:-0}"
# A Proxmox token secret can be captured only at creation. It is never printed; re-runs
# keep the existing token unless deliberate rotation is requested.
ROTATE_PROXMOX_TOKEN="${ROTATE_PROXMOX_TOKEN:-0}"

# Deploy Caddy and the preliminary Vaultwarden LXC before this script returns. The script
# deliberately invokes Ansible rather than duplicating app provisioning in Bash:
# later inventory refreshes find the `vaultwarden` tag and the same playbook adopts
# and reconciles the guest. Set to 0 only for runner-only recovery/diagnostics.
DEPLOY_VAULTWARDEN="${DEPLOY_VAULTWARDEN:-1}"

# Root SSH access into the container. Default: whatever keys already authorise root on THIS
# Proxmox node — anyone who can run this script is already node root, so copying them grants no
# new privilege and guarantees the finished container is reachable. Point SSH_PUBKEY_FILE
# somewhere else, or set SSH_PUBKEY to a single literal key, to override.
SSH_PUBKEY_FILE="${SSH_PUBKEY_FILE:-/root/.ssh/authorized_keys}"
SSH_PUBKEY="${SSH_PUBKEY:-}"
# Optional recovery input for a rebuilt runner. The file is copied through pct push
# into a transient guest path, fingerprint-checked, and removed by the guest trap.
# Supplying it preserves the canonical platform identity instead of generating a new one.
PLATFORM_SSH_KEY_FILE="${PLATFORM_SSH_KEY_FILE:-}"

ANSIBLE_CORE_SPEC="${ANSIBLE_CORE_SPEC:-ansible-core==2.18.*}"
# A fresh rebuild normally takes the current package from the configured Rundeck
# repository. Recovery of a persisted Rundeck database/key store can instead pin the
# exact package version recorded in the handover file. An unavailable version fails
# before any restored state is trusted; it must not be papered over by rotating keys.
RUNDECK_PACKAGE_VERSION_PIN="${RUNDECK_PACKAGE_VERSION_PIN:-}"

REPO_DIR=/var/lib/rundeck/homelab-infra
VENV_DIR=/opt/homelab-ansible
CRED_FILE=/root/.rundeck-bootstrap
LAB_ETC=/etc/homelab-infra
# Temporary Seed input. It lives in the job-user-owned secrets.d/ so that cutover can
# delete it without sudo. Runners bootstrapped before that move keep the seed one level
# up, in a root-owned directory; that legacy path is still read, and cutover reports it
# when the job user cannot remove it.
LAB_SEED_ENV="$LAB_ETC/secrets.d/proxmox.env"
LAB_LEGACY_SEED_ENV="$LAB_ETC/secrets.env"
# The DNS provider's record-wiring credential, on the same bounded Seed footing: written
# here, sourced by lab-run.sh only while the vault-mode marker is absent, and imported
# into the canonical `homelab-infra/dns` item by the cutover.
LAB_DNS_ENV="$LAB_ETC/secrets.d/dns.env"
# Optional external relay password; same existing Seed/cutover contract as DNS.
LAB_MAIL_ENV="$LAB_ETC/secrets.d/mail.env"
# The platform's own SSH identity, generated in the container. Its public half goes into
# config/proxmox.yml (deployed to every guest this platform creates). Cutover moves the
# private half into Vaultwarden; lab-run materializes it only for one job session.
LAB_SSH_KEY=/var/lib/rundeck/.ssh/homelab-infra
# The comment stamped into that key's public half. It is the IDENTITY of the platform
# lane in an authorized_keys file: every line carrying it belongs to this platform and to
# no one else, so a re-run may withdraw the ones that are no longer current. Nothing keyed
# on the key material alone can do that - a rebuilt runner has different material.
PLATFORM_KEY_COMMENT='homelab-infra platform key'

RD_PORT="${RD_PORT:-4440}"
# Derived in Preflight, once CT_IP has been resolved from the environment or the prompt.
RD_HOST=""
RD_URL=""
RD_PROJECT="${RD_PROJECT:-homelab-infra}"
RD_API="${RD_API:-58}"

# A prepared config directory on THIS node: proxmox.yml, infrastructure.yml, optional
# apps/*.yml, and optional seed/secrets.json (mode 0600) of pre-generated secrets. Empty
# means the config is authored from prompts, as before. See "Config directory" below.
LAB_CONFIG_DIR="${LAB_CONFIG_DIR:-}"
LAB_CONFIG_DIR="${LAB_CONFIG_DIR%/}"
SEED_FILE="${LAB_CONFIG_DIR:+$LAB_CONFIG_DIR/seed/secrets.json}"
# The runner's copy, imported into Vaultwarden and deleted by Vaultwarden Cutover, or on a
# lab already in Vault mode by Import Seed Secrets.
LAB_SEED_JSON="$LAB_ETC/secrets.d/seed.json"

# Set NONINTERACTIVE=1 to take every default and fail rather than prompt for anything
# that has none. This is the scripted path; the interactive path stays humane.
NONINTERACTIVE="${NONINTERACTIVE:-0}"

# ── Helpers ────────────────────────────────────────────────────────────────────
log()  { printf '\n\033[1;36m==> %s\033[0m\n' "$*"; }
info() { printf '    %s\n' "$*"; }
warn() { printf '    \033[1;33mWARNING: %s\033[0m\n' "$*"; }
die()  { printf '\n\033[1;31mERROR: %s\033[0m\n' "$*" >&2; exit 1; }

in_ct() { pct exec "$VMID" -- "$@"; }

# runner_sizing <current-pct-config> <cores> <memory> <swap> <disk>
# Return effective resources, checking any requested overrides before convergence.
# pct's --current excludes pending changes that the guest has not adopted yet.
runner_sizing() {
  python3 - "$@" <<'PY'
from decimal import Decimal
import re
import sys

try:
    conf = dict(line.split(': ', 1) for line in sys.argv[1].splitlines() if ': ' in line)
    # No cores key means unrestricted CPUs, not the fresh runner's four cores.
    if 'cores' not in conf:
        raise ValueError('runner has unrestricted cores; cannot author a fixed cores declaration')
    rootfs = dict(item.split('=', 1) for item in conf['rootfs'].split(',')[1:] if '=' in item)
    size = re.fullmatch(r'([0-9]+(?:\.[0-9]+)?)([KMGT])', rootfs['size'])
    if not size:
        raise ValueError('rootfs size must be discoverable in K/M/G/T units')
    disk = Decimal(size[1]) * (Decimal(1024) ** ('KMGT'.index(size[2]) - 2))
    # PVE's effective memory/swap defaults are 512 MB when absent.
    actual = [conf['cores'], conf.get('memory', '512'), conf.get('swap', '512'), str(disk)]
    for name, requested, value in zip(('CT_CORES', 'CT_MEMORY', 'CT_SWAP', 'CT_DISK'), sys.argv[2:], actual):
        if requested and Decimal(requested) != Decimal(value):
            raise ValueError(f'{name} override differs from current guest sizing; bootstrap does not resize existing runners')
    print('\t'.join(actual))
except (KeyError, ValueError, ArithmeticError) as error:
    sys.exit(f'cannot describe runner sizing: {error}')
PY
}

# One temp root for everything this script stages, removed however we exit. Secrets pass
# through here on their way into the container and into Key Storage, so it is 0700 and it
# is cleaned on interrupt as well as on normal exit — a single trap, not one per stage.
TMPROOT="$(mktemp -d)"
chmod 0700 "$TMPROOT"
trap 'rm -rf "$TMPROOT"' EXIT INT TERM
newtmp() { mktemp -d "$TMPROOT/stage.XXXXXX"; }

# ct_file_exists <path> — true when the path exists inside the container.
ct_file_exists() { in_ct test -e "$1" >/dev/null 2>&1; }

# push_file <local> <container-path> <mode> — copy a file in, creating parent dirs.
push_file() {
  in_ct mkdir -p "$(dirname "$2")"
  pct push "$VMID" "$1" "$2" --perms "$3"
}

# ask <var-name> <prompt> [default] — resolve a value from the environment, then a
# prompt, then a default. Already-set environment variables are never re-asked, which is
# what keeps the scripted path non-interactive and re-runs free of re-answering.
ask() {
  local __var="$1" __prompt="$2" __default="${3:-}" __reply=""
  if [ -n "${!__var:-}" ]; then
    info "$__var = ${!__var} (from the environment)"
    return 0
  fi
  if [ "$NONINTERACTIVE" = "1" ] || [ ! -t 0 ]; then
    [ -n "$__default" ] || die "$__var has no default and cannot be prompted for (NONINTERACTIVE=1). Set $__var=..."
    printf -v "$__var" '%s' "$__default"
    info "$__var = $__default (default)"
    return 0
  fi
  if [ -n "$__default" ]; then
    read -r -p "    $__prompt [$__default]: " __reply || true
    __reply="${__reply:-$__default}"
  else
    while [ -z "$__reply" ]; do
      read -r -p "    $__prompt: " __reply || true
    done
  fi
  printf -v "$__var" '%s' "$__reply"
}

# net_addr <a.b.c.d/nn> — the NETWORK address of that CIDR. Masking only the last octet
# is wrong for every prefix shorter than /24: 10.20.4.10/20 is not 10.20.4.0/20,
# it is 10.20.0.0/20, and the difference is what config/infrastructure.yml records as
# the lab's guest network.
net_addr() {
  local __ip="${1%%/*}" __pfx="${1##*/}" __o1 __o2 __o3 __o4 __a __m __n
  IFS=. read -r __o1 __o2 __o3 __o4 <<<"$__ip"
  __a=$(( (__o1 << 24) + (__o2 << 16) + (__o3 << 8) + __o4 ))
  if [ "$__pfx" -eq 0 ] 2>/dev/null; then __m=0; else __m=$(( (0xFFFFFFFF << (32 - __pfx)) & 0xFFFFFFFF )); fi
  __n=$(( __a & __m ))
  printf '%d.%d.%d.%d/%d\n' \
    $(( (__n >> 24) & 255 )) $(( (__n >> 16) & 255 )) \
    $(( (__n >> 8) & 255 )) $(( __n & 255 )) "$__pfx"
}

# addr_int <a.b.c.d[/nn]> — the address as a 32-bit integer, so two addresses can be
# compared and subtracted. Validates as it goes: a typo here becomes an ip_offset that
# silently addresses the wrong band, which is the failure this arithmetic exists to catch.
addr_int() {
  local __ip="${1%%/*}" __o1 __o2 __o3 __o4 __octet
  IFS=. read -r __o1 __o2 __o3 __o4 <<<"$__ip"
  for __octet in "$__o1" "$__o2" "$__o3" "$__o4"; do
    case "$__octet" in
      ""|*[!0-9]*) die "'$1' is not an IPv4 address" ;;
    esac
    [ "$((10#$__octet))" -le 255 ] || die "'$1' has an octet out of range: $__octet"
  done
  printf '%d\n' $(( (10#$__o1 << 24) + (10#$__o2 << 16) + (10#$__o3 << 8) + 10#$__o4 ))
}

# net_host <a.b.c.d/nn> <offset> — the address `offset` places past the NETWORK ADDRESS
# of that CIDR. The same arithmetic ansible/scripts/allocate-ip.py performs for a
# pool-less network, so the prompt can show the address the answer actually produces.
net_host() {
  local __net __o1 __o2 __o3 __o4 __a
  __net="$(net_addr "$1")"
  IFS=. read -r __o1 __o2 __o3 __o4 <<<"${__net%%/*}"
  __a=$(( (__o1 << 24) + (__o2 << 16) + (__o3 << 8) + __o4 + $2 ))
  printf '%d.%d.%d.%d\n' \
    $(( (__a >> 24) & 255 )) $(( (__a >> 16) & 255 )) \
    $(( (__a >> 8) & 255 )) $(( __a & 255 ))
}

# vmid_from_ip <a.b.c.d[/nn]> — the platform's VMID rule, in Bash.
#
# THE SAME ARITHMETIC as ansible/tasks/proxmox/ip-to-vmid-guest.yml, which is the authority:
#
#     prefix = second octet, or the first when the second is 0
#     vmid   = prefix, then the third and fourth octets zero-padded to three digits
#
# so 10.20.4.10 -> 20004010 and 10.0.4.7 -> 10004007. Two implementations of one rule
# is a drift risk, which is why gate/test-vmid-from-ip.sh evaluates the Jinja expression out
# of that task file and this function over the same addresses and fails on any disagreement.
#
# 10#$octet forces base 10: an operator who writes 192.168.002.020 would otherwise hand the
# shell an invalid octal literal and abort the run with an arithmetic error.
vmid_from_ip() {
  local __ip="${1%%/*}" __o1 __o2 __o3 __o4 __prefix __octet
  IFS=. read -r __o1 __o2 __o3 __o4 <<<"$__ip"
  for __octet in "$__o1" "$__o2" "$__o3" "$__o4"; do
    case "$__octet" in
      ""|*[!0-9]*) die "cannot derive a VMID from '$1' — it is not an IPv4 address" ;;
    esac
    [ "$((10#$__octet))" -le 255 ] || die "cannot derive a VMID from '$1' — octet $__octet is out of range"
  done
  __prefix=$(( 10#$__o2 != 0 ? 10#$__o2 : 10#$__o1 ))
  [ "$__prefix" -gt 0 ] || die "cannot derive a VMID from '$1' — it has no non-zero network octet"
  printf '%d%03d%03d\n' "$__prefix" "$((10#$__o3))" "$((10#$__o4))"
}

# ask_secret <var-name> <prompt> — like ask, but never echoes either an environment
# value or an interactive reply. Secrets have no useful default: a non-interactive
# first bootstrap must supply them explicitly in the environment.
ask_secret() {
  local __var="$1" __prompt="$2" __reply=""
  if [ -n "${!__var:-}" ]; then
    info "$__var supplied by the environment"
    return 0
  fi
  if [ "$NONINTERACTIVE" = "1" ] || [ ! -t 0 ]; then
    die "$__var is required and cannot be prompted for. Supply it in the environment."
  fi
  while [ -z "$__reply" ]; do
    read -r -s -p "    $__prompt: " __reply || true
    printf '\n'
  done
  printf -v "$__var" '%s' "$__reply"
}

# ask_dns_credential — collect the DNS provider's RECORD-WIRING credential.
#
# This is NOT the ACME DNS-01 credential. Caddy proves domain ownership with
# reverse_proxy.dns_challenge (CLOUDFLARE_API_TOKEN above); the wiring step in every app
# deploy writes the A record itself through the provider's own API, and reads that
# credential from homelabinfra_infra.dns. The two were one value until 2026-08-15 and
# separating them was deliberate — see ansible/tasks/load-user-vars.yml.
#
# Declaring `dns.provider` without it is not a partially configured lab, it is a lab that
# fails on its FIRST deploy: tasks/wiring/opnsense.yml and tasks/wiring/pihole.yml assert
# dns.api_key, and a configured provider that cannot act is a failure by contract, not a
# no-op. So the credential is asked for at the same moment as the provider.
#
# Pi-hole and AdGuard authenticate with one value; OPNsense uses an API key/secret pair
# as HTTP basic-auth username and password.
ask_dns_credential() {
  case "$LAB_DNS" in
    opnsense)
      ask_secret LAB_DNS_API_KEY    "OPNsense API key (record wiring — not the ACME credential)"
      ask_secret LAB_DNS_API_SECRET "OPNsense API secret"
      ;;
    pihole)
      ask_secret LAB_DNS_API_KEY "Pi-hole web/app password"
      ;;
    adguard)
      ask_secret LAB_DNS_API_KEY "AdGuard Home API password"
      ;;
  esac
}

# Optional mail intake. Owner identities (including synthetic addresses) never imply
# a mail requirement. Only an explicitly selected smtp provider enables this path.
ask_mail_config() {
  ask LAB_MAIL_PROVIDER "Outbound mail (smtp | none)" "none"
  case "$LAB_MAIL_PROVIDER" in
    none) return 0 ;;
    smtp) ;;
    *) die "LAB_MAIL_PROVIDER must be smtp or none" ;;
  esac
  ask LAB_MAIL_HOST "SMTP relay hostname" ""
  ask LAB_MAIL_PORT "SMTP relay port" "587"
  [[ "$LAB_MAIL_PORT" =~ ^[0-9]{1,5}$ ]] && (( 10#$LAB_MAIL_PORT >= 1 && 10#$LAB_MAIL_PORT <= 65535 )) \
    || die "LAB_MAIL_PORT must be between 1 and 65535"
  ask LAB_MAIL_ENCRYPTION "SMTP encryption (starttls | tls | none)" "starttls"
  case "$LAB_MAIL_ENCRYPTION" in
    starttls|tls|none) ;;
    *) die "LAB_MAIL_ENCRYPTION must be starttls, tls or none" ;;
  esac
  ask LAB_MAIL_FROM_ADDRESS "Outbound From address" ""
  ask LAB_MAIL_FROM_NAME "Outbound display name" "Homelab"
  ask LAB_MAIL_USERNAME "SMTP AUTH username" "$LAB_MAIL_FROM_ADDRESS"
}

# JSON scalars are valid YAML and keep quotes/newlines in nonsecret input inert.
# Password is deliberately absent from this allowlist and from process arguments.
write_mail_config() {
  LAB_MAIL_PROVIDER="$LAB_MAIL_PROVIDER" LAB_MAIL_HOST="${LAB_MAIL_HOST:-}" \
  LAB_MAIL_PORT="${LAB_MAIL_PORT:-587}" LAB_MAIL_ENCRYPTION="${LAB_MAIL_ENCRYPTION:-starttls}" \
  LAB_MAIL_FROM_ADDRESS="${LAB_MAIL_FROM_ADDRESS:-}" LAB_MAIL_FROM_NAME="${LAB_MAIL_FROM_NAME:-}" \
  LAB_MAIL_USERNAME="${LAB_MAIL_USERNAME:-}" python3 - <<'PY'
import json, os
print("\nmail:")
print("  provider: " + json.dumps(os.environ["LAB_MAIL_PROVIDER"]))
if os.environ["LAB_MAIL_PROVIDER"] == "smtp":
    for field in ("host", "port", "encryption", "from_address", "from_name", "username"):
        value = os.environ["LAB_MAIL_" + field.upper()]
        print("  " + field + ": " + json.dumps(int(value) if field == "port" else value))
PY
}

stage_mail_credential() {
  # Read the authored answer, not a new environment override on a converged rerun.
  local provider stage
  provider="$(in_ct "$VENV_DIR/bin/python3" -c 'import sys,yaml; print(((yaml.safe_load(open(sys.argv[1])) or {}).get("mail") or {}).get("provider", "none"))' "$CONFIG_INFRA")"
  if [ "$provider" != "smtp" ] || ct_file_exists "$LAB_ETC/state/vault-mode"; then
    return 0
  fi
  if ct_file_exists "$LAB_MAIL_ENV"; then
    in_ct chown rundeck:rundeck "$LAB_MAIL_ENV"
    in_ct chmod 0600 "$LAB_MAIL_ENV"
    info "existing mail credential preserved"
    return 0
  fi
  ask_secret LAB_MAIL_PASSWORD "SMTP AUTH password (private Seed input)"
  stage="$(newtmp)"
  # lab-run reads literal single-line values without sourcing/evaluating them.
  # Reject line breaks without echoing the input. printf is a builtin, so the
  # password never becomes an external command argument.
  case "$LAB_MAIL_PASSWORD" in
    *$'\n'*|*$'\r'*) die "LAB_MAIL_PASSWORD must be a single-line value" ;;
  esac
  (umask 077; printf 'LAB_MAIL_PASSWORD=%s\n' "$LAB_MAIL_PASSWORD" > "$stage/mail.env")
  push_file "$stage/mail.env" "$LAB_MAIL_ENV" 0600
  in_ct chown rundeck:rundeck "$LAB_MAIL_ENV"
  info "staged private mail credential (0600 rundeck:rundeck)"
}

# ── Config directory ───────────────────────────────────────────────────────────
# LAB_CONFIG_DIR names the operator's prepared config/ on this node. A value it sets is
# kept; the bootstrap adds only what it leaves out and this node can discover or generate
# (rundeck/config-intake.py), and asks only for what remains. Its seed/secrets.json is
# installed on the runner for Vaultwarden Cutover and never copied into config/ or printed.

# config_dir_preflight — refuse an incomplete directory or an exposed seed before the
# runner exists. Unset LAB_CONFIG_DIR is the prompt path and passes.
config_dir_preflight() {
  [ -n "$LAB_CONFIG_DIR" ] || return 0
  [ -d "$LAB_CONFIG_DIR" ] || die "LAB_CONFIG_DIR=$LAB_CONFIG_DIR is not a directory"
  local file missing=()
  for file in proxmox.yml infrastructure.yml; do
    [ -f "$LAB_CONFIG_DIR/$file" ] || missing+=("$LAB_CONFIG_DIR/$file")
  done
  [ "${#missing[@]}" -eq 0 ] \
    || die "the config directory is missing ${missing[*]}; nothing has been created"
  if [ -e "$SEED_FILE" ]; then
    [ -f "$SEED_FILE" ] || die "$SEED_FILE is not a regular file; nothing has been created"
    local mode
    mode="$(stat -L -c '%a' "$SEED_FILE")"
    [ $(( 8#$mode & 8#077 )) -eq 0 ] \
      || die "$SEED_FILE is open to users other than its owner (mode $mode); run chmod 600 on it. Nothing has been created"
  fi
  info "config directory $LAB_CONFIG_DIR: proxmox.yml, infrastructure.yml$([ -e "$SEED_FILE" ] && printf ', seed/secrets.json')"
}

# config_dir_runner_defaults — the runner's own address and placement from the supplied
# apps/rundeck.yml, for each CT_* the environment leaves unset, so its prompt is skipped.
# Reading YAML here needs python3 with PyYAML on the node; without it the prompts stay.
config_dir_runner_defaults() {
  [ -n "$LAB_CONFIG_DIR" ] && [ -f "$LAB_CONFIG_DIR/apps/rundeck.yml" ] || return 0
  if ! python3 -c 'import yaml' >/dev/null 2>&1; then
    warn "this node has no python3 PyYAML to read $LAB_CONFIG_DIR/apps/rundeck.yml; the runner's address is asked instead"
    return 0
  fi
  local key value
  while IFS='=' read -r key value; do
    [ -n "$value" ] && [ -z "${!key:-}" ] || continue
    printf -v "$key" '%s' "$value"
    info "$key = $value (from apps/rundeck.yml)"
  done < <(python3 - "$LAB_CONFIG_DIR/apps/rundeck.yml" <<'PY'
import sys, yaml
data = yaml.safe_load(open(sys.argv[1])) or {}
guest = data.get("proxmox") if isinstance(data, dict) else None
guest = guest if isinstance(guest, dict) else {}
for key, var in (("hostname", "CT_HOSTNAME"), ("ip", "CT_IP"), ("gateway", "CT_GW"),
                 ("storage", "CT_STORAGE"), ("bridge", "CT_BRIDGE"), ("vlan", "CT_VLAN")):
    value = guest.get(key)
    if value is not None and "\n" not in str(value):
        print(f"{var}={value}")
PY
)
}

# pve_node_pairs — "<node> <address>" for every cluster member.
pve_node_pairs() {
  pvesh get /cluster/status --output-format json 2>/dev/null \
    | tr '{' '\n' \
    | sed -n 's/.*"ip":"\([^"]*\)".*"name":"\([^"]*\)".*/\2 \1/p'
}

# seed_has <key> — whether the seed file carries a non-empty <key> entry. The file goes
# through stdin to the runner's python; only the exit status comes back.
seed_has() {
  [ -n "$SEED_FILE" ] && [ -f "$SEED_FILE" ] || return 1
  in_ct "$VENV_DIR/bin/python3" -c 'import json, sys
try:
    data = json.load(sys.stdin)
except ValueError:
    sys.exit(1)
sys.exit(0 if isinstance(data, dict) and data.get(sys.argv[1]) else 1)' "$1" < "$SEED_FILE"
}

# intake_config_dir — copy LAB_CONFIG_DIR into the runner's config/ through
# rundeck/config-intake.py, asking only for the keys it leaves out that nothing discovers.
intake_config_dir() {
  local stage=/root/.homelab-config-intake file node addr args=() line
  in_ct rm -rf "$stage"
  in_ct install -d -m 0700 "$stage" "$stage/apps"
  push_file "$LAB_CONFIG_DIR/proxmox.yml" "$stage/proxmox.yml" 0600
  push_file "$LAB_CONFIG_DIR/infrastructure.yml" "$stage/infrastructure.yml" 0600
  for file in "$LAB_CONFIG_DIR"/apps/*.yml; do
    [ -f "$file" ] && push_file "$file" "$stage/apps/${file##*/}" 0600
  done
  intake() { in_ct "$VENV_DIR/bin/python3" "$REPO_DIR/rundeck/config-intake.py" "$@"; }

  if [ -z "$(intake get "$stage/infrastructure.yml" domain)" ]; then
    ask LAB_DOMAIN "Lab domain (apps are published as <app>.<domain>)" ""
    args+=(--set "infrastructure.yml:domain=$LAB_DOMAIN")
  fi
  if [ -z "$(intake get "$stage/infrastructure.yml" vaultwarden.owner_email)" ]; then
    ask VAULTWARDEN_OWNER_EMAIL "First Vaultwarden owner email" ""
    args+=(--set "infrastructure.yml:vaultwarden.owner_email=$VAULTWARDEN_OWNER_EMAIL")
  fi

  LAB_SSH_PUBKEY="$(in_ct cat "${LAB_SSH_KEY}.pub" 2>/dev/null || true)"
  [ -n "$LAB_SSH_PUBKEY" ] || die "the platform SSH key was not generated at ${LAB_SSH_KEY}.pub"
  args+=(--set "proxmox.yml:proxmox.api_host=$PVE_API_HOST"
         --set "proxmox.yml:proxmox.node=$PVE_NODE"
         --set "proxmox.yml:proxmox.api_user=$PVE_USER"
         --set "proxmox.yml:proxmox.api_token_id=$PVE_TOKEN_NAME"
         --set "proxmox.yml:proxmox.storage=$CT_STORAGE"
         --set "proxmox.yml:proxmox.lxc.ostemplate=${TEMPLATE_STORAGE}:vztmpl/${TEMPLATE}"
         --set "proxmox.yml:ansible.ssh_public_key=$LAB_SSH_PUBKEY")
  local nodes=0 report
  while read -r node addr; do
    [ -n "$node" ] || continue
    args+=(--set "proxmox.yml:proxmox.nodes.$node=$addr")
    nodes=$((nodes + 1))
  done < <(pve_node_pairs)
  [ "$nodes" -gt 0 ] || args+=(--set "proxmox.yml:proxmox.nodes.$PVE_NODE=$PVE_API_HOST")
  [ "${FORCE_CONFIG:-0}" != "1" ] || args+=(--force)

  report="$(intake apply --source "$stage" --dest "$REPO_DIR/config" "${args[@]}")" \
    || die "the config directory could not be taken into config/ (the reason is above)"
  while IFS= read -r line; do info "$line"; done <<<"$report"
  in_ct sh -c 'cd "$1" && chown rundeck:rundeck proxmox.yml infrastructure.yml && for f in "$2"/apps/*.yml; do [ -f "$f" ] && chown rundeck:rundeck "apps/${f##*/}"; done; true' \
    _ "$REPO_DIR/config" "$stage"
  in_ct rm -rf "$stage"
}

# ── Preflight ──────────────────────────────────────────────────────────────────
log "Preflight"
[ "$(id -u)" -eq 0 ] || die "must run as root on a Proxmox node"
command -v pct >/dev/null    || die "pct not found — run this on a Proxmox node, not inside a container"
command -v pveam >/dev/null  || die "pveam not found"
command -v pveum >/dev/null  || die "pveum not found"
config_dir_preflight
config_dir_runner_defaults
CT_BRIDGE="${CT_BRIDGE:-vmbr0}"
CT_VLAN="${CT_VLAN:-0}"

# ── Node package repositories ──────────────────────────────────────────────────
# Before anything else, so a fresh node can update at all. Idempotent: every change is
# conditional on the node still being in its stock state. Handles both the one-line
# `.list` files of PVE 8 (bookworm) and the deb822 `.sources` files of PVE 9 (trixie).
# repo_active <uri> <suite> <component> — true when an ENABLED apt entry serves
# <component> of <suite> from <uri>. A commented `.list` line, a deb822 stanza with
# `Enabled: no|false`, or an entry for another release (a bookworm line left behind on a
# node upgraded to trixie) does not count; a bare grep for the component accepts all three.
# A <uri> ending in `*` matches as a prefix (any Ceph release: .../debian/ceph-*).
repo_active() {
  python3 - "$1" "$2" "$3" <<'PY'
import glob, re, sys
uri, suite, component = sys.argv[1].rstrip("/"), sys.argv[2], sys.argv[3]
def uri_ok(candidate):
    candidate = candidate.rstrip("/")
    return candidate.startswith(uri[:-1]) if uri.endswith("*") else candidate == uri
for path in ["/etc/apt/sources.list"] + glob.glob("/etc/apt/sources.list.d/*.list"):
    try:
        lines = open(path, encoding="utf-8", errors="replace").read().splitlines()
    except OSError:
        continue
    for line in lines:
        words = re.sub(r"\[[^]]*\]", "", line.split("#", 1)[0]).split()
        if (len(words) >= 4 and words[0] == "deb" and uri_ok(words[1])
                and words[2] == suite and component in words[3:]):
            sys.exit(0)
for path in glob.glob("/etc/apt/sources.list.d/*.sources"):
    text = open(path, encoding="utf-8", errors="replace").read()
    for stanza in re.split(r"\n\s*\n", text):
        fields = {}
        for line in stanza.splitlines():
            if ":" in line and not line.lstrip().startswith("#"):
                key, _, value = line.partition(":")
                fields[key.strip().lower()] = value.split()
        if [v.lower() for v in fields.get("enabled", ["yes"])][:1] in (["no"], ["false"]):
            continue
        if (any(uri_ok(u) for u in fields.get("uris", []))
                and fields.get("suites") and all(s == suite for s in fields["suites"])
                and component in fields.get("components", [])):
            sys.exit(0)
sys.exit(1)
PY
}

# ceph_enterprise_releases <codename> — the Ceph releases (squid, quincy, ...) named by
# enterprise entries FOR THIS RELEASE, enabled or already disabled by an earlier run. An
# entry for another Debian release names a Ceph release that may not exist for this one
# (quincy has no trixie build), so converting it would add a broken source; those are
# left to the stale-suite pass and the missing-Ceph warning instead.
ceph_enterprise_releases() {
  python3 - "$1" <<'PY'
import glob, re, sys
codename = sys.argv[1]
ceph = re.compile(r"^https?://enterprise\.proxmox\.com/debian/ceph-([a-z]+)/?$")
found = set()
for path in ["/etc/apt/sources.list"] + glob.glob("/etc/apt/sources.list.d/*.list"):
    try:
        lines = open(path, encoding="utf-8", errors="replace").read().splitlines()
    except OSError:
        continue
    for line in lines:
        words = re.sub(r"\[[^]]*\]", "", line.lstrip("# \t").split("#", 1)[0]).split()
        if len(words) >= 3 and words[0] == "deb" and words[2] == codename and ceph.match(words[1]):
            found.add(ceph.match(words[1]).group(1))
for path in glob.glob("/etc/apt/sources.list.d/*.sources"):
    for stanza in re.split(r"\n\s*\n", open(path, encoding="utf-8", errors="replace").read()):
        fields = {}
        for line in stanza.splitlines():
            if ":" in line and not line.lstrip().startswith("#"):
                key, _, value = line.partition(":")
                fields[key.strip().lower()] = value.split()
        if fields.get("suites") and all(s == codename for s in fields["suites"]):
            for uri in fields.get("uris", []):
                if ceph.match(uri):
                    found.add(ceph.match(uri).group(1))
print("\n".join(sorted(found)))
PY
}

# disable_enterprise_repos — disable every ENABLED enterprise.proxmox.com entry. A deb822
# file can hold several stanzas, so each is judged and rewritten on its own: an unrelated
# stanza's `Enabled: false` must not hide an enabled enterprise stanza beside it, and
# `Enabled: false` belongs in the enterprise stanza, not at the end of the file.
disable_enterprise_repos() {
  python3 - <<'PY'
import glob, re
enterprise = re.compile(r"^https?://enterprise\.proxmox\.com/")
for path in ["/etc/apt/sources.list"] + glob.glob("/etc/apt/sources.list.d/*.list"):
    try:
        lines = open(path, encoding="utf-8").read().split("\n")
    except OSError:
        continue
    changed = False
    for i, line in enumerate(lines):
        words = re.sub(r"\[[^]]*\]", "", line.split("#", 1)[0]).split()
        if len(words) >= 2 and words[0] == "deb" and enterprise.match(words[1]):
            lines[i] = "# " + line
            changed = True
    if changed:
        open(path, "w", encoding="utf-8").write("\n".join(lines))
        print(f"    disabled enterprise repo in {path}")
for path in glob.glob("/etc/apt/sources.list.d/*.sources"):
    stanzas = re.split(r"(\n\s*\n)", open(path, encoding="utf-8").read())
    changed = False
    for i in range(0, len(stanzas), 2):
        stanza, fields = stanzas[i], {}
        for line in stanza.splitlines():
            if ":" in line and not line.lstrip().startswith("#"):
                key, _, value = line.partition(":")
                fields[key.strip().lower()] = value.split()
        if [v.lower() for v in fields.get("enabled", ["yes"])][:1] in (["no"], ["false"]):
            continue
        if any(enterprise.match(u) for u in fields.get("uris", [])):
            body = "\n".join(l for l in stanza.split("\n") if not re.match(r"(?i)^enabled:", l))
            stanzas[i] = body.rstrip("\n") + "\nEnabled: false" + ("\n" if stanza.endswith("\n") else "")
            changed = True
    if changed:
        open(path, "w", encoding="utf-8").write("".join(stanzas))
        print(f"    disabled enterprise repo in {path}")
PY
}

# disable_stale_proxmox_suites <codename> — disable every ENABLED Proxmox entry (PVE, Ceph,
# any download.proxmox.com/debian/* repository) whose suite is not this node's release.
# A node upgraded from bookworm to trixie can keep its old entries enabled; apt would then
# mix two Debian releases even after the correct entry is added. Disabled in place, like
# the enterprise entries: `.list` lines are commented, deb822 stanzas get `Enabled: false`.
disable_stale_proxmox_suites() {
  python3 - "$1" <<'PY'
import glob, re, sys
codename = sys.argv[1]
proxmox = re.compile(r"^https?://(download|enterprise)\.proxmox\.com/debian/")
for path in ["/etc/apt/sources.list"] + glob.glob("/etc/apt/sources.list.d/*.list"):
    try:
        lines = open(path, encoding="utf-8").read().split("\n")
    except OSError:
        continue
    changed = False
    for i, line in enumerate(lines):
        words = re.sub(r"\[[^]]*\]", "", line.split("#", 1)[0]).split()
        if len(words) >= 3 and words[0] == "deb" and proxmox.match(words[1]) and words[2] != codename:
            lines[i] = "# " + line
            changed = True
    if changed:
        open(path, "w", encoding="utf-8").write("\n".join(lines))
        print(f"    disabled {path}: Proxmox entry for another release than {codename}")
for path in glob.glob("/etc/apt/sources.list.d/*.sources"):
    text = open(path, encoding="utf-8").read()
    stanzas = re.split(r"(\n\s*\n)", text)
    changed = False
    for i in range(0, len(stanzas), 2):
        stanza, fields = stanzas[i], {}
        for line in stanza.splitlines():
            if ":" in line and not line.lstrip().startswith("#"):
                key, _, value = line.partition(":")
                fields[key.strip().lower()] = value.split()
        if [v.lower() for v in fields.get("enabled", ["yes"])][:1] in (["no"], ["false"]):
            continue
        # Every suite must be this release: `Suites: bookworm trixie` still serves bookworm.
        if any(proxmox.match(u) for u in fields.get("uris", [])) and any(
                s != codename for s in fields.get("suites", [])):
            body = "\n".join(l for l in stanza.split("\n") if not re.match(r"(?i)^enabled:", l))
            stanzas[i] = body.rstrip("\n") + "\nEnabled: false" + ("\n" if stanza.endswith("\n") else "")
            changed = True
    if changed:
        open(path, "w", encoding="utf-8").write("".join(stanzas))
        print(f"    disabled {path}: Proxmox stanza for another release than {codename}")
PY
}

# ensure_no_subscription_repo <uri> <component> <sources-basename> <list-basename> — add
# an enabled entry in the node's own format unless one is already active. Reads the
# caller's $codename and $deb822.
ensure_no_subscription_repo() {
  local uri="$1" component="$2" sources="$3" list="$4"
  if repo_active "$uri" "$codename" "$component"; then
    info "$component from $uri already enabled"
  elif [ "$deb822" = 1 ]; then
    cat > "/etc/apt/sources.list.d/$sources.sources" <<EOF
Types: deb
URIs: $uri
Suites: $codename
Components: $component
Signed-By: /usr/share/keyrings/proxmox-archive-keyring.gpg
EOF
    info "added $component ($codename) from $uri in $sources.sources"
  else
    echo "deb $uri $codename $component" > "/etc/apt/sources.list.d/$list.list"
    info "added $component ($codename) from $uri in $list.list"
  fi
}

configure_node_repos() {
  local codename f nag hook deb822 ceph_releases rel
  codename="$(. /etc/os-release && echo "$VERSION_CODENAME")"
  [ -n "$codename" ] || die "cannot read VERSION_CODENAME from /etc/os-release"
  # PVE 9 ships deb822 `.sources`; PVE 8 ships one-line `.list`. Match the node's style.
  deb822=0
  { [ -f /etc/apt/sources.list.d/pve-enterprise.sources ] || [ "$codename" != bookworm ]; } && deb822=1

  # Ceph is its own repository per release (ceph-squid, ceph-quincy, ...), not part of the
  # PVE one. Record which Ceph release this Debian release's enterprise entries name, so
  # its no-subscription channel replaces it below instead of leaving installed Ceph
  # packages without any source. Entries for another Debian release are not converted.
  ceph_releases="$(ceph_enterprise_releases "$codename")"

  # Disable every enterprise entry — pve-enterprise and the Ceph enterprise repo alike.
  # Files are disabled in place rather than deleted, so a package upgrade that ships them
  # again does not re-enable them, and a lab that buys a subscription can flip them back.
  disable_enterprise_repos

  disable_stale_proxmox_suites "$codename"
  ensure_no_subscription_repo "http://download.proxmox.com/debian/pve" pve-no-subscription \
    proxmox pve-no-subscription
  for rel in $ceph_releases; do
    ensure_no_subscription_repo "http://download.proxmox.com/debian/ceph-$rel" no-subscription \
      "ceph-$rel-no-subscription" "ceph-$rel-no-subscription"
  done
  # Ceph releases are per Debian release (quincy/reef on bookworm, squid on trixie), so a
  # stale entry disabled above has no mechanical replacement. Say so rather than guess.
  if dpkg-query -W -f='${Status}' ceph-common 2>/dev/null | grep -q 'install ok installed' \
     && ! repo_active "http://download.proxmox.com/debian/ceph-*" "$codename" no-subscription; then
    warn "Ceph is installed but no Ceph repository is enabled for $codename — add the Ceph release Proxmox documents for $codename (for example ceph-squid on trixie) before upgrading"
  fi

  # The subscription dialog is a client-side check in proxmoxlib.js. The package rewrites
  # that file on every upgrade, so the patch is re-applied from a dpkg hook as well as now.
  # If a future release changes the check, the sed matches nothing and the dialog returns;
  # it never breaks the UI. Only the FIRST `!== 'active'` is changed — that is the dialog;
  # PVE 9 has a later one that drives the node's subscription-state display, left alone.
  # The condition becomes `=== 'NoMoreNagging'`, always false, and doubles as the marker.
  # (\x27 is a single quote, so the same sed survives inside the hook's quoting.)
  nag=/usr/share/javascript/proxmox-widget-toolkit/proxmoxlib.js
  hook=/etc/apt/apt.conf.d/no-nag-script
  cat > "$hook" <<'EOF'
DPkg::Post-Invoke { "if [ -s /usr/share/javascript/proxmox-widget-toolkit/proxmoxlib.js ] && ! grep -q -F 'NoMoreNagging' /usr/share/javascript/proxmox-widget-toolkit/proxmoxlib.js; then sed -i '0,/toLowerCase() !== .active./s//toLowerCase() === \x27NoMoreNagging\x27/' /usr/share/javascript/proxmox-widget-toolkit/proxmoxlib.js; fi"; };
EOF
  if [ -s "$nag" ] && ! grep -qF NoMoreNagging "$nag"; then
    sed -i '0,/toLowerCase() !== .active./s//toLowerCase() === \x27NoMoreNagging\x27/' "$nag"
    systemctl restart pveproxy.service
    info "subscription dialog removed (hard-refresh the browser)"
  fi

  apt-get update -qq || die "apt-get update failed after switching repositories"
  info "apt sources refresh cleanly"
}

case "$NODE_REPOS" in
  1) log "Node package repositories"; configure_node_repos ;;
  0) : ;;
  *) die "NODE_REPOS must be 0 or 1 (got '$NODE_REPOS')" ;;
esac
if [ "$NODE_REPOS_ONLY" = 1 ]; then
  log "NODE_REPOS_ONLY=1 — node repositories done; run 'apt full-upgrade' when ready"
  exit 0
fi
case "$DEPLOY_VAULTWARDEN" in
  0|1) : ;;
  *) die "DEPLOY_VAULTWARDEN must be 0 or 1 (got '$DEPLOY_VAULTWARDEN')" ;;
esac
if [ -n "$PLATFORM_SSH_KEY_FILE" ]; then
  [ -f "$PLATFORM_SSH_KEY_FILE" ] && [ -r "$PLATFORM_SSH_KEY_FILE" ] \
    || die "PLATFORM_SSH_KEY_FILE is not a readable regular file"
fi
# The runner container's own ADDRESS is asked, never assumed; its VMID is derived from that
# address, exactly as every other guest's is. Converging an EXISTING runner defaults to what
# that container already is - found by its `_rundeck` tag below, so a re-run never proposes
# moving the control plane. A fresh one defaults to this node's own subnet.
# Resolve the storage that will hold every guest this platform creates. `rootdir` is the
# content type a container rootfs needs, and a stock Proxmox `local` does NOT carry it — it
# is vztmpl/iso/backup, which is why a default of "local" fails every create with
# "storage 'local' does not support container directories". Ask the node instead of guessing.
CT_STORAGE_DEFAULT="$(pvesm status --content rootdir 2>/dev/null | awk 'NR>1 && $3 == "active" {print $1; exit}')"
NODE_ADDR_CIDR="$(ip -4 -o addr show scope global 2>/dev/null | awk '{print $4; exit}')"
NODE_PREFIX="${NODE_ADDR_CIDR##*/}"
NODE_SUBNET="${NODE_ADDR_CIDR%.*}"
NODE_GW_DEFAULT="$(ip -4 route show default 2>/dev/null | awk '{print $3; exit}')"
# The runner this script may already have built, found by its own application tag rather
# than by an id a human has to remember. `pvesh get /cluster/nextid` could never find it —
# it returns a FREE id by definition — so a re-run that did not have the VMID typed at it
# proposed building a SECOND control plane beside the first and called that convergence.
# Only this node is scanned: this script builds the runner on the node it is run from, and
# a runner elsewhere is caught below by the address guard rather than silently duplicated.
RUNNER_EXISTING_VMID=""
for _rd_vmid in $(pct list 2>/dev/null | awk 'NR>1 {print $1}'); do
  # `|| true` because pipefail is on: a guest that vanishes between `pct list` and here
  # would otherwise fail the substitution and abort the whole run under `set -e`.
  case ";$(pct config "$_rd_vmid" 2>/dev/null | sed -n 's/^tags: //p' || true);" in
    *";_rundeck;"*) RUNNER_EXISTING_VMID="$_rd_vmid"; break ;;
  esac
done

CT_HOSTNAME_DEFAULT="homelab-rundeck"
CT_IP_DEFAULT=""
if [ -n "$NODE_SUBNET" ] && [ -n "$NODE_PREFIX" ]; then
  CT_IP_DEFAULT="${NODE_SUBNET}.228/${NODE_PREFIX}"
fi
CT_GW_DEFAULT="$NODE_GW_DEFAULT"
if [ -n "$RUNNER_EXISTING_VMID" ]; then
  info "this node already holds runner $RUNNER_EXISTING_VMID - its settings become the defaults"
  CT_CONF="$(pct config "$RUNNER_EXISTING_VMID" --current 1)"
  CT_HOSTNAME_DEFAULT="$(sed -n 's/^hostname: //p'            <<<"$CT_CONF")"
  CT_IP_DEFAULT="$(sed -n 's/^net0: .*,ip=\([^,]*\).*/\1/p'   <<<"$CT_CONF")"
  CT_GW_DEFAULT="$(sed -n 's/^net0: .*,gw=\([^,]*\).*/\1/p'   <<<"$CT_CONF")"
  CT_STORAGE_DEFAULT="$(sed -n 's/^rootfs: \([^:]*\):.*/\1/p' <<<"$CT_CONF")"
fi

info "the runner's own identity - defaults are read off this node"
ask CT_HOSTNAME "Runner hostname"                            "$CT_HOSTNAME_DEFAULT"
ask CT_IP       "Runner address, with prefix (a.b.c.d/nn)"   "$CT_IP_DEFAULT"
ask CT_GW       "Runner gateway"                             "$CT_GW_DEFAULT"
ask CT_STORAGE  "Storage for the runner rootfs"              "$CT_STORAGE_DEFAULT"

case "$CT_IP" in
  */*) : ;;
  *) die "CT_IP must carry a prefix length, as in 10.20.4.10/20 (got '$CT_IP')" ;;
esac

# ── The VMID, derived — never asked ───────────────────────────────────────────
# One address, one id. The VMID tunable at the top of this file carries the whole reason
# the runner is held to the rule the rest of the lab is held to.
VMID_DERIVED="$(vmid_from_ip "$CT_IP")"
if [ -n "$VMID" ]; then
  if [ "$VMID" != "$VMID_DERIVED" ]; then
    warn "VMID=$VMID from the environment overrides $VMID_DERIVED, the id ${CT_IP%%/*} derives."
    info "the runner will not follow the rule every other guest in this lab follows"
  fi
elif [ -n "$RUNNER_EXISTING_VMID" ] && [ "$RUNNER_EXISTING_VMID" != "$VMID_DERIVED" ]; then
  # An existing runner keeps its id. Convergence has to reach the container that IS the
  # control plane; re-deriving here would build a second one beside it and leave the
  # operator holding two, which is strictly worse than one guest that predates the rule.
  VMID="$RUNNER_EXISTING_VMID"
  warn "runner $RUNNER_EXISTING_VMID predates the VMID rule (${CT_IP%%/*} derives $VMID_DERIVED)."
  info "converging it where it is. To put it on the rule, destroy it and re-run:"
  info "  pct stop $RUNNER_EXISTING_VMID && pct destroy $RUNNER_EXISTING_VMID"
  info "  ROTATE_PROXMOX_TOKEN=1 ./bootstrap-rundeck.sh"
else
  VMID="$VMID_DERIVED"
fi
info "runner VMID $VMID, derived from ${CT_IP%%/*}"
[ -n "$CT_GW" ] || die "CT_GW has no value and this node advertises no default route. Set CT_GW=..."
[ -n "$CT_STORAGE" ] || die "no active storage on this node supports container rootfs (content type 'rootdir').
Add one in Proxmox, or set CT_STORAGE=... if you know better."

RD_HOST="${CT_IP%%/*}"
RD_URL="http://${RD_HOST}:${RD_PORT}"

pvesm status --storage "$CT_STORAGE" >/dev/null 2>&1 || die "storage '$CT_STORAGE' not available on this node"
pvesm status --content rootdir 2>/dev/null | awk 'NR>1 {print $1}' | grep -qxF "$CT_STORAGE" \
  || warn "storage '$CT_STORAGE' does not advertise content type 'rootdir'; container creation may fail"
info "node $(hostname), target VMID $VMID at $RD_URL on $CT_STORAGE"

# Resolve the keys now so we fail before building anything, not after.
if [ -z "$SSH_PUBKEY" ] && [ -r "$SSH_PUBKEY_FILE" ]; then
  # Drop this platform's own lane while harvesting. When SSH_PUBKEY_FILE is the node's
  # authorized_keys - the default - it already holds the platform key this script put
  # there, and copying it into the container would republish one dead runner identity per
  # rebuild into every container built afterwards. Operator keys are what we want here.
  SSH_PUBKEY="$(grep -E '^(ssh-|ecdsa-)' "$SSH_PUBKEY_FILE" 2>/dev/null | grep -vF " $PLATFORM_KEY_COMMENT" || true)"
fi
if [ -z "$SSH_PUBKEY" ]; then
  warn "no SSH public key found (looked in $SSH_PUBKEY_FILE)"
  info "the container will only be reachable via 'pct exec $VMID -- ...'"
  info "set SSH_PUBKEY=... or SSH_PUBKEY_FILE=... to get root SSH"
else
  info "$(printf '%s\n' "$SSH_PUBKEY" | grep -c .) SSH key(s) will authorise root"
fi

CT_EXISTS=0
if pct status "$VMID" >/dev/null 2>&1; then
  CT_EXISTS=1
  info "container $VMID already exists — converging it"
else
  # Only guard the address when we are about to claim it.
  if ping -c 2 -W 1 "$RD_HOST" >/dev/null 2>&1; then
    die "$RD_HOST already answers ping but VMID $VMID does not exist — pick a free IP/VMID"
  fi
  info "container $VMID does not exist - creating it"
fi

# Resolve sizing for the selected VMID, including an explicitly selected existing
# guest, rather than trusting the first tagged runner or fresh-container defaults.
if [ "$CT_EXISTS" -eq 1 ]; then
  RESOLVED_SIZING="$(runner_sizing "$(pct config "$VMID" --current 1)" \
    "$CT_CORES" "$CT_MEMORY" "$CT_SWAP" "$CT_DISK")"
  IFS=$'\t' read -r CT_CORES CT_MEMORY CT_SWAP CT_DISK <<<"$RESOLVED_SIZING"
else
  CT_CORES="${CT_CORES:-4}"
  CT_MEMORY="${CT_MEMORY:-8192}"
  CT_SWAP="${CT_SWAP:-512}"
  CT_DISK="${CT_DISK:-16}"
fi

# A Proxmox token secret is readable exactly once, at creation. If the token already
# exists and no runner exists to be holding its Seed copy, nothing downstream can ever
# obtain it, and the Seed phase at the very end of this script will die. Say so HERE,
# before an hour of container, Rundeck and job import work is done for nothing.
if [ "$CT_EXISTS" -eq 0 ] && [ "$ROTATE_PROXMOX_TOKEN" != "1" ] \
   && pveum user token list "$PVE_USER" --output-format json 2>/dev/null \
        | grep -q "\"tokenid\":\"${PVE_TOKEN_NAME}\""; then
  die "the Proxmox token ${PVE_USER}!${PVE_TOKEN_NAME} already exists, but VMID $VMID does not.
A token secret cannot be re-read, and there is no runner holding a copy, so this bootstrap
could not store one. This is the normal state after a teardown: the guests went, the
cluster-level user and token stayed. Re-run with ROTATE_PROXMOX_TOKEN=1 to replace it."
fi

# ── Discover what this node already knows ──────────────────────────────────────
# This script runs as root on the node, so most of config/proxmox.yml is discoverable
# rather than promptable. Nothing below asks a human for a fact a command can answer.
log "Discover node facts"
PVE_NODE="$(hostname)"
# The address the API is reachable on: whichever local address routes toward the
# container's gateway. Falls back to the node's hostname.
PVE_API_HOST="$(ip -4 route get "$CT_GW" 2>/dev/null | sed -n 's/.* src \([0-9.]*\).*/\1/p' | head -1)"
PVE_API_HOST="${PVE_API_HOST:-$PVE_NODE}"
NODE_TZ="$(timedatectl show -p Timezone --value 2>/dev/null || echo UTC)"
info "node name       $PVE_NODE"
info "API host        $PVE_API_HOST"
info "timezone        $NODE_TZ"
info "storages        $(pvesm status 2>/dev/null | awk 'NR>1 {printf "%s ", $1}')"
info "bridges         $(ip -o link 2>/dev/null | awk -F': ' '$2 ~ /^vmbr/ {printf "%s ", $2}')"
info "vztmpl storage  $(pvesm status --content vztmpl 2>/dev/null | awk 'NR>1 {printf "%s ", $1}')"

# ── Template ───────────────────────────────────────────────────────────────────
if [ "$CT_EXISTS" -eq 0 ]; then
  log "Template"
  if pvesm list "$TEMPLATE_STORAGE" 2>/dev/null | grep -q "vztmpl/${TEMPLATE}"; then
    info "$TEMPLATE already present"
  else
    info "downloading $TEMPLATE"
    pveam update >/dev/null 2>&1 || true
    pveam download "$TEMPLATE_STORAGE" "$TEMPLATE"
  fi

  # ── Container ────────────────────────────────────────────────────────────────
  # An untagged interface carries no `tag=` at all, which is not the same as `tag=0` -
  # Proxmox rejects 0. A flat lab therefore produces the identical net0 line it always did.
  CT_VLAN_TAG=""
  if [ "${CT_VLAN:-0}" -gt 0 ] 2>/dev/null; then CT_VLAN_TAG=",tag=${CT_VLAN}"; fi
  log "Create container $VMID"
  pct create "$VMID" "${TEMPLATE_STORAGE}:vztmpl/${TEMPLATE}" \
    --hostname "$CT_HOSTNAME" \
    --nameserver "${CT_DNS:-${LAB_NET_DNS:-$CT_GW}}" \
    --cores "$CT_CORES" --memory "$CT_MEMORY" --swap "$CT_SWAP" \
    --rootfs "${CT_STORAGE}:${CT_DISK}" \
    --net0 "name=eth0,bridge=${CT_BRIDGE},firewall=1,gw=${CT_GW},ip=${CT_IP},type=veth${CT_VLAN_TAG}" \
    --tags "$MANAGED_TAGS" \
    --unprivileged 1 --features nesting=1 --onboot 1 --ostype debian \
    --description "Rundeck — homelab-infra UI layer (bootstrap-rundeck.sh)"
fi

# ── Adopt the runner into the model it runs ────────────────────────────────────
# Applied on every run, not only at creation, so an existing runner built before this
# change joins the model on the next re-run.
log "Adopt the runner as a managed guest"
# Read-modify-write over the whole managed set, and by EXACT membership of each tag: an
# operator tag on this container survives, and a tag that is already there is not written
# twice. Nothing here matches on a `_` prefix — that would claim every platform lane at once.
CURRENT_TAGS="$(pct config "$VMID" | sed -n 's/^tags: //p' || true)"
NEW_TAGS="$CURRENT_TAGS"
ADDED=""
for want in ${MANAGED_TAGS//;/ }; do
  case ";${NEW_TAGS};" in
    *";${want};"*) ;;
    *) NEW_TAGS="${NEW_TAGS:+${NEW_TAGS};}${want}"; ADDED="${ADDED:+${ADDED} }${want}" ;;
  esac
done
if [ -z "$ADDED" ]; then
  info "already tagged $MANAGED_TAGS"
else
  pct set "$VMID" --tags "$NEW_TAGS"
  info "tagged $ADDED (tags now: $NEW_TAGS)"
  info "PBS will now back this container up, and Lab Status will report it"
fi

if [ "$(pct status "$VMID" | awk '{print $2}')" != "running" ]; then
  log "Start container $VMID"
  pct start "$VMID"
fi

log "Wait for container network"
for _ in $(seq 1 30); do
  if in_ct ping -c 1 -W 2 deb.debian.org >/dev/null 2>&1; then break; fi
  sleep 2
done
in_ct ping -c 1 -W 2 deb.debian.org >/dev/null 2>&1 || die "container $VMID has no outbound network"
info "network up"

# A Git reconstruction may preserve the canonical platform identity from an independently
# retained copy. Transfer it only after the target exists and only to a transient guest
# path; the quoted guest script fingerprint-checks it before putting it at LAB_SSH_KEY.
RECOVERY_SSH_KEY_PATH=""
if [ -n "$PLATFORM_SSH_KEY_FILE" ]; then
  RECOVERY_SSH_KEY_PATH=/run/homelab-infra-platform-key
  log "Stage the retained platform SSH identity"
  pct push "$VMID" "$PLATFORM_SSH_KEY_FILE" "$RECOVERY_SSH_KEY_PATH" --perms 0600
fi

# ── Guest provisioning ─────────────────────────────────────────────────────────
# Passed through `env` so the heredoc can stay quoted (no host-side expansion surprises).
log "Provision guest (packages, Java, Rundeck, Ansible)"
in_ct env \
  RD_URL="$RD_URL" \
  RD_HOST="$RD_HOST" \
  RD_PROJECT="$RD_PROJECT" \
  CT_HOSTNAME="$CT_HOSTNAME" \
  REPO_URL="$REPO_URL" \
  REPO_BRANCH="$REPO_BRANCH" \
  REPO_DIR="$REPO_DIR" \
  VENV_DIR="$VENV_DIR" \
  CRED_FILE="$CRED_FILE" \
  LAB_ETC="$LAB_ETC" \
  LAB_SSH_KEY="$LAB_SSH_KEY" \
  ANSIBLE_CORE_SPEC="$ANSIBLE_CORE_SPEC" \
  RUNDECK_PACKAGE_VERSION_PIN="$RUNDECK_PACKAGE_VERSION_PIN" \
  RECOVERY_SSH_KEY_PATH="$RECOVERY_SSH_KEY_PATH" \
  PLATFORM_KEY_COMMENT="$PLATFORM_KEY_COMMENT" \
  SSH_PUBKEY="$SSH_PUBKEY" \
  bash -s <<'GUEST'
set -euo pipefail

# The guest receives RECOVERY_SSH_KEY_PATH before this heredoc starts. Register cleanup
# before any fallible setup command so package, locale, or service failures cannot leave
# the retained private key in the guest filesystem.
cleanup_recovery_ssh_key() {
  if [ -n "$RECOVERY_SSH_KEY_PATH" ]; then
    rm -f -- "$RECOVERY_SSH_KEY_PATH"
  fi
}
trap cleanup_recovery_ssh_key EXIT

export DEBIAN_FRONTEND=noninteractive
export LANG=C.UTF-8 LC_ALL=C.UTF-8
# `pct exec` hands the guest a PATH of /sbin:/bin:/usr/sbin:/usr/bin — no /usr/local/bin.
# Anything this script installs there (npm -g puts the Bitwarden CLI at /usr/local/bin/bw)
# is otherwise invisible to the very steps that install it. Rundeck's own jobs are
# unaffected: systemd's default PATH does include it.
export PATH=/usr/local/sbin:/usr/local/bin:$PATH

say() { printf '    %s\n' "$*"; }

# Replace one handover value without disturbing the others. The values remain shell
# builtins' arguments only; do not hand them to sed/awk through process argv.
cred_set() {
  local key="$1" value="$2" tmp
  tmp="$(mktemp)"
  if [ -f "$CRED_FILE" ]; then
    grep -v "^${key}=" "$CRED_FILE" > "$tmp" || true
  fi
  printf '%s=%s\n' "$key" "$value" >> "$tmp"
  install -m 0600 -o root -g root "$tmp" "$CRED_FILE"
  rm -f "$tmp"
}

# -- locale ---------------------------------------------------------------------
# The minimal Debian LXC image ships no generated locale; ansible refuses to start without
# a UTF-8 one ("could not initialize the preferred locale").
if ! locale -a 2>/dev/null | grep -qi '^en_US.utf8$'; then
  say "generating en_US.UTF-8"
  apt-get update -qq
  apt-get install -y -qq locales >/dev/null
  sed -i 's/^# *en_US.UTF-8 UTF-8/en_US.UTF-8 UTF-8/' /etc/locale.gen
  locale-gen >/dev/null
  printf 'LANG=en_US.UTF-8\nLC_ALL=en_US.UTF-8\n' > /etc/default/locale
fi

# -- base packages --------------------------------------------------------------
say "base packages"
apt-get update -qq
apt-get -y -qq upgrade
# prometheus-node-exporter is here for the same reason tasks/guest-bootstrap.yml installs
# it on every guest the platform creates: the runner tags ITSELF _+lab, so
# observability's scrape list — built from that tag — includes it. This container is the
# one managed guest guest-bootstrap.yml never touches, because bootstrap-rundeck.sh builds
# it before Ansible exists to run against it. Without the package the runner is a
# permanently DOWN target in Prometheus, which is exactly the host whose health matters
# most: every job runs on it.
apt-get install -y -qq \
  ca-certificates curl gnupg git jq rsync sudo podman \
  nodejs npm \
  openssh-client openssh-server python3-venv python3-pip \
  unattended-upgrades apt-transport-https prometheus-node-exporter >/dev/null

systemctl enable --now prometheus-node-exporter >/dev/null 2>&1 || true

# -- java 21 (Rundeck 6 requires 17+) -------------------------------------------
say "openjdk 21"
apt-get install -y -qq openjdk-21-jre-headless >/dev/null

# -- rundeck repo + package -----------------------------------------------------
if [ ! -f /etc/apt/keyrings/rundeck.gpg ]; then
  say "adding Rundeck apt repo"
  install -d -m 0755 /etc/apt/keyrings
  curl -fsSL https://packages.rundeck.com/pagerduty/rundeck/gpgkey \
    | gpg --dearmor -o /etc/apt/keyrings/rundeck.gpg
  chmod 0644 /etc/apt/keyrings/rundeck.gpg
  echo "deb [signed-by=/etc/apt/keyrings/rundeck.gpg] https://packages.rundeck.com/pagerduty/rundeck/any/ any main" \
    > /etc/apt/sources.list.d/rundeck.list
  apt-get update -qq
fi

say "rundeck package"
if [ -n "$RUNDECK_PACKAGE_VERSION_PIN" ]; then
  case "$RUNDECK_PACKAGE_VERSION_PIN" in
    *[!A-Za-z0-9.+:~_-]*)
      echo "RUNDECK_PACKAGE_VERSION_PIN contains unsafe characters" >&2
      exit 1
      ;;
  esac
  say "using recovery package pin $RUNDECK_PACKAGE_VERSION_PIN"
  apt-get install --allow-downgrades -y -qq \
    "rundeck=$RUNDECK_PACKAGE_VERSION_PIN" >/dev/null
else
  apt-get install -y -qq rundeck >/dev/null
fi
# Rootless podman (the PBS client image build) unpacks layers owned by many uids; the runner is an unprivileged LXC with uids 0-65535, so give rundeck the whole range (apt drops to uid 65534).
for f in /etc/subuid /etc/subgid; do
  grep -q "^rundeck:" "$f" 2>/dev/null || echo "rundeck:1:65534" >> "$f"
done
# The rundeck user has no systemd user session, so podman must not use the systemd cgroup manager.
install -d /etc/containers/containers.conf.d
printf '[containers]\ncgroups = "disabled"\n[engine]\ncgroup_manager = "cgroupfs"\nevents_logger = "file"\n' \
  > /etc/containers/containers.conf.d/50-homelab-runner.conf
RUNDECK_PACKAGE_VERSION="$(dpkg-query -W -f='${Version}' rundeck)"
dpkg --compare-versions "$RUNDECK_PACKAGE_VERSION" ge 6.0 \
  || { echo "Rundeck 6.0+ is required for AES-GCM Key Storage" >&2; exit 1; }
if [ -n "$RUNDECK_PACKAGE_VERSION_PIN" ] \
   && [ "$RUNDECK_PACKAGE_VERSION" != "$RUNDECK_PACKAGE_VERSION_PIN" ]; then
  echo "Rundeck package pin was not installed: expected $RUNDECK_PACKAGE_VERSION_PIN, got $RUNDECK_PACKAGE_VERSION" >&2
  exit 1
fi
say "rundeck $RUNDECK_PACKAGE_VERSION (AES-GCM capable)"
# Keep non-secret compatibility metadata with the root-only handover. The database and
# encrypted stores are not reproducible from Git, while this tells a rebuild which
# package family actually encrypted them. cred_set preserves all sibling handover values.
cred_set RUNDECK_PACKAGE_VERSION "$RUNDECK_PACKAGE_VERSION"
cred_set RUNDECK_KEY_STORAGE_FORMAT "aes-256-gcm-v1"

# Official Bitwarden CLI. Vault mode cannot start without it, so install it as
# runner infrastructure rather than lazily during the first deploy.
say "Bitwarden CLI"
# 2026.9.1 unlock attempts a user-key-ID backfill API absent in Vaultwarden 1.37.3.
# Keep the verified client boundary pinned.
npm install -g --silent @bitwarden/cli@2026.8.0 >/dev/null
# Verify explicitly. `say "bw $(bw --version)"` would swallow a missing binary: command
# substitution failing inside an argument leaves `say` itself returning 0, so set -e never
# fires and the run continues to fail much later, at cutover, for no visible reason.
command -v bw >/dev/null || { echo "bitwarden CLI not on PATH after install" >&2; exit 1; }
BW_CLI_VERSION="$(bw --version 2>/dev/null)" \
  || { echo "bitwarden CLI version check failed after install" >&2; exit 1; }
[ "$BW_CLI_VERSION" = "2026.8.0" ] \
  || { echo "bitwarden CLI on PATH does not match the required version 2026.8.0" >&2; exit 1; }
say "bw $BW_CLI_VERSION"

# -- rundeck config -------------------------------------------------------------
say "configuring $RD_URL"
sed -i "s|^grails.serverURL=.*|grails.serverURL=${RD_URL}|" /etc/rundeck/rundeck-config.properties
sed -i \
  -e "s|^framework.server.name *=.*|framework.server.name = ${CT_HOSTNAME}|" \
  -e "s|^framework.server.hostname *=.*|framework.server.hostname = ${RD_HOST}|" \
  -e "s|^framework.server.url *=.*|framework.server.url = ${RD_URL}|" \
  /etc/rundeck/framework.properties

# Permit non-expiring API tokens; the stock cap is 30 days, which would silently break
# automation a month after bootstrap.
grep -q '^rundeck.api.tokens.duration.max' /etc/rundeck/rundeck-config.properties \
  || echo 'rundeck.api.tokens.duration.max=0' >> /etc/rundeck/rundeck-config.properties

# Permit API calls authenticated by a login session rather than an API token. This is off by
# default, and without it there is no way to bootstrap the FIRST token: issuing one is itself
# an API call, so a fresh Rundeck with no token cannot be given one over the API. The symptom
# is a login that plainly works (the UI returns 200) while every /api/ call answers
# `"(unauthenticated) is not authorized"`, which then skips project creation, Key Storage and
# the whole job import.
grep -q '^rundeck.security.apiCookieAccess.enabled' /etc/rundeck/rundeck-config.properties \
  || echo 'rundeck.security.apiCookieAccess.enabled=true' >> /etc/rundeck/rundeck-config.properties

# Rundeck 6.0+ ships the AES-256-GCM converter. Encrypt the complete Key Storage
# tree. The converter password is deliberately outside Key Storage to avoid a
# circular dependency and is included in the root-only handover file so the
# operator can back it up separately.
#
# The Rundeck 6.1 package already declares this converter with an inline, package-
# generated `config.password`. Merely testing whether `converter.1.type` exists leaves
# that password active and makes the documented password file an unused decoy. A rebuild
# then restores the wrong key and every Key Storage read fails with AEADBadTagException.
# Adopt that existing password before switching the plugin to an environment variable
# supplied by a root-owned systemd EnvironmentFile. The installed 6.1 plugin supports
# password, passwordEnvVarName and passwordSysPropName; it does not support passwordFile.
# Existing environment-backed installs retain their file value; fresh installs generate
# one here.
STORAGE_PASSWORD_FILE=/etc/rundeck/.storage-password
legacy_storage_password="$(sed -n 's/^rundeck\.storage\.converter\.1\.config\.password=//p' \
  /etc/rundeck/rundeck-config.properties | tail -1)"
legacy_config_storage_password="$(sed -n 's/^rundeck\.config\.storage\.converter\.1\.config\.password=//p' \
  /etc/rundeck/rundeck-config.properties | tail -1)"
if grep -q '^rundeck\.storage\.converter\.1\.config\.passwordEnvVarName=' \
     /etc/rundeck/rundeck-config.properties; then
  storage_password="$(sed -n 's/^RUNDECK_STORAGE_PASSWORD=//p' "$STORAGE_PASSWORD_FILE" | tail -1)"
  [ -n "$storage_password" ] \
    || { echo "configured Key Storage environment file is missing or empty" >&2; exit 1; }
elif [ -n "$legacy_storage_password" ]; then
  storage_password="$legacy_storage_password"
elif grep -q '^rundeck\.storage\.converter\.1\.config\.passwordFile=' \
       /etc/rundeck/rundeck-config.properties && [ -s "$STORAGE_PASSWORD_FILE" ]; then
  # Recovery for the short-lived passwordFile declaration shipped before the installed
  # plugin's accepted keys were exercised live. The plugin ignored that file, so the
  # project-config inline value remained the key that had actually encrypted both stores.
  storage_password="${legacy_config_storage_password:-$(cat "$STORAGE_PASSWORD_FILE")}"
else
  storage_pool="$(head -c 128 /dev/urandom | base64 | tr -dc 'A-Za-z0-9')"
  storage_password="${storage_pool:0:48}"
  unset storage_pool
fi

# Rundeck applies a second instance of the same converter to project configuration.
# Secure job-option definitions are read through this namespace before a job starts. The
# package uses the same password for both; preserving only Key Storage lets the API list a
# restored job but fails its execution with AEADBadTagException. Refuse an unexpected split
# instead of silently making either restored namespace unreadable.
if [ -n "$legacy_config_storage_password" ] \
   && [ "$legacy_config_storage_password" != "$storage_password" ]; then
  echo "Key Storage and project-config encryption passwords differ; migrate both explicitly" >&2
  exit 1
fi

# Passwords generated here and by the Rundeck package are alphanumeric. Refuse an unsafe
# legacy value instead of writing an EnvironmentFile that systemd can interpret differently.
[[ "$storage_password" =~ ^[A-Za-z0-9]+$ ]] \
  || { echo "existing Key Storage password is not EnvironmentFile-safe; migrate it explicitly" >&2; exit 1; }
install -m 0440 -o root -g rundeck /dev/null "$STORAGE_PASSWORD_FILE"
printf 'RUNDECK_STORAGE_PASSWORD=%s\n' "$storage_password" > "$STORAGE_PASSWORD_FILE"
cred_set RUNDECK_STORAGE_PASSWORD "$storage_password"
unset storage_password
unset legacy_storage_password
unset legacy_config_storage_password

# Own the complete converter declaration. Leaving the package's inline password beside
# the environment source retains a second secret in ordinary configuration.
sed -i '/^rundeck\.storage\.converter\.1\./d' /etc/rundeck/rundeck-config.properties
cat >> /etc/rundeck/rundeck-config.properties <<'EOF'
rundeck.storage.converter.1.type=aes-gcm-encryption
rundeck.storage.converter.1.path=keys
rundeck.storage.converter.1.config.passwordEnvVarName=RUNDECK_STORAGE_PASSWORD
EOF

sed -i '/^rundeck\.config\.storage\.converter\.1\./d' /etc/rundeck/rundeck-config.properties
cat >> /etc/rundeck/rundeck-config.properties <<'EOF'
rundeck.config.storage.converter.1.type=aes-gcm-encryption
rundeck.config.storage.converter.1.path=projects
rundeck.config.storage.converter.1.config.passwordEnvVarName=RUNDECK_STORAGE_PASSWORD
EOF

mkdir -p /etc/systemd/system/rundeckd.service.d
cat > /etc/systemd/system/rundeckd.service.d/storage-password.conf <<'EOF'
[Service]
EnvironmentFile=/etc/rundeck/.storage-password
EOF

# Jobs inherit the service environment, so pin the locale for the ansible plugin too.
cat > /etc/systemd/system/rundeckd.service.d/locale.conf <<EOF
[Service]
Environment=LANG=en_US.UTF-8
Environment=LC_ALL=en_US.UTF-8
EOF
systemctl daemon-reload

# -- admin password -------------------------------------------------------------
# Only replace the shipped admin:admin. A re-run must not lock the operator out.
if grep -q '^admin:admin,' /etc/rundeck/realm.properties; then
  say "replacing default admin password"
  # Every producer here is BOUNDED, and nothing exits early. The obvious spelling,
  # `tr -dc ... </dev/urandom | head -c 28`, cannot be used under `set -euo pipefail`:
  # /dev/urandom never ends, so `head` exits at 28 bytes, `tr`'s next write takes SIGPIPE,
  # and pipefail hands that 141 to set -e — killing this script at the password step with
  # everything after it (venv, clone, config, jobs, Vaultwarden) silently unrun.
  RD_ADMIN_PW_POOL="$(head -c 96 /dev/urandom | base64 | tr -dc 'A-Za-z0-9')"
  RD_ADMIN_PW="${RD_ADMIN_PW_POOL:0:28}"
  [ "${#RD_ADMIN_PW}" -eq 28 ] || { echo "could not generate an admin password" >&2; exit 1; }
  cp -n /etc/rundeck/realm.properties /etc/rundeck/realm.properties.orig
  sed -i "s|^admin:admin,|admin:${RD_ADMIN_PW},|" /etc/rundeck/realm.properties
  chown root:rundeck /etc/rundeck/realm.properties
  chmod 0640 /etc/rundeck/realm.properties
  cred_set RUNDECK_URL "$RD_URL"
  cred_set RUNDECK_ADMIN_USER admin
  cred_set RUNDECK_ADMIN_PASSWORD "$RD_ADMIN_PW"
else
  say "admin password already customised — leaving it alone"
fi

# -- ansible venv ---------------------------------------------------------------
# Debian 13 ships Python 3.13. This matters: community.proxmox 2.0.0 needs ansible-core
# >= 2.17, which needs a Python 3.11+ controller — the reason this cannot run on Debian 11.
say "ansible venv at $VENV_DIR"
[ -d "$VENV_DIR" ] || python3 -m venv "$VENV_DIR"
"$VENV_DIR/bin/pip" install -q --upgrade pip wheel
# PyYAML is not optional: scripts/config-doctor.sh, redact-config.sh and
# with-proxmox-env.sh all parse config/*.yml with this interpreter before Ansible starts.
# netaddr is not optional either: every guest this platform creates gets its address from
# tasks/network/generate-ip.yml, which filters through ansible.utils.ipaddr — and that
# filter is a thin wrapper over netaddr. Without it the very first provisioning task of the
# very first app deploy fails with "Failed to import the required Python library (netaddr)".
# aioruckus drives a Ruckus Unleashed AP (roles/network-ruckus); its pin matches
# gate/requirements-dev.txt.
"$VENV_DIR/bin/pip" install -q "$ANSIBLE_CORE_SPEC" proxmoxer requests PyYAML netaddr aioruckus==0.49
say "$("$VENV_DIR/bin/ansible" --version | head -1)"
ANSIBLE_CORE_VERSION="$("$VENV_DIR/bin/python3" -c 'import ansible; print(ansible.__version__)')"
cred_set ANSIBLE_CORE_VERSION "$ANSIBLE_CORE_VERSION"

# -- repo clone -----------------------------------------------------------------
say "repo at $REPO_DIR"
git config --global --add safe.directory "$REPO_DIR" 2>/dev/null || true
if [ -d "$REPO_DIR/.git" ]; then
  git -C "$REPO_DIR" fetch --all -q
  git -C "$REPO_DIR" checkout -q "$REPO_BRANCH"
  git -C "$REPO_DIR" reset --hard -q "origin/${REPO_BRANCH}"
else
  git clone -q --branch "$REPO_BRANCH" "$REPO_URL" "$REPO_DIR"
fi
say "at $(git -C "$REPO_DIR" log --oneline -1)"

# -- the platform's own SSH identity --------------------------------------------
# A recovered key is an independent identity input, not a replacement generated to make
# a rehearsal pass. Refuse a mismatch with any existing target identity before authorizing
# anything on the PVE node. The early trap above has already protected the transient source.
if [ -n "$RECOVERY_SSH_KEY_PATH" ]; then
  [ -s "$RECOVERY_SSH_KEY_PATH" ] \
    || { echo "retained platform SSH key was not staged" >&2; exit 1; }
  recovery_public="$(ssh-keygen -y -P '' -f "$RECOVERY_SSH_KEY_PATH" 2>/dev/null)" \
    || { echo "retained platform SSH key must be readable without a passphrase" >&2; exit 1; }
  recovery_fingerprint="$(printf '%s\n' "$recovery_public" \
    | ssh-keygen -lf - -E sha256 | awk 'NR == 1 {print $2}')"
  [ -n "$recovery_fingerprint" ] \
    || { echo "could not fingerprint retained platform SSH key" >&2; exit 1; }
  if [ -e "$LAB_SSH_KEY" ] || [ -e "$LAB_SSH_KEY.pub" ]; then
    [ -f "$LAB_SSH_KEY" ] && [ -f "$LAB_SSH_KEY.pub" ] \
      || { echo "target platform SSH identity is incomplete" >&2; exit 1; }
    target_fingerprint="$(ssh-keygen -y -P '' -f "$LAB_SSH_KEY" 2>/dev/null \
      | ssh-keygen -lf - -E sha256 | awk 'NR == 1 {print $2}')"
    [ "$target_fingerprint" = "$recovery_fingerprint" ] \
      || { echo "retained platform SSH key does not match the target identity" >&2; exit 1; }
    say "retained platform SSH identity matches the target"
  else
    install -d -m 0700 -o rundeck -g rundeck "$(dirname "$LAB_SSH_KEY")"
    install -m 0600 -o rundeck -g rundeck "$RECOVERY_SSH_KEY_PATH" "$LAB_SSH_KEY"
    printf '%s %s\n' "$recovery_public" "$PLATFORM_KEY_COMMENT" > "$LAB_SSH_KEY.pub"
    chown rundeck:rundeck "$LAB_SSH_KEY.pub"
    chmod 0644 "$LAB_SSH_KEY.pub"
    say "installed the retained platform SSH identity without rotation"
  fi
fi
if [ ! -f "$LAB_SSH_KEY" ]; then
  if [ -f "$LAB_ETC/state/vault-mode" ] && [ -f "${LAB_SSH_KEY}.pub" ]; then
    # The absent private half is the expected post-cutover state. Generating a replacement
    # here would rotate the runner identity, strand every guest that trusts the old public
    # key, and overwrite the canonical Vaultwarden item during Key Storage staging below.
    say "platform SSH private key is held in Vaultwarden — preserving the existing public identity"
  else
    say "generating the platform SSH identity at $LAB_SSH_KEY"
    install -d -m 0700 -o rundeck -g rundeck "$(dirname "$LAB_SSH_KEY")"
    ssh-keygen -q -t ed25519 -N '' -C "$PLATFORM_KEY_COMMENT" -f "$LAB_SSH_KEY"
    chown rundeck:rundeck "$LAB_SSH_KEY" "${LAB_SSH_KEY}.pub"
    chmod 0600 "$LAB_SSH_KEY"
  fi
else
  say "platform SSH identity already present"
fi

# -- root SSH ------------------------------------------------------------------
# The Debian LXC template ships root with a locked password and no authorized_keys, so a
# container built purely over pct exec is unreachable over SSH. Install keys rather than
# setting a password: sshd's default is PermitRootLogin prohibit-password, which accepts
# a key and rejects a password, so no config change is needed. The platform key is included
# here as well as on every managed guest: Lab Status deliberately treats the runner as a
# managed guest, and its Ansible connection comes back to this address with LAB_SSH_KEY.
platform_ssh_pubkey=""
if [ -r "${LAB_SSH_KEY}.pub" ]; then
  platform_ssh_pubkey="$(cat "${LAB_SSH_KEY}.pub")"
fi
if [ -n "${SSH_PUBKEY:-}" ] || [ -n "$platform_ssh_pubkey" ]; then
  say "authorising root SSH keys (including the platform identity for self-status)"
  install -d -m 0700 -o root -g root /root/.ssh
  touch /root/.ssh/authorized_keys
  while IFS= read -r key; do
    [ -n "$key" ] || continue
    grep -qxF "$key" /root/.ssh/authorized_keys || echo "$key" >> /root/.ssh/authorized_keys
  done <<KEYS
${SSH_PUBKEY:-}
$platform_ssh_pubkey
KEYS
  chmod 0600 /root/.ssh/authorized_keys
  chown -R root:root /root/.ssh
  say "$(grep -c . /root/.ssh/authorized_keys) key(s) authorised"
  systemctl enable ssh >/dev/null 2>&1 || true
  systemctl restart ssh
else
  say "no SSH key supplied — root SSH will not work; use pct exec"
fi

# -- lab-run wiring -------------------------------------------------------------
# lab-run.sh itself SHIPS IN THE REPO and arrives via the clone — it is never installed
# onto the host by hand. What lives on the host is the one env file that tells it where
# the checkout, the venv and the tracked branch are, plus a symlink so every job step is
# a single `lab-run <playbook>` call with no path in it.
#
# This file configures runner paths and credentials. Jobs use this checkout as it
# stands; Reimport Jobs is the one path that updates it.
say "lab-run wiring at $LAB_ETC"
install -d -m 0755 "$LAB_ETC"
tls_env="$(mktemp)"
"$VENV_DIR/bin/python3" "$REPO_DIR/rundeck/preserve-tls-env.py" "$LAB_ETC/lab-run.env" > "$tls_env"
cat > "$LAB_ETC/lab-run.env" <<EOF
# Written by rundeck/bootstrap-rundeck.sh. Read by ansible/scripts/lab-run.sh.
# These are the only paths that live on this host; everything else comes from the repo.
LAB_REPO=$REPO_DIR
LAB_VENV=$VENV_DIR
LAB_BRANCH=$REPO_BRANCH
RUNDECK_URL=$RD_URL
RUNDECK_PROJECT=$RD_PROJECT
# 1 = run config-doctor before every job, so a missing key fails at the front door.
LAB_DOCTOR=1
# Dedicated identity generated above. lab-run exports it as
# ANSIBLE_PRIVATE_KEY_FILE for guest SSH and node-delegated pct/qm waits.
LAB_SSH_KEY=$LAB_SSH_KEY
EOF
cat "$tls_env" >> "$LAB_ETC/lab-run.env"
rm -f "$tls_env"
chmod 0644 "$LAB_ETC/lab-run.env"
install -d -m 0700 -o rundeck -g rundeck "$LAB_ETC/state"
ln -sfn "$REPO_DIR/ansible/scripts/lab-run.sh" /usr/local/bin/lab-run
say "installed /usr/local/bin/lab-run -> $REPO_DIR/ansible/scripts/lab-run.sh"

# -- collections ----------------------------------------------------------------
# Installed into the rundeck user's default collections path so jobs resolve them with no
# ANSIBLE_COLLECTIONS_PATH set. Versions come from the repo, which is the single source of truth.
say "collections from ansible/requirements.yml"
install -d -o rundeck -g rundeck /var/lib/rundeck/.ansible
sudo -u rundeck HOME=/var/lib/rundeck \
  "$VENV_DIR/bin/ansible-galaxy" collection install \
  -r "$REPO_DIR/ansible/requirements.yml" >/dev/null
sudo -u rundeck HOME=/var/lib/rundeck \
  "$VENV_DIR/bin/ansible-galaxy" collection list 2>/dev/null \
  | grep -E 'ansible.posix|community.proxmox|ansible.utils|community.docker|community.general' \
  | sed 's/^/    /'

# -- ownership + service --------------------------------------------------------
# config/ is created here, owned by rundeck: Configure App writes into it as the job
# user, and it must survive `git reset --hard` (it is gitignored, so it does).
install -d -o rundeck -g rundeck -m 0750 "$REPO_DIR/config" "$REPO_DIR/config/apps" \
  "$REPO_DIR/config/.generated" "$REPO_DIR/config/.backups" "$REPO_DIR/config/apps/.backups" \
  "$REPO_DIR/artifacts"
chown -R rundeck:rundeck "$REPO_DIR" "$VENV_DIR" /var/lib/rundeck/.ansible
systemctl enable rundeckd >/dev/null 2>&1 || true
systemctl restart rundeckd

# A JDK upgraded under a running rundeckd makes every job fail until it restarts; the
# timer installed here restarts it once no execution is running. The checkout and venv
# belong to the rundeck account by now, so a root timer is installed only from a fresh
# root-owned clone, never from them. A rerun changes nothing.
say "rundeckd restart after Java upgrades"
rjr_src="$(mktemp -d)"
git clone -q --depth 1 --branch "$REPO_BRANCH" "$REPO_URL" "$rjr_src"
rjr_files="$rjr_src/ansible/files/runner"
rjr_script_change="$(install -Cv -m 0755 -o root -g root "$rjr_files/rundeckd-java-restart.sh" /usr/local/sbin/rundeckd-java-restart)"
rjr_unit_change="$(install -Cv -m 0644 -o root -g root \
  "$rjr_files/rundeckd-java-restart.service" "$rjr_files/rundeckd-java-restart.timer" /etc/systemd/system/)"
rm -rf "$rjr_src"
rjr_timer=rundeckd-java-restart.timer
if [ -n "$rjr_unit_change" ]; then
  systemctl daemon-reload
fi
if [ -n "$rjr_script_change$rjr_unit_change" ] \
    || ! systemctl is-enabled --quiet "$rjr_timer" \
    || ! systemctl is-active --quiet "$rjr_timer"; then
  systemctl enable --now "$rjr_timer" >/dev/null 2>&1
  say "rundeckd Java restart hook: changed"
else
  say "rundeckd Java restart hook: unchanged"
fi
GUEST

# ── Author the config ──────────────────────────────────────────────────────────
# The direct answer to "nothing creates config/". Everything discoverable was discovered
# above; what remains genuinely needs a human, and each answer also reads an environment
# variable so the scripted path stays non-interactive.
log "Author config/"

CONFIG_PROXMOX="$REPO_DIR/config/proxmox.yml"
CONFIG_INFRA="$REPO_DIR/config/infrastructure.yml"

# An existing runner config wins over LAB_CONFIG_DIR unless FORCE_CONFIG=1, so a rerun
# never silently replaces what the lab is running on.
if ct_file_exists "$CONFIG_PROXMOX" && ct_file_exists "$CONFIG_INFRA" && [ "${FORCE_CONFIG:-0}" != "1" ]; then
  info "config/proxmox.yml and config/infrastructure.yml already exist — leaving them alone"
  if [ -n "$LAB_CONFIG_DIR" ]; then
    info "nothing was copied from $LAB_CONFIG_DIR; FORCE_CONFIG=1 replaces them from it"
  else
    info "re-author them with FORCE_CONFIG=1"
  fi
elif [ -n "$LAB_CONFIG_DIR" ]; then
  info "taking config/ from $LAB_CONFIG_DIR; supplied values are kept"
  intake_config_dir
else
  # Default the lab's guest network to the container's own network. In the overwhelmingly
  # common single-subnet homelab that is simply correct, and where it is not, the prompt
  # is right there.
  DEFAULT_CIDR="$(net_addr "$CT_IP")"

  info "answer the lab and first-owner questions; everything else was discovered"
  ask LAB_DOMAIN      "Lab domain (apps are published as <app>.<domain>)"     ""
  ask VAULTWARDEN_OWNER_EMAIL "First Vaultwarden owner email"                 ""
  ask VAULTWARDEN_AUTOMATION_EMAIL "Dedicated automation account email"       "homelab-infra@$LAB_DOMAIN"
  ask LAB_NET_CIDR    "Guest network CIDR"                                    "$DEFAULT_CIDR"
  # Masked to its network address, because the answer is a SUBNET and an operator naturally
  # types the address they are thinking of: a host address with its /20 was answered live on
  # 2026-08-24 and would have been written verbatim into networks.default.cidr and into
  # Caddy's internal_cidrs, the matcher that decides who may reach an internal app. The
  # allocator masks with strict=False and would not have noticed; the file would have been
  # wrong for every later reader.
  LAB_NET_CIDR_TYPED="$LAB_NET_CIDR"
  LAB_NET_CIDR="$(net_addr "$LAB_NET_CIDR")"
  [ "$LAB_NET_CIDR" = "$LAB_NET_CIDR_TYPED" ] \
    || info "$LAB_NET_CIDR_TYPED is an address in $LAB_NET_CIDR — recording the network"
  ask LAB_NET_GATEWAY "Guest network gateway"                                 "$CT_GW"
  ask LAB_NET_DNS     "DNS server for guests"                                 "$CT_GW"
  ask LAB_TIMEZONE    "Timezone for guests"                                   "$NODE_TZ"
  # ── Two bands, asked as ADDRESSES ────────────────────────────────────────────
  # The platform already resolves which named network a guest belongs on from its SCOPE:
  # `shared` for what catalog/applications.yml marks `scope: lab`, the estate's own
  # network for everything else (ansible/tasks/network/resolve-network.yml). That
  # resolution is advisory — it applies only where config/proxmox.yml declares a network
  # of that name — so a lab that declares neither is flat and behaves as it always did.
  #
  # Declaring both bands NOW, inside one flat subnet, is what makes segmenting later a
  # non-event: the addresses do not move. A guest allocated into the estate band today
  # keeps its address when that band becomes a VLAN, because the only keys that change are
  # the band's own cidr/gateway/vlan. Deferring the split means renumbering every guest.
  #
  # Asked as ADDRESSES, not as offsets. `ip_offset` is an index into the whole host range
  # and only coincides with the last octet at a /24: at a /20 an offset of 10 is
  # <net>.0.10, so a runner at <runner-ip>/20 produced a first guest at <net>.0.10 —
  # correct, documented in config.example/proxmox.yml, and still a surprise. An address is
  # unambiguous at any prefix length, and the offsets are derived from it below.
  DEFAULT_ESTATE="$(printf '%s' "$LAB_DOMAIN" | cut -d. -f1 | tr 'A-Z' 'a-z' \
    | sed 's/[^a-z0-9-]/-/g; s/^-*//; s/-*$//')"
  [ -n "$DEFAULT_ESTATE" ] || DEFAULT_ESTATE=lab
  ask LAB_ESTATE      "Estate name for $LAB_DOMAIN (names its apps' network, later its VLAN)" "$DEFAULT_ESTATE"
  # The same rule config-doctor.sh and rundeck/render-job.py enforce on an estate name.
  printf '%s' "$LAB_ESTATE" | grep -qE '^[a-z0-9][a-z0-9-]*$' \
    || die "estate names become instance-name segments: lowercase letters, digits and hyphens only (got '$LAB_ESTATE')"
  [ "$LAB_ESTATE" != "shared" ] || die "'shared' is the reserved name of the lab-wide band; name the estate after itself"

  # A scripted bootstrap that answered the old offset question still gets what it asked
  # for: it becomes the shared band's start address rather than being ignored silently.
  if [ -z "${LAB_SHARED_START:-}" ] && [ -n "${LAB_IP_OFFSET:-}" ]; then
    LAB_SHARED_START="$(net_host "$LAB_NET_CIDR" "$LAB_IP_OFFSET")"
    info "LAB_IP_OFFSET=$LAB_IP_OFFSET reads as shared band start $LAB_SHARED_START"
  fi
  # The runner is itself a lab-wide service, so its own address is the honest default for
  # the band it belongs to — the operator already chose it as CT_IP.
  ask LAB_SHARED_START "First address for lab-wide services (Caddy, vault, PBS, Ntfy, metrics, cluster)" "${CT_IP%%/*}"
  # Default gap of 32: the shared band is capped at the gap, and the baseline lab-scoped
  # set is already about ten guests — the runner, Caddy, Vaultwarden, Ntfy, PBS, Uptime
  # Kuma, the metrics stack and three cluster nodes.
  ask LAB_ESTATE_START "First address for $LAB_ESTATE's own apps" \
    "$(net_host "$LAB_NET_CIDR" "$(( $(addr_int "$LAB_SHARED_START") - $(addr_int "$(net_addr "$LAB_NET_CIDR")") + 32 ))")"

  LAB_NET_BASE="$(addr_int "$(net_addr "$LAB_NET_CIDR")")"
  LAB_NET_SIZE=$(( 1 << (32 - ${LAB_NET_CIDR##*/}) ))
  LAB_SHARED_OFFSET=$(( $(addr_int "$LAB_SHARED_START") - LAB_NET_BASE ))
  LAB_ESTATE_OFFSET=$(( $(addr_int "$LAB_ESTATE_START") - LAB_NET_BASE ))
  for __band in "$LAB_SHARED_START:$LAB_SHARED_OFFSET" "$LAB_ESTATE_START:$LAB_ESTATE_OFFSET"; do
    [ "${__band##*:}" -ge 0 ] && [ "${__band##*:}" -lt "$LAB_NET_SIZE" ] \
      || die "${__band%%:*} is not inside $LAB_NET_CIDR"
  done
  # Ordered, because the shared band is capped at the gap to the estate band: without an
  # order there is no gap to cap, and allocation would walk out of one band into the other
  # the moment the first filled up.
  [ "$LAB_ESTATE_OFFSET" -gt "$LAB_SHARED_OFFSET" ] \
    || die "the estate band must start above the shared band ($LAB_ESTATE_START is not above $LAB_SHARED_START)"
  LAB_SHARED_MAX=$(( LAB_ESTATE_OFFSET - LAB_SHARED_OFFSET ))
  info "shared band: $LAB_SHARED_START .. $(net_host "$LAB_NET_CIDR" "$(( LAB_ESTATE_OFFSET - 1 ))") ($LAB_SHARED_MAX addresses)"
  info "$LAB_ESTATE band: $LAB_ESTATE_START .. $(net_host "$LAB_NET_CIDR" "$(( LAB_NET_SIZE - 2 ))")"
  info "both bands sit in $LAB_NET_CIDR today; giving one its own cidr/gateway/vlan later moves no guest"
  # The cap is what keeps the bands apart, so a band too small to hold its own services
  # fails later at allocation, not here. Say so now, while the answer is still cheap.
  [ "$LAB_SHARED_MAX" -ge 12 ] || warn "the shared band holds only $LAB_SHARED_MAX addresses; the baseline lab-wide set is about ten guests (runner, Caddy, Vaultwarden, Ntfy, PBS, Uptime Kuma, metrics, three cluster nodes) — raise the estate band's start, or raise networks.shared.max_hosts later"

  info "provider choices — each may be 'none'"
  ask LAB_REVERSE_PROXY "Reverse proxy (caddy | nginx | none)"                "caddy"
  if [ "$LAB_REVERSE_PROXY" = "caddy" ]; then
    LAB_ACME_DNS_PROVIDER=cloudflare
    info "Caddy ACME DNS provider = cloudflare"
    ask_secret CLOUDFLARE_API_TOKEN "Cloudflare API token (Zone Read + DNS Edit for the lab zone)"
  fi
  ask LAB_SSO           "SSO (authentik | none)"                              "authentik"
  ask LAB_NOTIFICATIONS "Notifications (ntfy | gotify | discord | none)"      "ntfy"
  ask LAB_DNS           "DNS provider (pihole | adguard | opnsense | none)"   "none"
  if [ "$LAB_DNS" != "none" ]; then
    ask LAB_DNS_HOST    "DNS provider address (it is usually not a guest we created)" "$CT_GW"
    ask_dns_credential
  fi
  ask LAB_BACKUP_PATH   "PBS datastore path"                                  "/mnt/backup"
  ask_mail_config

  # The platform's public key, read back out of the container it was generated in.
  LAB_SSH_PUBKEY="$(in_ct cat "${LAB_SSH_KEY}.pub" 2>/dev/null || true)"
  [ -n "$LAB_SSH_PUBKEY" ] || die "the platform SSH key was not generated at ${LAB_SSH_KEY}.pub"

  # Every cluster node's address, as YAML lines ready to nest under `nodes:`. A single-node
  # install still reports itself here, so there is no special case. If the query fails,
  # fall back to this node alone — register-nodes.yml also falls back to api_host.
  PVE_NODE_MAP="$(pve_node_pairs | sed -n 's/^\([^ ]*\) \(.*\)$/    \1: "\2"/p')"
  if [ -z "$PVE_NODE_MAP" ]; then
    PVE_NODE_MAP="    ${PVE_NODE}: \"${PVE_API_HOST}\""
    warn "could not read /cluster/status — recording only this node in proxmox.nodes"
  fi
  info "cluster nodes:"
  printf '%s\n' "$PVE_NODE_MAP" | sed 's/^    /        /'

  STAGE="$(newtmp)"

  # NOTE the absent api_token_secret. That is the point: the secret is minted below and
  # written to Key Storage, and with-proxmox-env.sh and load-user-vars.yml read
  # PROXMOX_API_TOKEN from the environment instead. This file carries shape, not secret,
  # which is what lets Get Config hand it around and lets a human read it in review.
  cat > "$STAGE/proxmox.yml" <<EOF
---
# Proxmox connection and global network config.
#
# Written by rundeck/bootstrap-rundeck.sh on $(date -Is) from what the node
# could discover plus the prompts it could not. Safe to edit by hand.
#
# There is deliberately NO api_token_secret here. The token is minted by the bootstrap
# script and stored in Rundeck Key Storage; the platform
# reads it from PROXMOX_API_TOKEN. Keeping shape and secret apart is what lets this file
# be read, diffed, copied and reviewed.

proxmox:
  api_host: "$PVE_API_HOST"
  api_port: 8006
  node: "$PVE_NODE"
  api_user: "$PVE_USER"
  api_token_id: "$PVE_TOKEN_NAME"
  # api_token_secret: supplied as the PROXMOX_API_TOKEN environment variable

  # Storage every guest this platform creates lands on. Discovered above as the first
  # active storage advertising content type 'rootdir' — the type a container rootfs needs.
  # Lab-wide on purpose: which pool holds a guest is a fact about this node, not about the
  # app, so no app-default pins it. An app that genuinely needs its own pool sets
  # proxmox.disk_volume.storage (LXC) or proxmox.vm.storage (VM) in its instance file.
  storage: "$CT_STORAGE"

  # The container template every native LXC and stack host is created from: the one this
  # script ensured on the node for the runner above. Without it the repository fallback in
  # ansible/vars/homelabinfra-defaults.yml applies, and nothing downloads that template.
  lxc:
    ostemplate: "${TEMPLATE_STORAGE}:vztmpl/${TEMPLATE}"

  # Node name -> address, for every node in the cluster. The provisioning tasks reach
  # node-local pct/qm over SSH with \`delegate_to: <node name>\`, and a Proxmox node name is
  # not resolvable on its own: the dynamic inventory gives nodes no ansible_host, and a
  # resolver has no reason to know them. tasks/proxmox/register-nodes.yml turns this map
  # into addressable hosts. Discovered from \`pvesh get /cluster/status\`.
  nodes:
$PVE_NODE_MAP

# Named networks. A guest's network follows from its SCOPE, resolved by
# ansible/tasks/network/resolve-network.yml:
#
#   scope: lab in catalog/applications.yml, or a stack with shared: true
#                       -> the network named 'shared'
#   anything else       -> the network named after its estate, or the name that estate
#                          declares as its own 'network:' in infrastructure.yml
#   neither declared    -> 'default', below
#
# Both bands are declared from the start, inside ONE flat subnet, at the two addresses you
# gave. Nothing about the wire changes: same bridge, same VLAN, same gateway, one broadcast
# domain. What changes is that a lab-wide service and an estate app are addressed out of
# different bands from the first deploy, so segmenting later is an edit to two blocks below
# rather than a renumbering of every guest that already exists.
#
# ONE NETWORK PER VLAN. The tag, the subnet and the gateway travel together, which is what
# makes 'which network' and 'which VLAN' the same question. This platform does not create
# the VLAN, the bridge, the routes or the firewall rules that let the shared network reach
# each estate - that is your router's job, exactly like the gateway and the DHCP range this
# platform already refuses to own. Declare here only what already exists on the wire.
networks:
  default:
    cidr: "$LAB_NET_CIDR"
    gateway: "$LAB_NET_GATEWAY"
    dns_servers:
      - "$LAB_NET_DNS"
    bridge: "$CT_BRIDGE"
    vlan: $CT_VLAN            # 0 = untagged
    # The fallback band, for a guest whose scope resolves to neither name below. Set to
    # the shared band's start so that fallback is the conservative answer.
    #
    # ip_offset is an index into this network's whole host range, NOT a last octet. At a
    # /24 the two read the same; at a /20 an offset of 10 is <net>.0.10. This one is
    # $LAB_SHARED_START.
    ip_offset: $LAB_SHARED_OFFSET

  # ── The two bands ────────────────────────────────────────────────────────────
  # Keys not repeated here are INHERITED from 'default' above (generate-ip.yml merges
  # default under the selected network), so each band carries only what differs. Today
  # that is one number each; after segmentation it is a cidr, a gateway and a vlan.

  # Lab-wide services: what catalog/applications.yml marks 'scope: lab' — the TLS edge,
  # the vault, PBS, Ntfy, the metrics stack, the cluster — plus any stack declaring
  # 'shared: true'. The runner belongs here too; it drives every estate.
  #
  # max_hosts stops allocation at the estate band rather than walking into it. Raise or
  # remove it when this band gets a subnet of its own.
  shared:
    ip_offset: $LAB_SHARED_OFFSET     # $LAB_SHARED_START
    max_hosts: $LAB_SHARED_MAX

  # This estate's own applications. Named after the estate, which is the convention
  # resolve-network.yml expects; an estate whose VLAN is not called after it sets
  # domains.$LAB_ESTATE.network in config/infrastructure.yml to point elsewhere.
  $LAB_ESTATE:
    ip_offset: $LAB_ESTATE_OFFSET     # $LAB_ESTATE_START

  # ── Segmenting later ─────────────────────────────────────────────────────────
  # When the VLANs exist on your switch and router, give each band its own three keys and
  # nothing else moves — a guest already deployed keeps the address it was allocated:
  #
  #   shared:
  #     cidr: "10.10.13.0/24"
  #     gateway: "10.10.13.1"
  #     dns_servers: ["10.10.13.1"]
  #     vlan: 13
  #     ip_offset: 10
  #     # max_hosts: drop it — the band now owns its whole subnet
  #
  # A SECOND estate is two additions: a 'domains.<name>' entry in infrastructure.yml and
  # a network named after it here.
  #
  #   foxglove:
  #     cidr: "10.10.21.0/24"
  #     gateway: "10.10.21.1"
  #     dns_servers: ["10.10.21.1"]
  #     vlan: 21
  #     ip_offset: 10

ansible:
  ssh_user: root
  ssh_public_key: "$LAB_SSH_PUBKEY"
  timezone: "$LAB_TIMEZONE"
EOF

  {
    cat <<EOF
---
# Platform service role declarations — provider choices and instance names only.
# Endpoints and tokens are written by bootstrap into config/.generated/facts.yml.
#
# Written by rundeck/bootstrap-rundeck.sh on $(date -Is). Safe to edit by hand.

domain: "$LAB_DOMAIN"

# One NAMED estate, so its applications have a network to resolve to. An estate is a
# separate domain scope: its own domain, its own SSO, its own applications; only what
# catalog/applications.yml marks 'scope: lab' is shared across estates.
#
# Naming it changes nothing else while there is one. Instance names stay '<app>' — the
# '<app>-<estate>' form starts at TWO estates — and resolve-estate.yml treats the default
# estate exactly as it treats the plain 'domain:' scalar above. What the name buys today
# is config/proxmox.yml's '$LAB_ESTATE' network: without it, an estate app resolves to
# 'default' and both bands collapse into one.
#
# A second estate is added here with its own domain and 'default: true' moved or kept
# deliberately, plus a network named after it in config/proxmox.yml.
domains:
  $LAB_ESTATE:
    domain: "$LAB_DOMAIN"
    default: true

reverse_proxy:
  provider: $LAB_REVERSE_PROXY
EOF
    if [ "$LAB_REVERSE_PROXY" != "none" ]; then
      echo "  instance: $LAB_REVERSE_PROXY"
      echo "  internal_cidrs:"
      echo "    - \"$LAB_NET_CIDR\""
    fi
    if [ "$LAB_REVERSE_PROXY" = "caddy" ]; then
      echo "  dns_challenge:"
      echo "    provider: $LAB_ACME_DNS_PROVIDER"
      echo "    # Resolvers default to the Caddy guest's configured DNS servers."
      echo "    # SOA discovery still needs the public zone's SOA with propagation checks off."
      echo "    # Override resolvers only through a supported, reachable DNS path."
    fi
    cat <<EOF

sso:
  provider: $LAB_SSO
EOF
    [ "$LAB_SSO" != "none" ] && echo "  instance: $LAB_SSO"
    cat <<EOF

notifications:
  provider: $LAB_NOTIFICATIONS
EOF
    [ "$LAB_NOTIFICATIONS" != "none" ] && echo "  instance: $LAB_NOTIFICATIONS"
    cat <<EOF

dns:
  provider: $LAB_DNS
EOF
    [ "$LAB_DNS" != "none" ] && echo "  host: ${LAB_DNS_HOST}"
    cat <<EOF

backups:
  datastore_path: "$LAB_BACKUP_PATH"

# vaultwarden.admin_token is produced by bootstrap step 1, not authored here.
vaultwarden:
  instance: vaultwarden
  owner_email: "$VAULTWARDEN_OWNER_EMAIL"
  automation_email: "$VAULTWARDEN_AUTOMATION_EMAIL"
EOF
    write_mail_config
  } > "$STAGE/infrastructure.yml"

  push_file "$STAGE/proxmox.yml"        "$CONFIG_PROXMOX" 0640
  push_file "$STAGE/infrastructure.yml" "$CONFIG_INFRA"   0640
  in_ct chown rundeck:rundeck "$CONFIG_PROXMOX" "$CONFIG_INFRA"
  info "wrote config/proxmox.yml and config/infrastructure.yml"
fi

# Every guest is created with config's ansible.ssh_public_key and lab-run connects with
# $LAB_SSH_KEY, so the two must be one identity before anything is deployed. A supplied
# config keeps its key; a different runner key means the retained private key was not
# given to this rebuild.
LAB_SSH_PUBKEY="$(in_ct cat "${LAB_SSH_KEY}.pub" 2>/dev/null || true)"
[ -n "$LAB_SSH_PUBKEY" ] || die "the platform SSH key was not generated at ${LAB_SSH_KEY}.pub"
if ! in_ct "$VENV_DIR/bin/python3" "$REPO_DIR/rundeck/config-intake.py" same-key \
     "$CONFIG_PROXMOX" "$LAB_SSH_PUBKEY"; then
  die "config/proxmox.yml's ansible.ssh_public_key is not the runner's platform key (${LAB_SSH_KEY}.pub), so guests would refuse the runner. Nothing has been deployed and the configured key was kept. The runner keeps the key it already holds, so either destroy runner container $VMID and re-run with PLATFORM_SSH_KEY_FILE=<the retained private key for that public key>, which a new runner adopts, or remove ansible.ssh_public_key${LAB_CONFIG_DIR:+ from $LAB_CONFIG_DIR/proxmox.yml} and re-run with FORCE_CONFIG=1 to use the new key."
fi

# Resolve the enrollment metadata on both fresh and converged runs. These values are
# identifiers, not credentials. The master passwords are generated later, in the Seed
# phase, and recorded in $CRED_FILE; see "Vaultwarden master passwords" below.
LAB_DOMAIN="$(in_ct "$VENV_DIR/bin/python3" -c 'import sys,yaml; print((yaml.safe_load(open(sys.argv[1])) or {}).get("domain", ""))' "$CONFIG_INFRA")"
# Never enroll an environment override that the owning UI job cannot reproduce.
if [ "$DEPLOY_VAULTWARDEN" = "1" ]; then
  VAULT_IDENTITIES="$(in_ct env \
    VAULTWARDEN_OWNER_EMAIL="${VAULTWARDEN_OWNER_EMAIL:-}" \
    VAULTWARDEN_AUTOMATION_EMAIL="${VAULTWARDEN_AUTOMATION_EMAIL:-}" \
    "$VENV_DIR/bin/python3" "$REPO_DIR/ansible/scripts/vaultwarden-identities.py" \
    --lines "$CONFIG_INFRA")" || die "Vaultwarden identity conflict; enrollment has not run"
  VAULTWARDEN_OWNER_EMAIL="${VAULT_IDENTITIES%%$'\n'*}"
  VAULTWARDEN_AUTOMATION_EMAIL="${VAULT_IDENTITIES#*$'\n'}"
else
  VAULTWARDEN_OWNER_EMAIL="${VAULTWARDEN_OWNER_EMAIL:-$(in_ct "$VENV_DIR/bin/python3" -c 'import sys,yaml; print(((yaml.safe_load(open(sys.argv[1])) or {}).get("vaultwarden") or {}).get("owner_email", ""))' "$CONFIG_INFRA")}"
  VAULTWARDEN_AUTOMATION_EMAIL="${VAULTWARDEN_AUTOMATION_EMAIL:-$(in_ct "$VENV_DIR/bin/python3" -c 'import sys,yaml; print(((yaml.safe_load(open(sys.argv[1])) or {}).get("vaultwarden") or {}).get("automation_email", ""))' "$CONFIG_INFRA")}"
  [ -n "$VAULTWARDEN_AUTOMATION_EMAIL" ] || VAULTWARDEN_AUTOMATION_EMAIL="homelab-infra@$LAB_DOMAIN"
fi
in_ct sh -c "grep -q '^BW_SERVER=' '$LAB_ETC/lab-run.env' || printf '%s\\n' 'BW_SERVER=https://vaultwarden.$LAB_DOMAIN' >> '$LAB_ETC/lab-run.env'"

# A converged pre-cutover rerun keeps the authored provider choice, but still needs
# its temporary credential to reconcile Caddy and restage Key Storage. The guided
# bootstrap currently knows how to collect Cloudflare's option schema; manually
# authored providers retain their own options and use their normal recovery path.
LAB_REVERSE_PROXY="${LAB_REVERSE_PROXY:-$(in_ct "$VENV_DIR/bin/python3" -c 'import sys,yaml; print(((yaml.safe_load(open(sys.argv[1])) or {}).get("reverse_proxy") or {}).get("provider", "none"))' "$CONFIG_INFRA")}"
LAB_ACME_DNS_PROVIDER="${LAB_ACME_DNS_PROVIDER:-$(in_ct "$VENV_DIR/bin/python3" -c 'import sys,yaml; d=yaml.safe_load(open(sys.argv[1])) or {}; print((((d.get("reverse_proxy") or {}).get("dns_challenge") or {}).get("provider", "")))' "$CONFIG_INFRA")}"
if [ "$DEPLOY_VAULTWARDEN" = "1" ] \
   && ! ct_file_exists "$LAB_ETC/state/vault-mode" \
   && [ "$LAB_REVERSE_PROXY" = "caddy" ] \
   && [ "$LAB_ACME_DNS_PROVIDER" = "cloudflare" ] \
   && [ -z "${CLOUDFLARE_API_TOKEN:-}" ]; then
  ask_secret CLOUDFLARE_API_TOKEN \
    "Cloudflare API token (Zone Read + DNS Edit for the lab zone)"
fi

# The same for the DNS record-wiring credential: the authored provider choice survives a
# rerun, the Seed file may not, and the FIRST app deploy asserts the credential.
LAB_DNS="${LAB_DNS:-$(in_ct "$VENV_DIR/bin/python3" -c 'import sys,yaml; print(((yaml.safe_load(open(sys.argv[1])) or {}).get("dns") or {}).get("provider", "none"))' "$CONFIG_INFRA")}"
# A seed file carrying `dns` supplies it instead: lab-run reads seed.json in Seed mode.
if [ "$LAB_DNS" != "none" ] \
   && ! ct_file_exists "$LAB_ETC/state/vault-mode" \
   && ! ct_file_exists "$LAB_DNS_ENV" \
   && [ -z "${LAB_DNS_API_KEY:-}" ]; then
  if seed_has dns; then
    info "the DNS provider credential comes from $SEED_FILE"
  else
    ask_dns_credential
  fi
fi

# ── Describe the runner as an instance ─────────────────────────────────────────
# The runner is a guest this platform now manages, so it gets an instance file like any
# other. Nothing deploys from it — the script owns the runner's creation, because it must:
# it runs before any of this exists. What this records is the description that used to
# exist only as a comment in a backlog document.
log "Describe the runner"
CONFIG_RUNNER="$REPO_DIR/config/apps/rundeck.yml"
# Refresh actual resources after creation/convergence. Identity and network fields
# also come from current PVE, never from unapplied environment overrides or pending
# settings. Retain every unrelated user-owned instance answer.
RUNNER_CONF="$(pct config "$VMID" --current 1)"
RESOLVED_SIZING="$(runner_sizing "$RUNNER_CONF" "" "" "" "")"
IFS=$'\t' read -r CT_CORES CT_MEMORY CT_SWAP CT_DISK <<<"$RESOLVED_SIZING"
in_ct "$VENV_DIR/bin/python3" - "$CONFIG_RUNNER" "$VMID" "$PVE_NODE" \
  "$CT_CORES" "$CT_MEMORY" "$CT_DISK" "$RD_PORT" "$REPO_DIR" "$VENV_DIR" "$RUNNER_CONF" <<'PY'
import os
from pathlib import Path
import sys
import tempfile
import yaml

path, vmid, node, cores, memory, disk, port, checkout, venv, raw = sys.argv[1:]
conf = dict(line.split(': ', 1) for line in raw.splitlines() if ': ' in line)
net = dict(item.split('=', 1) for item in conf['net0'].split(',') if '=' in item)
observed = {
    'vmid': int(vmid), 'hostname': conf['hostname'], 'node': node,
    'cores': int(cores), 'memory': int(memory), 'disk': float(disk),
    'storage': conf['rootfs'].split(':', 1)[0],
    'ip': net['ip'], 'gateway': net.get('gw', ''),
    'bridge': net['bridge'], 'vlan': int(net.get('tag', 0)),
}
path = Path(path)
existing = yaml.safe_load(path.read_text()) if path.exists() else None
config = {} if existing is None else existing
if not isinstance(config, dict):
    sys.exit('runner instance must be a mapping; refusing to overwrite it')
for section in ('proxmox', 'app', 'routing'):
    if section not in config:
        config[section] = {}
    if not isinstance(config[section], dict):
        sys.exit(f'runner instance {section} must be a mapping; refusing to overwrite it')
config['proxmox'].update(observed)
for key, value in {'port': int(port), 'service_name': 'rundeckd',
                   'checkout_path': checkout, 'venv_path': venv}.items():
    config['app'].setdefault(key, value)
config['routing'].setdefault('identity', 'none')
# Do not rewrite a semantically unchanged file, including its comments/formatting.
if path.exists() and yaml.safe_load(path.read_text()) == config:
    sys.exit(0)
path.parent.mkdir(parents=True, exist_ok=True)
fd, temporary = tempfile.mkstemp(dir=path.parent, prefix='.rundeck-')
try:
    with os.fdopen(fd, 'w') as stream:
        stream.write('# Runner self-description; guest facts are refreshed by bootstrap.\n')
        yaml.safe_dump(config, stream, sort_keys=False)
    os.chmod(temporary, 0o640)
    os.replace(temporary, path)
finally:
    if os.path.exists(temporary):
        os.unlink(temporary)
PY
in_ct chown rundeck:rundeck "$CONFIG_RUNNER"
info "verified config/apps/rundeck.yml against the current guest"

# The provisioning tasks delegate node-local pct/qm waits over SSH. Authorize
# the current platform key on every online member, preserving PVE's shared-file
# symlink and every unrelated authorized key.
log "Authorize the automation runner on the Proxmox cluster"
LAB_SSH_PUBKEY="$(in_ct cat "${LAB_SSH_KEY}.pub" 2>/dev/null || true)"
[ -n "$LAB_SSH_PUBKEY" ] || die "the platform SSH key was not generated at ${LAB_SSH_KEY}.pub"

authorize_pve_key() {
  local pubkey="$1" comment="$2" requested="${3:-/root/.ssh/authorized_keys}"
  local auth_file tmp
  install -d -m 0700 "$(dirname "$requested")"
  if [ -L "$requested" ]; then auth_file="$(readlink -f "$requested")"; else auth_file="$requested"; fi
  [ -n "$auth_file" ] || return 1
  if [ ! -e "$auth_file" ]; then touch "$auth_file"; fi
  tmp="$(mktemp)"
  awk -v want="$comment" '
    {
      comment = ""
      if (NF >= 3) { comment = $3; for (i = 4; i <= NF; i++) comment = comment " " $i }
      if (comment != want) print
    }
  ' "$auth_file" > "$tmp"
  printf '%s\n' "$pubkey" >> "$tmp"
  if cmp -s "$tmp" "$auth_file"; then
    printf '    platform key already current\n'
  else
    # pmxcfs owns permissions on /etc/pve/priv; write through the existing
    # symlink rather than replacing it with a node-local file.
    case "$auth_file" in
      */etc/pve/priv/authorized_keys) cat "$tmp" > "$auth_file" ;;
      *) install -m 0600 -o root -g root "$tmp" "$auth_file" ;;
    esac
    printf '    platform key authorized; unrelated keys preserved\n'
  fi
  rm -f "$tmp"
}

authorize_pve_key "$LAB_SSH_PUBKEY" "$PLATFORM_KEY_COMMENT"
PVE_SSH_MEMBERS="$(pvesh get /cluster/status --output-format json | python3 -c '
import json,sys
for row in json.load(sys.stdin):
    if row.get("type") == "node" and row.get("online") and row.get("ip"):
        print(row["name"], row["ip"])
')"
[ -n "$PVE_SSH_MEMBERS" ] || die "no online cluster nodes discovered for runner SSH"
while read -r member address; do
  [ "$member" != "$PVE_NODE" ] || continue
  info "authorize runner on $member"
  {
    declare -f authorize_pve_key
    printf '\nauthorize_pve_key %q %q\n' "$LAB_SSH_PUBKEY" "$PLATFORM_KEY_COMMENT"
  } | ssh -o BatchMode=yes -o ConnectTimeout=10 -o HostKeyAlias="$member" \
    -o UserKnownHostsFile="/etc/pve/nodes/$member/ssh_known_hosts" "root@$address" bash -s
done <<< "$PVE_SSH_MEMBERS"


# ── Proxmox credential ─────────────────────────────────────────────────────────
# Node root can issue the platform's credential, so nothing here asks a human for one.
log "Proxmox credential"

# The privilege set is derived from what the playbooks actually call:
#   VM.*                LXC and VM create / configure / power / destroy / clone / snapshot
#                       (tasks/proxmox/lxc-create.yml, vm-create.yml, vm-clone.yml),
#                       VM.Audit for the dynamic inventory and Lab Status
#   Datastore.*         rootfs and disk allocation, template download (pveam), and
#                       Datastore.Allocate to register PBS as a storage backend
#                       (tasks/bootstrap/configure-pbs.yml)
#   Sys.Audit/Modify    node facts, the bridge on a new NIC, and the cluster-level vzdump
#                       backup job configure-pbs.yml creates
#   SDN.*               bridge selection on PVE 8+
#   Pool.Audit          guest enumeration by the inventory plugin
#
# This is a real API-credential reduction from root@pam — no user, realm, permission or
# ACL management — but be clear-eyed: Sys.Modify at / is broad. It is required because
# creating a storage backend and a cluster backup job are cluster-configuration writes.
# The separate SSH identity authorized above still has the node-root command channel the
# existing pct/qm delegate tasks require; that is not a property of this API token.
PVE_PRIVS_WANTED="Datastore.Allocate,Datastore.AllocateSpace,Datastore.AllocateTemplate,Datastore.Audit,Pool.Audit,SDN.Audit,SDN.Use,Sys.Audit,Sys.Console,Sys.Modify,VM.Allocate,VM.Audit,VM.Backup,VM.Clone,VM.Config.CDROM,VM.Config.CPU,VM.Config.Cloudinit,VM.Config.Disk,VM.Config.HWType,VM.Config.Memory,VM.Config.Network,VM.Config.Options,VM.Console,VM.Migrate,VM.PowerMgmt,VM.Snapshot,VM.Snapshot.Rollback"

# The privilege VOCABULARY moves between PVE releases: SDN.* arrived in 8, VM.Monitor was
# removed in 9. `pveum role add` rejects the whole list on the first unknown name, so a
# hardcoded set makes this script version-locked, and a per-privilege fallback needs a new
# branch for every future change. Intersect with what THIS node accepts instead — the
# Administrator role holds every privilege the node knows, so it is the vocabulary itself.
PVE_PRIVS_SUPPORTED="$(pvesh get /access/roles/Administrator --output-format json 2>/dev/null \
  | tr ',' '\n' | tr -d '{}" ' | sed 's/:1$//' \
  | grep -E '^[A-Za-z]+\.[A-Za-z.]+$' || true)"

PVE_PRIVS=""
PVE_PRIVS_DROPPED=""
if [ -n "$PVE_PRIVS_SUPPORTED" ]; then
  for _priv in $(printf '%s' "$PVE_PRIVS_WANTED" | tr ',' ' '); do
    if printf '%s\n' "$PVE_PRIVS_SUPPORTED" | grep -qxF "$_priv"; then
      PVE_PRIVS="${PVE_PRIVS:+${PVE_PRIVS},}${_priv}"
    else
      PVE_PRIVS_DROPPED="${PVE_PRIVS_DROPPED:+${PVE_PRIVS_DROPPED} }${_priv}"
    fi
  done
  if [ -n "$PVE_PRIVS_DROPPED" ]; then
    warn "this PVE does not define: $PVE_PRIVS_DROPPED — dropped from $PVE_ROLE"
  fi
else
  warn "could not read this node's privilege vocabulary — requesting the full set"
  PVE_PRIVS="$PVE_PRIVS_WANTED"
fi
[ -n "$PVE_PRIVS" ] || die "no usable privileges resolved for role $PVE_ROLE"

# Creation provenance is node-root-private and records identities, never secrets.
# The helper is the source from the same checkout used by this bootstrap.
DC_HELPER="$TMPROOT/decommission-lab.py"
in_ct cat "$REPO_DIR/ansible/files/decommission/lab.py" > "$DC_HELPER"
record_created_pve_object() {
  python3 "$DC_HELPER" --node "$PVE_NODE" --record "$1" --identity "$2" \
    --source bootstrap-rundeck || die "could not record new Proxmox object provenance"
}

if pveum role list --output-format json 2>/dev/null | grep -q "\"roleid\":\"${PVE_ROLE}\""; then
  info "role $PVE_ROLE exists — updating its privileges"
  pveum role modify "$PVE_ROLE" --privs "$PVE_PRIVS" >/dev/null \
    || die "could not set privileges on role $PVE_ROLE"
else
  info "creating role $PVE_ROLE"
  pveum role add "$PVE_ROLE" --privs "$PVE_PRIVS" >/dev/null \
    || die "could not create role $PVE_ROLE"
  record_created_pve_object role "$PVE_ROLE"
fi

if pveum user list --output-format json 2>/dev/null | grep -q "\"userid\":\"${PVE_USER}\""; then
  info "user $PVE_USER exists"
else
  info "creating user $PVE_USER"
  pveum user add "$PVE_USER" --comment "homelab-infra platform automation" >/dev/null
  record_created_pve_object user "$PVE_USER"
fi

# Propagating from / is what lets the platform create guests on any node and allocate on
# any storage without this script having to enumerate them.
# Record only a newly created exact ACL edge; rerun never adopts an existing edge.
ACL_WAS_PRESENT="$(pvesh get /access/acl --output-format json | python3 -c '
import json,sys
user,role=sys.argv[1:]
print(int(any(r.get("path")=="/" and r.get("type")=="user" and
              r.get("ugid")==user and r.get("roleid")==role for r in json.load(sys.stdin))))
' "$PVE_USER" "$PVE_ROLE")"
pveum acl modify / --users "$PVE_USER" --roles "$PVE_ROLE" >/dev/null
if [ "$ACL_WAS_PRESENT" = 0 ]; then
  record_created_pve_object acl "/|user|$PVE_USER|$PVE_ROLE"
fi
info "granted $PVE_ROLE on / to $PVE_USER"

PVE_TOKEN_SECRET=""
TOKEN_EXISTS=0
if pveum user token list "$PVE_USER" --output-format json 2>/dev/null \
     | grep -q "\"tokenid\":\"${PVE_TOKEN_NAME}\""; then
  TOKEN_EXISTS=1
fi

if [ "$TOKEN_EXISTS" -eq 1 ] && [ "$ROTATE_PROXMOX_TOKEN" = "1" ]; then
  info "rotating token ${PVE_USER}!${PVE_TOKEN_NAME} (ROTATE_PROXMOX_TOKEN=1)"
  pveum user token remove "$PVE_USER" "$PVE_TOKEN_NAME" >/dev/null
  TOKEN_EXISTS=0
fi

if [ "$TOKEN_EXISTS" -eq 0 ]; then
  info "minting token ${PVE_USER}!${PVE_TOKEN_NAME}"
  # Captured in-process and never written to a file on the node: it goes straight into
  # Key Storage and the runner's root-owned secrets env below.
  TOKEN_JSON="$(pveum user token add "$PVE_USER" "$PVE_TOKEN_NAME" --privsep 0 --output-format json)"
  PVE_TOKEN_SECRET="$(printf '%s' "$TOKEN_JSON" | sed -n 's/.*"value"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p')"
  [ -n "$PVE_TOKEN_SECRET" ] || die "could not read the token secret out of the pveum response"
  record_created_pve_object token "$PVE_USER!$PVE_TOKEN_NAME"
  info "minted — the secret is displayed once and is now held only in this process"
else
  info "token ${PVE_USER}!${PVE_TOKEN_NAME} already exists — keeping it"
  info "a token secret cannot be re-read; rotate with ROTATE_PROXMOX_TOKEN=1"
fi

# A runner created before the AES-GCM converter may still have the existing token in its
# temporary Seed file. Recover it without printing so ks_put below rewrites the known
# Key Storage entry through the converter. After cutover this file is gone and the old
# Key Storage path is gone with it.
for _seed_env in "$LAB_SEED_ENV" "$LAB_LEGACY_SEED_ENV"; do
  [ -z "$PVE_TOKEN_SECRET" ] || break
  ct_file_exists "$_seed_env" || continue
  PVE_TOKEN_SECRET="$(in_ct sed -n 's/^PROXMOX_API_TOKEN=//p' "$_seed_env")"
  [ -z "$PVE_TOKEN_SECRET" ] \
    || info "existing Proxmox seed recovered for AES-GCM Key Storage rewrite"
done

# ── Wait for Rundeck ───────────────────────────────────────────────────────────
log "Wait for Rundeck to accept connections"
for i in $(seq 1 60); do
  code="$(curl -s -o /dev/null -w '%{http_code}' -m 5 "$RD_URL/" 2>/dev/null || true)"
  case "${code:-000}" in
    200|302|303|401|403) info "up after ${i} attempt(s) (HTTP $code)"; break ;;
  esac
  sleep 5
done
code="$(curl -s -o /dev/null -w '%{http_code}' -m 5 "$RD_URL/" 2>/dev/null || true)"
case "${code:-000}" in
  200|302|303|401|403) : ;;
  *) die "Rundeck did not come up at $RD_URL (last HTTP ${code:-000}); check: pct exec $VMID -- tail -50 /var/log/rundeck/service.log" ;;
esac

# ── API token ──────────────────────────────────────────────────────────────────
log "Rundeck API token"
RD_ADMIN_PW="$(in_ct sh -c "sed -n 's/^RUNDECK_ADMIN_PASSWORD=//p' $CRED_FILE 2>/dev/null" || true)"
RD_TOKEN="$(in_ct sh -c "sed -n 's/^RUNDECK_API_TOKEN=//p' $CRED_FILE 2>/dev/null" || true)"

if [ -z "$RD_TOKEN" ]; then
  if [ -z "$RD_ADMIN_PW" ]; then
    warn "no stored admin password at ${CRED_FILE} in the container — skipping token issue"
    info "create one in the UI under: admin -> Profile -> User API Tokens"
  else
    # EVERY call below both reads AND writes the jar (-b and -c together). Rundeck rotates
    # JSESSIONID on API requests, so a call given only -b sends whatever the previous
    # response superseded: the session is silently stale and the API answers
    # `"(unauthenticated) is not authorized"` even though the UI login plainly worked.
    # It is the intervening GET that rotates the cookie the POST then needs, which is why
    # the failure looked like "the token endpoint is forbidden" rather than "the cookie
    # is out of date". Dropping -c from any one of these reintroduces the bug.
    COOKIE="$(mktemp "$TMPROOT/cookie.XXXXXX")"
    curl -s -c "$COOKIE" -o /dev/null -m 15 "$RD_URL/user/login"
    curl -s -b "$COOKIE" -c "$COOKIE" -o /dev/null -m 15 \
      -d "j_username=admin" --data-urlencode "j_password=${RD_ADMIN_PW}" \
      "$RD_URL/j_security_check"

    EXISTING="$(curl -s -b "$COOKIE" -c "$COOKIE" -H 'Accept: application/json' -m 15 \
      "$RD_URL/api/58/tokens/admin" 2>/dev/null | grep -c '"name":"homelab-infra"' || true)"

    if [ "${EXISTING:-0}" -gt 0 ]; then
      warn "a token named 'homelab-infra' exists but its secret is not in $CRED_FILE"
      info "revoke it in the UI and re-run this script to issue a readable one"
    else
      RESP="$(curl -s -b "$COOKIE" -c "$COOKIE" -m 20 -X POST \
        -H 'Content-Type: application/json' -H 'Accept: application/json' \
        -d '{"user":"admin","roles":["*"],"duration":"0","name":"homelab-infra"}' \
        "$RD_URL/api/58/tokens/admin")"
      RD_TOKEN="$(printf '%s' "$RESP" | sed -n 's/.*"token":"\([^"]*\)".*/\1/p')"
      if [ -n "$RD_TOKEN" ]; then
        info "issued non-expiring token 'homelab-infra'"
        in_ct sh -c "grep -q '^RUNDECK_API_TOKEN=' $CRED_FILE 2>/dev/null \
          || echo 'RUNDECK_API_TOKEN=${RD_TOKEN}' >> $CRED_FILE"
      else
        warn "token request failed"
      fi
    fi
  fi
else
  info "reusing the stored API token"
fi

# The .env the repo's own tooling reads, written into the checkout this script just made
# rather than telling the operator to copy it across by hand.
if [ -n "$RD_TOKEN" ]; then
  STAGE3="$(newtmp)"
cat > "$STAGE3/env" <<EOF
# Written by rundeck/bootstrap-rundeck.sh. Gitignored.
RUNDECK_URL=$RD_URL
RUNDECK_PROJECT=$RD_PROJECT
EOF
  push_file "$STAGE3/env" "$REPO_DIR/.env" 0600
  in_ct chown rundeck:rundeck "$REPO_DIR/.env"
  info "wrote $REPO_DIR/.env"
fi

# ── Rundeck project, Key Storage, jobs ─────────────────────────────────────────
rd_api() {
  # rd_api <method> <path> [content-type] [body-file]
  local method="$1" path="$2" ctype="${3:-application/json}" body="${4:-}"
  if [ -n "$body" ]; then
    curl -s -m 60 -X "$method" -H "X-Rundeck-Auth-Token: $RD_TOKEN" \
      -H "Accept: application/json" -H "Content-Type: $ctype" \
      --data-binary "@$body" "$RD_URL/api/$RD_API/$path"
  else
    curl -s -m 60 -X "$method" -H "X-Rundeck-Auth-Token: $RD_TOKEN" \
      -H "Accept: application/json" "$RD_URL/api/$RD_API/$path"
  fi
}

# rd_run_job <name> <job-id> — run an imported job with no options, stream nothing,
# wait for it to finish, and print its log tail on failure. Returns the job's success.
rd_run_job() {
  local name="$1" id="$2" exec_id status
  log "$name"
  local stage
  stage="$(newtmp)"
  printf '{}' > "$stage/run.json"
  # jq is installed in the container, not guaranteed on the node; python3 always is.
  exec_id="$(rd_api POST "job/$id/run" application/json "$stage/run.json" \
    | python3 -c 'import json,sys; print(json.load(sys.stdin).get("id",""))' 2>/dev/null || true)"
  [ -n "$exec_id" ] || { warn "could not start $name"; return 1; }
  info "execution $exec_id — $RD_URL/project/$RD_PROJECT/execution/show/$exec_id"
  local misses=0
  while :; do
    status="$(rd_api GET "execution/$exec_id" \
      | python3 -c 'import json,sys; print(json.load(sys.stdin).get("status",""))' 2>/dev/null || true)"
    case "$status" in
      running) misses=0; sleep 15 ;;
      "")
        misses=$((misses + 1))
        [ "$misses" -lt 20 ] || { warn "lost track of $name (execution $exec_id)"; return 1; }
        sleep 15 ;;
      succeeded) info "$name succeeded"; return 0 ;;
      *)
        warn "$name finished with status '$status'; log tail:"
        curl -s -m 60 -H "X-Rundeck-Auth-Token: $RD_TOKEN" -H "Accept: text/plain" \
          "$RD_URL/api/$RD_API/execution/$exec_id/output" | tail -n 40 | sed 's/^/      /'
        return 1 ;;
    esac
  done
}

if [ -z "$RD_TOKEN" ]; then
  warn "no Rundeck API token — skipping project creation, Key Storage and job import"
  warn "re-run this script once a token exists to finish the handover"
else
  log "Rundeck project '$RD_PROJECT'"
  if rd_api GET "project/$RD_PROJECT" | grep -q '"name"'; then
    info "project already exists"
  else
    STAGE4="$(newtmp)"
    printf '{"name":"%s","config":{"project.description":"homelab-infra — one click per app"}}\n' \
      "$RD_PROJECT" > "$STAGE4/project.json"
    if rd_api POST "projects" application/json "$STAGE4/project.json" | grep -q '"name"'; then
      info "created"
    else
      warn "project creation did not return a project — check $RD_URL manually"
    fi
  fi

  # ── Key Storage ──────────────────────────────────────────────────────────────
  # Two entries, both staged from values this script already holds. Nothing is pasted.
  log "Key Storage"
  ks_put() {
    # ks_put <path> <content-type> <body-file>
    local path="$1" ctype="$2" body="$3" method=POST code
    if curl -s -o /dev/null -w '%{http_code}' -m 20 \
         -H "X-Rundeck-Auth-Token: $RD_TOKEN" \
         "$RD_URL/api/$RD_API/storage/$path" | grep -q '^200$'; then
      method=PUT
    fi
    code="$(curl -s -o /dev/null -w '%{http_code}' -m 20 -X "$method" \
      -H "X-Rundeck-Auth-Token: $RD_TOKEN" -H "Content-Type: $ctype" \
      --data-binary "@$body" "$RD_URL/api/$RD_API/storage/$path")"
    case "$code" in
      200|201) info "staged $path" ;;
      *)       warn "could not stage $path (HTTP $code)" ;;
    esac
  }

  STAGE5="$(newtmp)"
  printf '%s' "$RD_TOKEN" > "$STAGE5/rundeck-api-token"
  chmod 0600 "$STAGE5/rundeck-api-token"
  ks_put "keys/project/$RD_PROJECT/rundeck/api-token" \
    "application/x-rundeck-data-password" "$STAGE5/rundeck-api-token"

  if [ -n "$PVE_TOKEN_SECRET" ]; then
    printf '%s' "$PVE_TOKEN_SECRET" > "$STAGE5/proxmox-token"
    chmod 0600 "$STAGE5/proxmox-token"
    ks_put "keys/proxmox/api-token" "application/x-rundeck-data-password" "$STAGE5/proxmox-token"
  else
    info "keys/proxmox/api-token left as-is — the existing token's secret cannot be re-read"
  fi

  if [ -n "${CLOUDFLARE_API_TOKEN:-}" ]; then
    printf '%s' "$CLOUDFLARE_API_TOKEN" > "$STAGE5/cloudflare-api-token"
    chmod 0600 "$STAGE5/cloudflare-api-token"
    ks_put "keys/project/$RD_PROJECT/bootstrap/cloudflare-api-token" \
      "application/x-rundeck-data-password" "$STAGE5/cloudflare-api-token"
  fi

  # Ansible needs the private half as a file to connect to guests with; Key Storage is
  # where Rundeck keeps it, and this is the copy that survives losing the container.
  if in_ct test -f "$LAB_SSH_KEY"; then
    in_ct cat "$LAB_SSH_KEY" > "$STAGE5/homelab-ssh"
    chmod 0600 "$STAGE5/homelab-ssh"
    ks_put "keys/rundeck/homelab-ssh" "application/octet-stream" "$STAGE5/homelab-ssh"
  fi

  # ── Jobs ─────────────────────────────────────────────────────────────────────
  # The REST API accepts the same YAML the `rd` CLI sends, so no CLI is required on the
  # node. uuidOption=preserve + dupeOption=update means re-importing updates the existing
  # jobs in place rather than duplicating them — job UUIDs in the repo are stable.
  #
  # Imported from the CLONE INSIDE THE CONTAINER, not from beside this script: the script
  # is usually scp'd to the node on its own, and the clone is the copy that is guaranteed
  # to be present and to match what the jobs will execute.
  log "Import jobs"
  in_ct env RD_URL="$RD_URL" RD_TOKEN="$RD_TOKEN" RD_PROJECT="$RD_PROJECT" \
    RD_API="$RD_API" REPO_DIR="$REPO_DIR" VENV_DIR="$VENV_DIR" bash -s <<'IMPORT'
set -euo pipefail
n=0; f=0
# The generated per-application jobs offer their instances as a dropdown read from these
# files. Write them before the import so the option provider resolves on the first visit;
# lab-run.sh rewrites them before and after every job afterwards.
# Job steps run as rundeck, not root. Adopt the directory and any files left by an older
# bootstrap before publishing so a changed instance list remains writable on every run.
install -d -m 0755 -o rundeck -g rundeck /var/lib/rundeck/app-instances
chown -R rundeck:rundeck /var/lib/rundeck/app-instances
sudo -u rundeck HOME=/var/lib/rundeck "$VENV_DIR/bin/python3" \
  "$REPO_DIR/ansible/scripts/app-instances.py" \
  --repo "$REPO_DIR" --out /var/lib/rundeck/app-instances
"$VENV_DIR/bin/python3" "$REPO_DIR/rundeck/render-job.py" --check "$REPO_DIR/rundeck/jobs"
for job in "$REPO_DIR"/rundeck/jobs/*.yaml; do
  [ -f "$job" ] || continue
  resp="$("$VENV_DIR/bin/python3" "$REPO_DIR/rundeck/render-job.py" "$job" | curl -s -m 60 -X POST \
    -H "X-Rundeck-Auth-Token: $RD_TOKEN" -H "Accept: application/json" \
    -H "Content-Type: application/yaml" --data-binary @- \
    "$RD_URL/api/$RD_API/project/$RD_PROJECT/jobs/import?fileformat=yaml&dupeOption=update&uuidOption=preserve")"
  if printf '%s' "$resp" | grep -q '"succeeded"'; then
    n=$((n+1))
  else
    f=$((f+1)); echo "    FAILED $(basename "$job"): $resp"
  fi
done
echo "    $n job(s) imported, $f failed"
IMPORT
fi

# ── Temporary Seed material, outside the checkout ─────────────────────────────
# These files exist only long enough to bring up Caddy/Vaultwarden and complete verified
# cutover. The marker makes recreated copies inert for every ordinary job.
log "Temporary Seed material"

# secrets.d/ holds every temporary Seed file, including the admin token generated by
# the first Vaultwarden deploy.
#
# Owned by the job user, not root, and created before anything is written into it: a
# playbook running as rundeck has to create a file here without sudo, and cutover has
# to remove it without sudo once the encrypted recovery copy and canonical item both
# verify. Unlinking a file requires write permission on its directory rather than on
# the file, so a root-owned directory would leave seed secrets on disk after cutover.
in_ct mkdir -p "$LAB_ETC/secrets.d"
in_ct chown rundeck:rundeck "$LAB_ETC/secrets.d"
in_ct chmod 0700 "$LAB_ETC/secrets.d"
info "created $LAB_ETC/secrets.d (0700 rundeck:rundeck) for temporary Seed material"

if [ -n "$PVE_TOKEN_SECRET" ]; then
  STAGE6="$(newtmp)"
  cat > "$STAGE6/proxmox.env" <<EOF
# Written by rundeck/bootstrap-rundeck.sh. Sourced by ansible/scripts/lab-run.sh.
# Outside the git checkout and outside config/ on purpose — see the script's header.
# The same value is in Rundeck Key Storage at keys/proxmox/api-token.
PROXMOX_API_TOKEN=$PVE_TOKEN_SECRET
EOF
  push_file "$STAGE6/proxmox.env" "$LAB_SEED_ENV" 0600
  in_ct chown rundeck:rundeck "$LAB_SEED_ENV"
  info "wrote $LAB_SEED_ENV (0600 rundeck:rundeck)"
else
  if ct_file_exists "$LAB_SEED_ENV" || ct_file_exists "$LAB_LEGACY_SEED_ENV"; then
    info "the temporary Seed file already holds the existing token"
  else
    warn "the Proxmox token exists but its secret is not on the runner"
    warn "re-run with ROTATE_PROXMOX_TOKEN=1 to mint one this script can store"
  fi
fi

# The DNS provider's record-wiring credential. Written only pre-cutover and only when the
# operator declared a provider; `dns.provider: none` reaches none of this. lab-run.sh
# exports it while the vault-mode marker is absent, load-user-vars.yml overlays it onto
# homelabinfra_infra.dns, and vaultwarden-cutover.yml imports it into homelab-infra/dns —
# after which this file is dead weight and cutover removes it with the rest of secrets.d.
if [ -n "${LAB_DNS_API_KEY:-}" ]; then
  STAGE6B="$(newtmp)"
  {
    echo "# Written by rundeck/bootstrap-rundeck.sh. Sourced by ansible/scripts/lab-run.sh."
    echo "# The DNS provider's own API credential, used to WRITE RECORDS. It is not the"
    echo "# ACME DNS-01 challenge credential — that one is reverse_proxy.dns_challenge."
    echo "LAB_DNS_API_KEY=$LAB_DNS_API_KEY"
    # `|| true` because this is the last command in the group and the script runs under
    # `set -e`: a provider with no secret half would otherwise abort the bootstrap here.
    [ -n "${LAB_DNS_API_SECRET:-}" ] && echo "LAB_DNS_API_SECRET=$LAB_DNS_API_SECRET" || true
  } > "$STAGE6B/dns.env"
  push_file "$STAGE6B/dns.env" "$LAB_DNS_ENV" 0600
  in_ct chown rundeck:rundeck "$LAB_DNS_ENV"
  info "wrote $LAB_DNS_ENV (0600 rundeck:rundeck)"
fi

stage_mail_credential

# install_seed_file — install the operator's seed of pre-generated secrets on the runner.
# Vaultwarden Cutover imports it and deletes it; on a lab already in Vault mode, Cutover
# never runs again and Import Seed Secrets does the same, run below before Bootstrap
# Platform. Only paths are printed, never its content.
install_seed_file() {
  [ -n "$SEED_FILE" ] && [ -f "$SEED_FILE" ] || return 0
  local importer="Vaultwarden Cutover"
  ct_file_exists "$LAB_ETC/state/vault-mode" && importer="Import Seed Secrets"
  push_file "$SEED_FILE" "$LAB_SEED_JSON" 0600
  in_ct chown rundeck:rundeck "$LAB_SEED_JSON"
  info "installed $SEED_FILE as $LAB_SEED_JSON (0600 rundeck:rundeck) for $importer"
}
install_seed_file

# The network device host keys a workstation bring-up recorded (playbooks/network/devices.yml
# with bring_up), so the runner trusts the same switches it found there. The runner's own
# entries are kept; a device whose key differs stops the bootstrap with nothing changed.
SEED_KNOWN_HOSTS="${LAB_CONFIG_DIR:+$LAB_CONFIG_DIR/seed/network-devices/known_hosts}"
if [ -n "$SEED_KNOWN_HOSTS" ] && [ -f "$SEED_KNOWN_HOSTS" ]; then
  RUNNER_KNOWN_HOSTS="$LAB_ETC/state/network-devices/known_hosts"
  push_file "$SEED_KNOWN_HOSTS" /tmp/homelab-seed-known-hosts 0600
  in_ct chown rundeck:rundeck /tmp/homelab-seed-known-hosts
  in_ct install -d -o rundeck -g rundeck -m 0700 "$LAB_ETC/state/network-devices"
  if ! in_ct runuser -u rundeck -- "$VENV_DIR/bin/python3" "$REPO_DIR/rundeck/config-intake.py" \
       known-hosts /tmp/homelab-seed-known-hosts "$RUNNER_KNOWN_HOSTS"; then
    in_ct rm -f /tmp/homelab-seed-known-hosts
    die "$SEED_KNOWN_HOSTS has a different host key than the runner's $RUNNER_KNOWN_HOSTS for the device named above. Check which key that device really has, remove the wrong entry, and re-run; nothing was changed."
  fi
  in_ct rm -f /tmp/homelab-seed-known-hosts
  info "installed the host keys in $SEED_KNOWN_HOSTS into $RUNNER_KNOWN_HOSTS"
fi

# ── Record the runner in the service registry ──────────────────────────────────
# So playbooks and Lab Status can name the host they are running on.
log "Register the runner"
STAGE7="$(newtmp)"
cat > "$STAGE7/runner.yml" <<EOF
runner:
  provider: rundeck
  instance: rundeck
  host: "$RD_URL"
  vmid: $VMID
  node: "$PVE_NODE"
  checkout_path: "$REPO_DIR"
  venv_path: "$VENV_DIR"
  branch: "$REPO_BRANCH"
EOF
push_file "$STAGE7/runner.yml" /tmp/homelab-runner-key.yml 0600
in_ct env FACTS="$REPO_DIR/config/.generated/facts.yml" PATCH=/tmp/homelab-runner-key.yml \
  VENV_DIR="$VENV_DIR" bash -s <<'MERGE'
set -euo pipefail
# Merge rather than overwrite: facts.yml grows one role key at a time and already holds
# whatever earlier bootstrap steps wrote.
install -d -o rundeck -g rundeck -m 0750 "$(dirname "$FACTS")"
# Same lock as ansible/scripts/facts-lock.py (an flock on facts.yml.lock), held across the
# read, merge and write, including the branch that creates the file. The lock file stays
# rundeck-owned so the Ansible writers, which run as rundeck, can open it.
# Open-or-create in place (never `install`, which replaces the file and so its inode,
# and with it the lock another writer may already hold).
# Created by rundeck itself so it is usable the moment it appears.
runuser -u rundeck -- bash -c 'umask 077; : >> "$1"' _ "$FACTS.lock"
exec 9<>"$FACTS.lock"
flock 9
if [ -f "$FACTS" ]; then
  "$VENV_DIR/bin/python3" - "$FACTS" "$PATCH" <<'PY'
import sys, yaml
target, patch = sys.argv[1], sys.argv[2]
with open(target) as fh:
    data = yaml.safe_load(fh) or {}
with open(patch) as fh:
    data.update(yaml.safe_load(fh) or {})
with open(target, "w") as fh:
    yaml.safe_dump(data, fh, default_flow_style=False, sort_keys=False)
PY
else
  cp "$PATCH" "$FACTS"
fi
chown rundeck:rundeck "$FACTS"; chmod 0600 "$FACTS"
rm -f "$PATCH"
MERGE
info "recorded the runner registry key in config/.generated/facts.yml"

# ── Preliminary Vaultwarden ───────────────────────────────────────────────────
# This is still Ansible-owned provisioning. Running it here simply moves the first
# app deployment into the host bootstrap so the script returns with the secret
# store online. apps/vaultwarden.yml refreshes dynamic inventory, creates the LXC
# when absent, and reuses `tag_vaultwarden` on every later run.
if [ "$DEPLOY_VAULTWARDEN" = "1" ] && ! ct_file_exists "$LAB_ETC/state/vault-mode"; then
  log "Seed phase: deploy Caddy, Vaultwarden and the HTTPS Vaultwarden route"
  if ! ct_file_exists "$LAB_SEED_ENV" && ! ct_file_exists "$LAB_LEGACY_SEED_ENV"; then
    die "cannot deploy Vaultwarden: $LAB_SEED_ENV is absent.
The Proxmox token secret cannot be re-read; re-run with ROTATE_PROXMOX_TOKEN=1
to mint a token the runner can use."
  fi

  [ "$LAB_REVERSE_PROXY" = "caddy" ] || die "first-owner enrollment requires Caddy HTTPS; infrastructure.reverse_proxy.provider is '$LAB_REVERSE_PROXY'"


  # Carry the secret on stdin, then expose it only in the child process environment.
  # pct/sudo command arguments and the Ansible extra-vars list remain non-secret.
  # LAB_DOCTOR=1: lab-run validates the assembled config/ with Config Doctor before
  # Ansible starts, prints every finding by file and key path, and stops there, so an
  # incomplete config directory fails before any guest is built.
  printf '%s\n' "${CLOUDFLARE_API_TOKEN:-}" | in_ct sudo -u rundeck env \
    HOME=/var/lib/rundeck LAB_SEED_MODE=1 LAB_DOCTOR=1 \
    ANSIBLE_PRIVATE_KEY_FILE="$LAB_SSH_KEY" bash -c '
      IFS= read -r CLOUDFLARE_API_TOKEN
      export CLOUDFLARE_API_TOKEN
      exec /usr/local/bin/lab-run playbooks/apps/caddy.yml -e instance=caddy
    ' || die "Caddy was not deployed. When Config Doctor's findings are printed above, fix them${LAB_CONFIG_DIR:+ in $LAB_CONFIG_DIR and re-run with FORCE_CONFIG=1}; otherwise the deploy's own error is above."

  # The address every lab hostname has to resolve to. Read back from the registry key
  # the deploy just wrote, so the guidance below names a real IP rather than a shape.
  CADDY_ADDR="$(in_ct "$VENV_DIR/bin/python3" -c 'import re,sys,yaml
d = yaml.safe_load(open(sys.argv[1])) or {}
print(re.sub(r"^https?://|:.*$", "", ((d.get("reverse_proxy") or {}).get("host") or "")))' \
    "$REPO_DIR/config/.generated/facts.yml" 2>/dev/null || true)"
  CADDY_ADDR="${CADDY_ADDR:-}"

  # Vaultwarden comes up behind an already-live proxy. Its wiring pass adds the
  # HTTPS route immediately, so the enrollment URL is the first supported entry.
  in_ct sudo -u rundeck env \
    HOME=/var/lib/rundeck LAB_SEED_MODE=1 LAB_DOCTOR=1 \
    ANSIBLE_PRIVATE_KEY_FILE="$LAB_SSH_KEY" \
    /usr/local/bin/lab-run playbooks/apps/vaultwarden.yml -e instance=vaultwarden
  info "Vaultwarden and Caddy are online; the HTTPS route is configured"

  # Preserve the generated admin token in encrypted Key Storage before enrollment
  # needs it. The temporary sink remains until verified Vault cutover.
  if [ -n "$RD_TOKEN" ] && declare -F ks_put >/dev/null 2>&1; then
    STAGE8="$(newtmp)"
    in_ct sed -n 's/^VAULTWARDEN_ADMIN_TOKEN=//p' "$LAB_ETC/secrets.d/vaultwarden.env" > "$STAGE8/admin-token"
    chmod 0600 "$STAGE8/admin-token"
    if [ -s "$STAGE8/admin-token" ]; then
      ks_put "keys/project/$RD_PROJECT/vaultwarden-machine/admin-token" \
        "application/x-rundeck-data-password" "$STAGE8/admin-token"
    fi
  fi

  # Both Vaultwarden master passwords are generated HERE, as root, and recorded in the
  # root-only handover file beside the Rundeck admin password. That copy is the owner's
  # way in: cutover later seals both passwords inside the vault, which they unlock, so
  # the vault copy alone would be circular. The job user gets its own Seed copy in
  # secrets.d/, which enrollment reads and cutover deletes. Re-runs reuse the recorded
  # values — an account that already exists only accepts the password it was made with.
  log "Vaultwarden master passwords"
  for key in VAULTWARDEN_OWNER_PASSWORD VAULTWARDEN_AUTOMATION_PASSWORD; do
    value="$(in_ct sh -c "sed -n 's/^$key=//p' $CRED_FILE 2>/dev/null" || true)"
    if [ -z "$value" ]; then
      value="$(tr -dc 'A-Za-z0-9' </dev/urandom | head -c 40 || true)"
      printf '%s\n' "$value" | in_ct sh -c '
        IFS= read -r value; tmp="$(mktemp)"
        grep -v "^$1=" "$2" > "$tmp" 2>/dev/null || true
        printf "%s=%s\n" "$1" "$value" >> "$tmp"
        install -m 0600 -o root -g root "$tmp" "$2"; rm -f "$tmp"
      ' _ "$key" "$CRED_FILE"
      info "generated $key (recorded in $CRED_FILE)"
    fi
    printf -v "$key" '%s' "$value"
  done
  printf '{"VAULTWARDEN_OWNER_PASSWORD": "%s", "VAULTWARDEN_AUTOMATION_PASSWORD": "%s"}\n' \
      "$VAULTWARDEN_OWNER_PASSWORD" "$VAULTWARDEN_AUTOMATION_PASSWORD" \
    | in_ct sh -c 'umask 077; cat > "$1.tmp" && chown rundeck:rundeck "$1.tmp" && mv "$1.tmp" "$1"' \
        _ "$LAB_ETC/secrets.d/vaultwarden-accounts.json"
  info "Seed copy staged for enrollment in $LAB_ETC/secrets.d/vaultwarden-accounts.json"

  # Enrollment registers both accounts, builds the organization and stages the automation
  # API key in Key Storage. The Rundeck token travels on stdin.
  VAULT_ENROLLED=0
  if [ -z "$VAULTWARDEN_OWNER_EMAIL" ]; then
    warn "no owner email is recorded; declare vaultwarden.owner_email in config/infrastructure.yml before Vaultwarden Enrollment"
  elif [ -z "$RD_TOKEN" ]; then
    warn "no Rundeck API token — re-run this script to enroll Vaultwarden"
  elif ! in_ct "$VENV_DIR/bin/python3" "$REPO_DIR/rundeck/preserve-tls-env.py" --check-https "$LAB_ETC/lab-run.env" "https://vaultwarden.$LAB_DOMAIN/alive" >/dev/null; then
    warn "https://vaultwarden.$LAB_DOMAIN is not HTTPS-ready from the runner yet"
    info "Enrollment remains pending. Verify name resolution, reachability, service"
    info "health and declared CA files in $LAB_ETC/lab-run.env before re-running."
  else
    log "Vaultwarden enrollment"
    if printf '%s\n' "$RD_TOKEN" | in_ct sudo -u rundeck env \
         HOME=/var/lib/rundeck LAB_SEED_MODE=1 LAB_DOCTOR=1 \
         VAULTWARDEN_OWNER_EMAIL="$VAULTWARDEN_OWNER_EMAIL" \
         VAULTWARDEN_AUTOMATION_EMAIL="$VAULTWARDEN_AUTOMATION_EMAIL" bash -c '
           IFS= read -r RUNDECK_API_TOKEN
           export RUNDECK_API_TOKEN
           exec /usr/local/bin/lab-run playbooks/maintenance/vaultwarden-enroll.yml
         '; then
      VAULT_ENROLLED=1
    else
      warn "Vaultwarden enrollment failed — fix the error above, then re-run this script"
    fi
  fi

  if [ "$VAULT_ENROLLED" = 1 ]; then
    rd_run_job "Vaultwarden Cutover" e04bfd76-e7c9-5bec-979e-7335b76b460d \
      || die "Vaultwarden Cutover failed; the job log is above and in Rundeck at $RD_URL. Fix it and re-run this script."
  fi
elif [ "$DEPLOY_VAULTWARDEN" = "1" ]; then
  info "Vault mode is already active — skipping the Seed phase, enrollment and cutover"
else
  warn "DEPLOY_VAULTWARDEN=0 — runner created without the preliminary secret store"
fi

# Phase-aware, so a re-run resumes wherever the last one stopped. Cutover writes the
# vault-mode marker before its final cleanup, so the marker — not this run's history — is
# what says enrollment and cutover are behind us. Bootstrap Platform runs on EVERY run in
# Vault mode: it is idempotent and resumable, so a run that failed or was interrupted is
# finished simply by running this script again.
VAULT_MODE=0
PLATFORM_DONE=0
if [ "$DEPLOY_VAULTWARDEN" = "1" ] && ct_file_exists "$LAB_ETC/state/vault-mode"; then
  VAULT_MODE=1
  # vault-mode is written only after every seed secret passed exact readback, so the seed
  # copies are redundant by then. If cutover's cleanup failed after writing it, Seed mode
  # is closed and cutover cannot run again — finish the removal here, as root, which can
  # unlink what the job user could not. The list mirrors "Remove temporary seed files" in
  # vaultwarden-cutover.yml, less seed.json: Import Seed Secrets below imports that one and
  # deletes it after read-back.
  # Scan even when cutover-complete exists: older versions omitted the DNS seed from
  # both cleanup lists, so their completion marker did not prove that file was gone.
  for f in "$LAB_ETC/secrets.d/proxmox.env" "$LAB_ETC/secrets.env" \
           "$LAB_ETC/secrets.d/vaultwarden.env" "$LAB_ETC/secrets.d/vaultwarden-accounts.json" \
           "$LAB_ETC/secrets.d/dns.env" "$LAB_SSH_KEY"; do
    if ct_file_exists "$f"; then
      in_ct rm -f "$f"
      info "removed leftover seed file $f"
    fi
  done
  if ! ct_file_exists "$LAB_ETC/state/cutover-complete"; then
    log "Finishing Vaultwarden cutover cleanup"
    in_ct sh -c "umask 077; printf 'version=1\n' > '$LAB_ETC/state/cutover-complete' && chown rundeck:rundeck '$LAB_ETC/state/cutover-complete'"
    info "cutover complete"
  fi
  # The automation master password lives on in Key Storage and the vault; the root copy
  # existed only to re-seed enrollment, which can never run again.
  in_ct sh -c "sed -i '/^VAULTWARDEN_AUTOMATION_PASSWORD=/d' $CRED_FILE 2>/dev/null || true"
  # A seed file on the runner, installed above from the config directory or placed there
  # earlier, is imported before Bootstrap Platform so the baselines see its logins.
  if ct_file_exists "$LAB_SEED_JSON"; then
    [ -n "$RD_TOKEN" ] \
      || die "$LAB_SEED_JSON is on the runner, but there is no Rundeck API token to run Import Seed Secrets. Re-run this script once a token exists; the file was left in place and Bootstrap Platform did not run."
    rd_run_job "Import Seed Secrets" d32cdbdf-d5a7-5464-934e-88e1da74d873 \
      || die "Import Seed Secrets failed; the job log is above and in Rundeck at $RD_URL. Fix it and re-run this script, or run Setup > Credentials > Import Seed Secrets. Bootstrap Platform did not run."
  fi
  if [ -n "$RD_TOKEN" ]; then
    rd_run_job "Bootstrap Platform" f4ff3c34-28da-5509-92fa-6e5c60c70f3d \
      || die "Bootstrap Platform failed; the job log is above and in Rundeck at $RD_URL. Fix it and re-run this script."
    PLATFORM_DONE=1
  fi
fi

# ── Summary ────────────────────────────────────────────────────────────────────
log "Done"
cat <<EOF
    Rundeck    $RD_URL   (project: $RD_PROJECT)
    Container  VMID $VMID ($CT_HOSTNAME) on $PVE_NODE, tagged $MANAGED_TAGS
    SSH        ssh root@${RD_HOST}
    Repo       $REPO_DIR   (tracking origin/$REPO_BRANCH; jobs use the checkout as it stands)
    Ansible    $VENV_DIR/bin/ansible
    Config     $REPO_DIR/config/{proxmox.yml,infrastructure.yml,apps/rundeck.yml}
    Proxmox    $PVE_USER (role $PVE_ROLE), token secret in Key Storage
    Vaultwarden $(if [ "$DEPLOY_VAULTWARDEN" != "1" ]; then printf '%s' 'skipped (runner-only mode)'; elif [ "$PLATFORM_DONE" = 1 ]; then printf '%s' 'Vault mode; Bootstrap Platform completed'; elif [ "$VAULT_MODE" = 1 ]; then printf '%s' 'Vault mode; Bootstrap Platform not yet run'; else printf '%s' 'Seed mode; enrollment and cutover pending'; fi)
    Creds      pct exec $VMID -- cat $CRED_FILE

    NETWORK: every lab hostname is served by Caddy${CADDY_ADDR:+ at $CADDY_ADDR}. Lab
    hostnames must resolve there in your LAN resolver and client subnets must be allowed
    to reach it on 80/443. Certificate ISSUANCE uses DNS-01, so obtaining a certificate
    needs no public record and no inbound WAN port. Publishing an app to the internet is
    a separate and deliberate choice (routing.access: public) and does require inbound
    443 forwarded here. An existing internet-facing proxy keeps its own ports either way.

$(if [ "$DEPLOY_VAULTWARDEN" != "1" ]; then
  printf '    NEXT: re-run without DEPLOY_VAULTWARDEN=0 to build the secret store and the lab.\n'
elif [ "$PLATFORM_DONE" = 1 ]; then
  printf '    NEXT: nothing to run — the baseline lab is up.\n'
elif [ "$VAULT_MODE" = 1 ]; then
  printf '    NEXT: re-run this script, or run Setup > Platform > Bootstrap Platform at %s.\n' "$RD_URL"
else
  printf '    NEXT: finish the Vaultwarden handover; no step needs input.\n'
  printf '      1. DNS FIRST. Point vaultwarden.%s at %s in your LAN resolver.\n' "$LAB_DOMAIN" "${CADDY_ADDR:-the Caddy LXC}"
  printf '      2. Re-run this script. It resumes at enrollment, then cutover, then Bootstrap\n'
  printf '         Platform. From the UI, run those three jobs in that order instead.\n'
fi)

    OWNER LOGIN: Vaultwarden owner $VAULTWARDEN_OWNER_EMAIL signs in at
    https://vaultwarden.$LAB_DOMAIN with the generated password recorded as
    VAULTWARDEN_OWNER_PASSWORD in $CRED_FILE (root-only; read it with the Creds command
    above). Sign in and change the master password to one of your own. Still signed
    in, set the owner_master_password field of the vault item homelab-infra/vaultwarden
    to the new password, then delete the line from $CRED_FILE. That vault item keeps the
    only other copy, and it can be read only once you are signed in.

    Config lives on this runner and is reachable from the UI in both directions —
    Configure App writes an instance file, Get Config reads the set back out,
    Config Doctor validates it. No SSH session is needed to read or change the
    lab definition.
EOF
