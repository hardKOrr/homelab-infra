#!/usr/bin/env bash
# lab-run.sh — the one entry point every Rundeck job step calls.
#
#   lab-run playbooks/bootstrap.yml
#   lab-run playbooks/apps/remove.yml --instance-option instance radarr --option delete_data false
#
# It does, in order:
#   1. resolves the checkout, the ansible venv and the tracked branch from
#      /etc/homelab-infra/lab-run.env (written by rundeck/bootstrap-rundeck.sh),
#      from the environment, or from its own location
#   2. echoes the checkout's commit; it runs the checkout as it stands and never
#      changes it (Reimport Jobs is the one path that moves the runner checkout)
#   3. enforces Seed/Vault mode and unlocks Vaultwarden before mutation
#   4. runs config-doctor.sh — a missing key fails here, at the front door,
#      instead of as a stack trace mid-provision
#   5. runs ansible-playbook through with-proxmox-env.sh, which exports the
#      PROXMOX_API_* environment the community.proxmox dynamic inventory reads
#
# Job files pass literal strings with --option <var> <value> or, for names
# validated before preflight, --instance-option <var> <value>.
# Path policy lives here, in one file: the lesson of commit 059316a,
# where one wrapper bug failed all 15 jobs identically and one wrapper fix
# repaired them all.
#
# Environment (all optional — the env file supplies them on a bootstrapped runner):
#   LAB_REPO       path to the checkout            (default: this script's repo root)
#   LAB_VENV       ansible venv root               (default: /opt/homelab-ansible)
#   LAB_BRANCH     branch to track                 (default: master)
#   LAB_DOCTOR     0 disables the config check     (default: 1)
#   LAB_LOG_BRIEF  1 prints only what a reader who pays per line needs (an LLM agent):
#                  no colour codes, no routine progress lines, no TLS warning, a one-line
#                  config check, and only TASK banners that report something (see
#                  ansible/callback_plugins/homelab.py). Failures print in full.
#                  (default: unset; Rundeck jobs never set it)
#   LAB_SSH_KEY    private key used for guests and delegated PVE node commands
#                  (default: unset; bootstrapped runner supplies it)
#   LAB_ENV_FILE   env file to source              (default: /etc/homelab-infra/lab-run.env)
#   LAB_SECRETS_FILE  temporary Seed input          (default: <env dir>/secrets.env)
#   LAB_SECRETS_DIR   temporary generated Seed data (default: <env dir>/secrets.d)
#   LAB_STATE_DIR     durable non-secret state      (default: <env dir>/state)
#   BW_SERVER         public HTTPS Vaultwarden URL
#   SSL_CERT_FILE, REQUESTS_CA_BUNDLE, CURL_CA_BUNDLE, NODE_EXTRA_CA_CERTS
#                     CA bundle paths; exported from the env file when not already set
#   BW_CLIENTID, BW_CLIENTSECRET, BW_PASSWORD — secure runner inputs for Vault mode;
#                     when absent, read from the vaulted config/vaultwarden.yml
#   ANSIBLE_VAULT_PASSWORD_FILE, ANSIBLE_VAULT_IDENTITY_LIST, LAB_VAULT_PASSWORD
#                     the Ansible Vault password for config/vaultwarden.yml (a terminal
#                     prompts when none is set); see ansible/scripts/vaultwarden-login.py

set -euo pipefail

unset HOMELABINFRA_VAULT_JSON HOMELABINFRA_EDGE_VAULT_JSON HOMELABINFRA_VAULT_FILE

log() { printf '\033[1;36m[lab-run]\033[0m %s\n' "$*"; }
# Routine progress: shown in a full log, dropped in a brief one.
if [ "${LAB_LOG_BRIEF:-}" = "1" ]; then
  log_detail() { :; }
  log() { printf '[lab-run] %s\n' "$*"; }
else
  log_detail() { log "$@"; }
fi
die() { printf '\033[1;31m[lab-run] ERROR:\033[0m %s\n' "$*" >&2; exit 1; }

[ "$#" -ge 1 ] || die "usage: lab-run <playbook> [ansible-playbook args...]"

# Bootstrap installs lab-run as a symlink. Resolve the running source before
# loading helpers.
_lab_source="$(readlink -f -- "${BASH_SOURCE[0]}")"
_self_repo="$(cd -- "$(dirname -- "$_lab_source")/../.." && pwd -P)"

