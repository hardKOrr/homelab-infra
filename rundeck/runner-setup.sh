#!/usr/bin/env bash
# Runner guest setup, invoked as root by bootstrap-rundeck.sh from its private clone.
# Inputs are inherited from the bootstrap guest environment; the caller owns cleanup.
set -euo pipefail
SETUP_REPO="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)"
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
"$VENV_DIR/bin/python3" "$SETUP_REPO/rundeck/preserve-tls-env.py" "$LAB_ETC/lab-run.env" > "$tls_env"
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

# A JDK upgraded under a running rundeckd makes every job fail until it restarts.
# Install the root timer from the same trusted checkout as this setup script.
say "rundeckd restart after Java upgrades"
rjr_files="$SETUP_REPO/ansible/files/runner"
rjr_script_change="$(install -Cv -m 0755 -o root -g root "$rjr_files/rundeckd-java-restart.sh" /usr/local/sbin/rundeckd-java-restart)"
rjr_unit_change="$(install -Cv -m 0644 -o root -g root \
  "$rjr_files/rundeckd-java-restart.service" "$rjr_files/rundeckd-java-restart.timer" /etc/systemd/system/)"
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