playbook="$1"; shift
_lab_options=()
_lab_ansible_args=()
_lab_arg_app=""
_lab_arg_instance=""
while [ "$#" -gt 0 ]; do
  case "$1" in
    --option|--instance-option)
      [ "$#" -ge 3 ] || die "$1 requires a variable name and a value"
      _lab_options+=("$1" "$2" "$3")
      case "$2" in
        app) _lab_arg_app="$3" ;;
        instance) _lab_arg_instance="$3" ;;
      esac
      shift 3 ;;
    *)
      # Keep recognizing the original CLI form for the Caddy recovery path.
      case "$1" in
        app=*) _lab_arg_app="${1#app=}" ;;
        instance=*) _lab_arg_instance="${1#instance=}" ;;
      esac
      _lab_ansible_args+=("$1")
      shift ;;
  esac
done

# ── Resolve configuration ─────────────────────────────────────────────────────
# The env file is written once at bootstrap and is the only place a path lives on
# the host. Values already in the environment win, so a job or an operator can
# override any of them for one run without editing anything.
LAB_ENV_FILE="${LAB_ENV_FILE:-/etc/homelab-infra/lab-run.env}"
_lab_configured=0
if [ -r "$LAB_ENV_FILE" ]; then
  _lab_configured=1
  while IFS='=' read -r _key _value; do
    case "$_key" in
      LAB_REPO|LAB_VENV|LAB_BRANCH|LAB_DOCTOR|LAB_SSH_KEY|LAB_OPTION_DIR|BW_SERVER|RUNDECK_URL|RUNDECK_PROJECT)
        [ -n "${!_key:-}" ] || printf -v "$_key" '%s' "$_value" ;;
    esac
  done < <(grep -E '^(LAB_[A-Z_]+|BW_SERVER|RUNDECK_URL|RUNDECK_PROJECT)=' "$LAB_ENV_FILE" || true)

  # CA bundle paths bootstrap preserves in the env file (rundeck/preserve-tls-env.py).
  # Export them so verified HTTPS — the DNS provider API, Vaultwarden behind a
  # private or staging CA — trusts what the operator declared. bootstrap reaches here
  # through sudo, which drops the caller's environment, so the file is the only source.
  # The helper validates each path and shell-quotes its value, so eval sees one literal
  # assignment per line. An unusable setting only warns and the run continues.
  _lab_tls_env="$(python3 "$_self_repo/rundeck/preserve-tls-env.py" "$LAB_ENV_FILE")" \
    || { log "WARNING: ignoring unusable CA settings in $LAB_ENV_FILE"; _lab_tls_env=""; }
  while IFS= read -r _line; do
    [ -n "$_line" ] || continue
    _key="${_line%%=*}"
    [ -n "${!_key:-}" ] || eval "export $_line"
  done <<< "$_lab_tls_env"
fi

_lab_option_args=()
if [ "${#_lab_options[@]}" -gt 0 ]; then
  _lab_option_python="${LAB_VENV:-/opt/homelab-ansible}/bin/python3"
  [ -x "$_lab_option_python" ] || _lab_option_python=python3
  _lab_option_vars="$(cd "$_self_repo/ansible" && "$_lab_option_python" -m scripts.job_options "${_lab_options[@]}")" || exit 1
  _lab_option_args=(--extra-vars "$_lab_option_vars")
fi

# These files are a bounded Seed-mode bridge only. After the marker exists they are never
# sourced; Vaultwarden supplies the Proxmox token, admin token, and runner SSH identity.
LAB_SECRETS_FILE="${LAB_SECRETS_FILE:-${LAB_ENV_FILE%/*}/secrets.env}"
LAB_SECRETS_DIR="${LAB_SECRETS_DIR:-${LAB_ENV_FILE%/*}/secrets.d}"
LAB_STATE_DIR="${LAB_STATE_DIR:-${LAB_ENV_FILE%/*}/state}"
LAB_VAULT_MARKER="${LAB_VAULT_MARKER:-$LAB_STATE_DIR/vault-mode}"

_lab_load_secrets() {
  [ -r "$1" ] || return 0
  while IFS= read -r _line; do
    # Split only the first separator; read's IFS splitting drops one trailing '='.
    _key="${_line%%=*}"
    _value="${_line#*=}"
    case "$_key" in
      PROXMOX_API_TOKEN|PROXMOX_API_TOKEN_ID|PROXMOX_API_USER|VAULTWARDEN_ADMIN_TOKEN|LAB_DNS_API_KEY|LAB_DNS_API_SECRET|LAB_MAIL_PASSWORD)
        [ -n "${!_key:-}" ] || export "$_key=$_value" ;;
    esac
  done < <(grep -E '^[A-Z_]+=' "$1" || true)
}

# Seed files are inaccessible to ordinary jobs after cutover, even if somebody
# recreates them. Explicit recovery removes the marker before invoking Seed mode.
if [ ! -f "$LAB_VAULT_MARKER" ] && [ "${LAB_SEED_MODE:-0}" = "1" ]; then
  _lab_load_secrets "$LAB_SECRETS_FILE"
  for _secret_file in "$LAB_SECRETS_DIR"/*.env; do
    _lab_load_secrets "$_secret_file"
  done
  # The operator's pre-generated seed (bootstrap-rundeck.sh, LAB_CONFIG_DIR) has the vault
  # contract's shape, so a Seed-mode run reads it as its vault and the callback masks it.
  # A Vault-preflight run (Cutover) replaces this with the real contract below.
  if [ -r "$LAB_SECRETS_DIR/seed.json" ]; then
    export HOMELABINFRA_VAULT_FILE="$LAB_SECRETS_DIR/seed.json"
  fi
fi

# Key-Storage-backed secure options arrive as environment variables in Rundeck
# OSS. Never interpolate them into an inline script or a command argument.
[ -n "${BW_CLIENTID:-}" ] || export BW_CLIENTID="${RD_OPTION_BW_CLIENTID:-}"
[ -n "${BW_CLIENTSECRET:-}" ] || export BW_CLIENTSECRET="${RD_OPTION_BW_CLIENTSECRET:-}"
[ -n "${BW_PASSWORD:-}" ] || export BW_PASSWORD="${RD_OPTION_BW_PASSWORD:-}"
[ -n "${VAULTWARDEN_ADMIN_TOKEN:-}" ] || export VAULTWARDEN_ADMIN_TOKEN="${RD_OPTION_VAULTWARDEN_ADMIN_TOKEN:-}"
[ -n "${RUNDECK_API_TOKEN:-}" ] || export RUNDECK_API_TOKEN="${RD_OPTION_RUNDECK_API_TOKEN:-}"
[ -n "${CLOUDFLARE_API_TOKEN:-}" ] || export CLOUDFLARE_API_TOKEN="${RD_OPTION_CLOUDFLARE_API_TOKEN:-}"

# Fall back to this script's own location: ansible/scripts/lab-run.sh -> repo root.
LAB_REPO="${LAB_REPO:-$_self_repo}"
LAB_VENV="${LAB_VENV:-/opt/homelab-ansible}"
LAB_BRANCH="${LAB_BRANCH:-master}"
LAB_DOCTOR="${LAB_DOCTOR:-1}"
BW_SERVER="${BW_SERVER:-}"
export BW_SERVER RUNDECK_URL RUNDECK_PROJECT LAB_STATE_DIR LAB_BRANCH

[ -d "$LAB_REPO/ansible" ] || die "no ansible/ under LAB_REPO=$LAB_REPO"

ANSIBLE_PLAYBOOK="$LAB_VENV/bin/ansible-playbook"
[ -x "$ANSIBLE_PLAYBOOK" ] || {
  ANSIBLE_PLAYBOOK="$(command -v ansible-playbook || true)"
  [ -n "$ANSIBLE_PLAYBOOK" ] || die "ansible-playbook not found in $LAB_VENV/bin or on PATH"
}

if [ -d "$LAB_REPO/.git" ]; then
  # Exported as well as logged: ansible/callback_plugins/homelab.py prints it in the
  # run header, so the revision sits next to the result rather than scrolled off the
  # top of the pane. A checkout without git simply omits the row.
  LAB_REVISION="$(git -C "$LAB_REPO" log --oneline -1 2>/dev/null || echo unknown)"
  export LAB_REVISION
  log_detail "revision $LAB_REVISION"
fi

# Rundeck's log viewer renders ANSI sequences, but ansible sees a pipe rather than a
# terminal under any job runner and drops colour on its own. Forcing it is what makes
# the callback's red FAILED red in the browser. NO_COLOR still wins, and an operator
# capturing a log to a file can set ANSIBLE_NOCOLOR=1 for one run.
if [ "${LAB_LOG_BRIEF:-}" = "1" ]; then
  # Colour codes and the repeated self-signed-certificate warning cost a reader per line
  # and say nothing the first run did not. The warning's text is matched, not its class,
  # because a -W category must import before Python starts.
  export ANSIBLE_NOCOLOR=1
  export PYTHONWARNINGS="${PYTHONWARNINGS:+$PYTHONWARNINGS,}ignore:Unverified HTTPS request"
elif [ -z "${ANSIBLE_FORCE_COLOR:-}" ] && [ -z "${NO_COLOR:-}" ] && [ -z "${ANSIBLE_NOCOLOR:-}" ]; then
  export ANSIBLE_FORCE_COLOR=1
fi

# In Vault mode the runner key is deliberately absent from disk: cutover removes it
# once the canonical item verifies, and the Vaultwarden preflight writes it into the
# session temp directory on every run. An unreadable path is therefore the expected
# state after cutover, and only Seed mode can insist on the file. A Vault-mode run
# whose vault has no key still dies in that preflight, naming the missing field.
if [ -n "${LAB_SSH_KEY:-}" ]; then
  if [ -r "$LAB_SSH_KEY" ]; then
    export ANSIBLE_PRIVATE_KEY_FILE="${ANSIBLE_PRIVATE_KEY_FILE:-$LAB_SSH_KEY}"
  elif [ ! -f "$LAB_VAULT_MARKER" ]; then
    die "LAB_SSH_KEY is not readable: $LAB_SSH_KEY"
  fi
fi

cd "$LAB_REPO/ansible"

# ── Seed/cutover guard and Vaultwarden preflight ──
_lab_seed_allowed=0
_lab_recovery=0
case "$playbook" in
  playbooks/apps/vaultwarden.yml|playbooks/apps/caddy.yml|\
  playbooks/maintenance/vaultwarden-enroll.yml|\
  playbooks/maintenance/vaultwarden-cutover.yml|\
  playbooks/maintenance/vaultwarden-recovery.yml)
    _lab_seed_allowed=1 ;;
esac
[ "$playbook" = "playbooks/maintenance/vaultwarden-recovery.yml" ] && _lab_recovery=1

# Edge runs deploy or remove Caddy. Caddy serves BW_SERVER, so in Vault mode these are the
# runs that may fall back to the edge copy in config/vaultwarden.yml when Vaultwarden does
# not answer. Removal is matched the way remove.yml resolves its app: `app`, else `instance`.
_lab_edge_run=0
case "$playbook" in
  playbooks/apps/caddy.yml) _lab_edge_run=1 ;;
  playbooks/apps/remove.yml)
    if [ "${_lab_arg_app:-$_lab_arg_instance}" = caddy ]; then _lab_edge_run=1; fi ;;
esac

if [ ! -f "$LAB_VAULT_MARKER" ]; then
  if [ "${LAB_SEED_MODE:-0}" != "1" ] || [ "$_lab_seed_allowed" != "1" ]; then
    die "runner is in Seed mode; ordinary jobs are disabled. Complete Vaultwarden enrollment and run Vaultwarden Cutover."
  fi
  log "Seed mode — allowing explicit bootstrap/recovery playbook $playbook"
elif [ "${LAB_SEED_MODE:-0}" = "1" ] && [ "$playbook" != "playbooks/maintenance/vaultwarden-recovery.yml" ]; then
  die "runner is already in Vault mode; LAB_SEED_MODE cannot bypass Vaultwarden"
fi

_vault_tmp=""
_lab_playbook_pid=""
_vault_cleanup() {
  if [ -n "$_vault_tmp" ]; then
    bw lock >/dev/null 2>&1 || true
    bw logout >/dev/null 2>&1 || true
    rm -rf -- "$_vault_tmp"
  fi
  unset BW_SESSION HOMELABINFRA_VAULT_FILE
}

_vault_open_session() {
  trap _vault_cleanup EXIT
  trap '
    if [ -n "$_lab_playbook_pid" ]; then
      kill -TERM "$_lab_playbook_pid" 2>/dev/null || true
    fi
    exit 130
  ' HUP INT TERM

  local _tmp_base="${TMPDIR:-/tmp}"
  [[ "$_tmp_base" = /* ]] || _tmp_base="$PWD/$_tmp_base"
  _vault_tmp="$(mktemp -d "$_tmp_base/homelab-bw.XXXXXX")" \
    || die "could not create the private Vaultwarden session directory"
  chmod 0700 "$_vault_tmp"
  export BITWARDENCLI_APPDATA_DIR="$_vault_tmp"
}

_vault_preflight() {
  command -v bw >/dev/null 2>&1 || die "Bitwarden CLI (bw) is not installed"
  [ -n "$BW_SERVER" ] || die "BW_SERVER is not configured"
  [ -n "${BW_CLIENTID:-}" ] || die "BW_CLIENTID was not supplied by a secure job option or config/vaultwarden.yml"
  [ -n "${BW_CLIENTSECRET:-}" ] || die "BW_CLIENTSECRET was not supplied by a secure job option or config/vaultwarden.yml"
  [ -n "${BW_PASSWORD:-}" ] || die "BW_PASSWORD was not supplied by a secure job option or config/vaultwarden.yml"

  bw config server "$BW_SERVER" >/dev/null 2>&1 \
    || die "Vaultwarden preflight failed while configuring the server URL"

  # `bw config server` only writes local app data, so it succeeds even when Vaultwarden is
  # down. The failure then surfaced at `bw login` as "API-key authentication", which points
  # the reader at a rotated credential when the real cause is a stopped service — it caused
  # exactly that misdiagnosis on 2026-08-03, during the run that deliberately stopped
  # Vaultwarden to prove this guard works.
  #
  # The probe DIAGNOSES ONLY — it never decides whether to continue. A reachability check
  # that could veto the run would be a second, weaker gate standing in front of the real
  # one, and it would stop a lab whose vault serves the API but not /alive, or that reaches
  # it by a path curl does not share. `bw login` stays the sole arbiter; the probe only
  # chooses which explanation is printed when login fails. It is skipped when curl is
  # absent, so the preflight gains no new runtime dependency. The single exception is an
  # edge run, below: deploying or removing Caddy, which serves BW_SERVER.
  _vault_reachable=1
  if command -v curl >/dev/null 2>&1; then
    curl -fsS --max-time 10 -o /dev/null "${BW_SERVER%/}/alive" >/dev/null 2>&1 \
      || _vault_reachable=0
  fi

  # Every run logs in afresh, so overlapping runs can trip Vaultwarden's login rate limit
  # (HTTP 429; the Bitwarden CLI prints "Rate limit exceeded"). That is transient: wait out
  # the limiter's window and retry, and never report it as a rejected credential.
  _vault_login_delay="${LAB_VAULT_LOGIN_RETRY_DELAY:-15}"
  _vault_login_attempt=1
  while ! _vault_login_out="$(bw login --apikey 2>&1 </dev/null)"; do
    if ! printf '%s' "$_vault_login_out" | grep -qiE 'rate limit|too many|429'; then
      # The one place the probe decides: an edge run whose login failed because
      # Vaultwarden did not answer. Every other run, and an edge run against a vault that
      # answers, keeps bw login as the sole arbiter.
      if [ "$_vault_reachable" -eq 0 ] && [ "$_lab_edge_run" = "1" ] && [ -s "$_vault_tmp/edge-vault.json" ]; then
        unset _vault_login_out
        _vault_edge_fallback
        return
      fi
      # Vaultwarden's own backup stops it for a few seconds every night. Wait a bounded
      # time for it to answer again and retry the login once; it stays fail-closed.
      if [ "$_vault_reachable" -eq 0 ] && [ -z "${_vault_waited:-}" ]; then
        _vault_waited=1
        _vault_wait="${LAB_VAULT_OUTAGE_WAIT:-90}"
        echo "[lab-run] Vaultwarden at $BW_SERVER did not answer; waiting up to ${_vault_wait}s for it" >&2
        while [ "$_vault_wait" -gt 0 ]; do
          sleep 5
          _vault_wait=$((_vault_wait - 5))
          if curl -fsS --max-time 10 -o /dev/null "${BW_SERVER%/}/alive" >/dev/null 2>&1; then
            _vault_reachable=1
            break
          fi
        done
        [ "$_vault_reachable" -eq 0 ] || continue
      fi
      [ "$_vault_reachable" -eq 1 ] \
        || die "Vaultwarden at $BW_SERVER did not answer. Vault mode is fail-closed, so this deploy stops here having changed nothing. Start Vaultwarden, or use the explicit recovery workflow."
      die "Vaultwarden preflight failed during API-key authentication — the server answered, so this is a credential problem, not an outage"
    fi
    [ "$_vault_login_attempt" -lt 5 ] \
      || die "Vaultwarden kept rate-limiting the automation login (HTTP 429) after $_vault_login_attempt attempts — too many runs are logging in at once. The credential is not the problem; rerun once fewer runs overlap."
    echo "[lab-run] Vaultwarden rate-limited the login (attempt $_vault_login_attempt of 5); retrying in $((_vault_login_delay * _vault_login_attempt))s" >&2
    sleep "$((_vault_login_delay * _vault_login_attempt))"
    _vault_login_attempt=$((_vault_login_attempt + 1))
  done
  unset _vault_login_out
  BW_SESSION="$(bw unlock --passwordenv BW_PASSWORD --raw 2>/dev/null)" \
    || die "Vaultwarden preflight failed while unlocking the automation vault"
  [ -n "$BW_SESSION" ] || die "Vaultwarden returned an empty vault session"
  export BW_SESSION
  bw sync >/dev/null 2>&1 || die "Vaultwarden preflight failed while synchronizing"

  _vault_require=()
  if [ -f "$LAB_VAULT_MARKER" ]; then
    _vault_require=(
      --require homelab-infra/proxmox
      --require homelab-infra/runner
      --require homelab-infra/vaultwarden
    )
  fi
  # Run through the interpreter rather than relying on the exec bit. vault-runtime.py is
  # mode 644 in git, so executing it directly fails with "Permission denied" — and that
  # failure then reports itself as a rejected item set, which it is not. Every other
  # script here is likewise invoked as `bash x.sh` / `python3 x.py`.
  (umask 077; bw list items 2>/dev/null \
    | python3 "$LAB_REPO/ansible/scripts/vault-runtime.py" "${_vault_require[@]}" > "$_vault_tmp/vault.json") \
    || die "Vaultwarden preflight could not write the runtime contract — see the error above"
  export HOMELABINFRA_VAULT_FILE="$_vault_tmp/vault.json"
  _vault_export_runtime
  rm -f -- "$_vault_tmp/edge-vault.json"
  log_detail "Vaultwarden preflight complete"
}

# Caddy is down or being replaced, so Vaultwarden is out of reach behind it. Use the edge
# copy written from the last verified Vaultwarden session. It carries no application
# credentials, and the run cannot write Vaultwarden items, which Caddy does not need.
_vault_edge_fallback() {
  log "Vaultwarden at $BW_SERVER did not answer; this run deploys or removes Caddy, which serves it — using the edge copy in $_lab_login_file"
  export HOMELABINFRA_VAULT_FILE="$_vault_tmp/edge-vault.json"
  _vault_export_runtime
  log "Vaultwarden edge copy loaded"
}

# Export what with-proxmox-env.sh and Ansible read from the contract.
_vault_export_runtime() {
  local _runtime_exports
  _runtime_exports="$(python3 -c '
import json, shlex, sys
d=json.load(sys.stdin)
p=d.get("proxmox", {})
v=d.get("vaultwarden", {})
for key, value in (("PROXMOX_API_TOKEN", p.get("api_token_secret", "")),
                   ("VAULTWARDEN_ADMIN_TOKEN", v.get("admin_token", ""))):
    if value:
        print("export %s=%s" % (key, shlex.quote(value)))
' < "$HOMELABINFRA_VAULT_FILE")" || die "could not read the Vaultwarden runtime contract"
  eval "$_runtime_exports"

  _vault_ssh_key="$_vault_tmp/ssh-key"
  if (umask 077; python3 -c '
import json, sys
value=json.load(sys.stdin).get("runner", {}).get("ssh_private_key", "")
if not value:
    raise SystemExit(3)
sys.stdout.write(value.rstrip("\n") + "\n")
' < "$HOMELABINFRA_VAULT_FILE" > "$_vault_ssh_key"); then
    export ANSIBLE_PRIVATE_KEY_FILE="$_vault_ssh_key"
  elif [ -f "$LAB_VAULT_MARKER" ]; then
    die "homelab-infra/runner has no ssh_private_key field"
  fi
}

# Rundeck supplies the automation login from Key Storage. Any other caller — an operator
# or agent running this script directly — supplies only the Ansible Vault password, and
# the login comes from config/vaultwarden.yml (written by the Vaultwarden Login File job).
# A file that cannot be decrypted stops the run here: it is never a reason to skip the
# preflight. The password source is consumed once and then unset, because a prompt or
# stdin cannot be read a second time. An edge run keeps a LAB_VAULT_PASSWORD value, which
# can be reused, to refresh the edge copy after the preflight. The Vaultwarden Login File
# playbook rewrites that file, so it gets the LAB_VAULT_PASSWORD value back after loading.
_lab_login_file="$LAB_REPO/config/vaultwarden.yml"
_lab_edge_password=""
_lab_load_login() {
  local _py _exports _id="${BW_CLIENTID:-}" _secret="${BW_CLIENTSECRET:-}" _password="${BW_PASSWORD:-}"
  local _edge_output=()
  [ "$_lab_edge_run" != "1" ] || _edge_output=("$_vault_tmp/edge-vault.json")
  _py="$(bash scripts/resolve-python.sh "$ANSIBLE_PLAYBOOK")" || die "no python3 with PyYAML for $_lab_login_file"
  _exports="$("$_py" scripts/vaultwarden-login.py read "$_lab_login_file" "${_edge_output[@]}")" \
    || die "could not read the Vaultwarden login from $_lab_login_file — supply its Ansible Vault password (see ansible/README.md)"
  # The helper prints three shell-quoted export lines. Values already supplied win.
  eval "$_exports"
  [ -z "$_id" ] || BW_CLIENTID="$_id"
  [ -z "$_secret" ] || BW_CLIENTSECRET="$_secret"
  [ -z "$_password" ] || BW_PASSWORD="$_password"
  unset ANSIBLE_VAULT_PASSWORD_FILE ANSIBLE_VAULT_IDENTITY_LIST LAB_VAULT_PASSWORD
  log_detail "Vaultwarden login loaded from $_lab_login_file"
}

if { [ -f "$LAB_VAULT_MARKER" ] || [ "${LAB_VAULT_PREFLIGHT:-0}" = "1" ]; } \
   && [ "$_lab_recovery" != "1" ]; then
  _vault_open_session
  if [ "$_lab_edge_run" = "1" ]; then
    _lab_edge_password="${LAB_VAULT_PASSWORD:-}"
  fi
  _lab_login_file_password=""
  if [ "$playbook" = "playbooks/maintenance/vaultwarden-login-file.yml" ]; then
    _lab_login_file_password="${LAB_VAULT_PASSWORD:-}"
  fi
  if { [ -z "${BW_CLIENTID:-}" ] || [ -z "${BW_CLIENTSECRET:-}" ] || [ -z "${BW_PASSWORD:-}" ] \
       || { [ "$_lab_edge_run" = "1" ] && [ -n "$_lab_edge_password" ]; }; } \
     && [ -f "$_lab_login_file" ]; then
    _lab_load_login
  fi
  _vault_preflight
  # A verified session refreshes the edge copy, so the next edge run that finds
  # Vaultwarden down uses current values. Best-effort: the copy is a fallback only.
  if [ -n "$_lab_edge_password" ] && [ -n "${BW_SESSION:-}" ]; then
    if LAB_VAULT_PASSWORD="$_lab_edge_password" \
       "$(bash scripts/resolve-python.sh "$ANSIBLE_PLAYBOOK")" scripts/vaultwarden-login.py \
       write "$_lab_login_file" >/dev/null; then
      log "Vaultwarden edge copy refreshed in $_lab_login_file"
    else
      log "Vaultwarden edge copy not refreshed — run Vaultwarden Login File"
    fi
  fi
  _lab_edge_password=""
  if [ -n "$_lab_login_file_password" ]; then
    export LAB_VAULT_PASSWORD="$_lab_login_file_password"
  fi
  _lab_login_file_password=""
fi

# ── Validate config before anything mutates ───────────────────────────────────
# Recovery is exempt, and must be: it is the one path back to Seed mode, and it runs
# precisely when Vaultwarden cannot be reached. It skips the vault preflight by design,
# so no Proxmox token is resolved, so the doctor fails on a missing api_token_secret —
# which made break-glass unreachable exactly when it was needed. Restoring the token from
# a seed file does not help either: seed files are ignored while the marker exists, and
# removing the marker is what recovery is for. The playbook reads no config; it asserts a
# typed confirmation and removes the marker, touching no infrastructure.
if [ "$LAB_DOCTOR" != "0" ] && [ "$_lab_recovery" != "1" ]; then
  # A brief log holds the doctor's report back and prints it only when it fails.
  _lab_doctor() {
    PYTHON="${PYTHON:-$LAB_VENV/bin/python3}" bash scripts/config-doctor.sh "$LAB_REPO/config"
  }
  _lab_doctor_status=0
  if [ "${LAB_LOG_BRIEF:-}" = "1" ]; then
    _lab_doctor_out="$(_lab_doctor 2>&1)" || { _lab_doctor_status=$?; printf '%s\n' "$_lab_doctor_out"; }
  else
    _lab_doctor || _lab_doctor_status=$?
  fi
  [ "$_lab_doctor_status" -eq 0 ] \
    || die "config-doctor found errors — nothing was changed. Fix them with the Configure App job, or see Get Config."
fi

# ── Instance lists for the job forms ──────────────────────────────────────────
# Every generated per-application job offers its instances as a dropdown sourced from
# these files. Rewriting them before and after Ansible is what keeps the lists current
# without a reimport: a Configure job publishes the file it just created before it exits,
# so the next form already contains it. Best-effort — a lab whose runner has no such
# directory still runs every job, it just types instance names instead of picking them.
LAB_OPTION_DIR="${LAB_OPTION_DIR:-/var/lib/rundeck/app-instances}"
_lab_refresh_instance_lists() {
  [ "$_lab_configured" = "1" ] || return 0
  "$LAB_VENV/bin/python3" "$LAB_REPO/ansible/scripts/app-instances.py" \
    --repo "$LAB_REPO" --out "$LAB_OPTION_DIR" \
    || log "instance lists not refreshed — the job forms fall back to typed names"
}
_lab_refresh_instance_lists

# ── Run ───────────────────────────────────────────────────────────────────────
[ -f "$playbook" ] || die "playbook not found: $LAB_REPO/ansible/$playbook"

log_detail "ansible-playbook $playbook ${_lab_ansible_args[*]}"
# Recovery runs without the Proxmox wrapper for the same reason it runs without the
# doctor: it reaches no Proxmox API and cannot resolve a token when the vault is down,
# which is when it runs. Every other playbook goes through the wrapper, which resolves
# the connection and fails loudly if it cannot.
_lab_run_status=0
set -- "${_lab_ansible_args[@]}" "${_lab_option_args[@]}"
if [ "$_lab_recovery" = "1" ]; then
  "$ANSIBLE_PLAYBOOK" -i inventory/ "$playbook" "$@" || _lab_run_status=$?
elif [ -n "$_vault_tmp" ]; then
  # Waiting on the child lets Bash run the cleanup trap on a signal sent to lab-run alone.
  bash scripts/with-proxmox-env.sh ../config/proxmox.yml \
    "$ANSIBLE_PLAYBOOK" -i inventory/ "$playbook" "$@" <&0 &
  _lab_playbook_pid=$!
  wait "$_lab_playbook_pid" || _lab_run_status=$?
  _lab_playbook_pid=""
else
  bash scripts/with-proxmox-env.sh ../config/proxmox.yml \
    "$ANSIBLE_PLAYBOOK" -i inventory/ "$playbook" "$@" || _lab_run_status=$?
fi

# Configure App writes config/apps/<instance>.yml during the playbook. Refresh again after
# it returns so the new instance is present when the operator opens the next job form; the
# pre-run refresh alone was necessarily one execution behind.
_lab_refresh_instance_lists
exit "$_lab_run_status"
