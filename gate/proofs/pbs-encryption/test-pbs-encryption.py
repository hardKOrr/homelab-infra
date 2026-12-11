#!/usr/bin/env python3
"""Exercise client-side encryption of PBS backups: the key's creation and reuse, the PVE
storage entry, the shared client script, and the refresh of every stored client setting.

The production files run unchanged against fake `proxmox-backup-client`, `k3s`, `unshare`
and `mount` executables and a stub of the Vaultwarden write. The test proves:
- Deploy PBS creates the key when `homelab-infra/backups` has none and stores it once;
- a stored key is reused and never replaced, and with encryption off none is created;
- the PVE storage entry carries the key when encryption is on and drops it when it is off;
- the client script puts the key only in its own key file, encrypts a backup it is given a
  key for, reads encrypted and plain points with it, and stops with status 6 before any
  restore when an encrypted point is to be read and there is no key;
- the Vaultwarden recovery refuses to start without the key in its seed inputs;
- refresh-pbs-client-settings.yml rewrites every guest settings file and Kubernetes
  Secret, removes the key when encryption is off, changes nothing on a second run, and
  names a guest and a namespace it cannot reach while still refreshing the rest.

Guards against: a backup written in plain chunks while encryption is on, an unreadable
encrypted restore, a replaced key, or a stored setting left on the old key or token.
"""

import json
import os
import shutil
import stat
import subprocess
import tempfile
from pathlib import Path

import sys

import yaml

sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents if (p / "repo_root.py").is_file())))
from repo_root import ROOT as repo  # noqa: E402
ansible = Path.home() / ".venvs/homelab-ansible/bin/ansible-playbook"
if not ansible.exists():
    ansible = Path(shutil.which("ansible-playbook") or ansible)

KEY = json.dumps({"kdf": None, "data": "c2VjcmV0LWtleS1ieXRlcw==", "fingerprint": "aa:bb:cc"})
OTHER_KEY = json.dumps({"kdf": None, "data": "b3RoZXI=", "fingerprint": "dd:ee:ff"})


def write_exec(path, body):
    path.write_text(body)
    path.chmod(0o755)


def play(root, playbook, inventory="localhost,", extra=(), env=None):
    path = root / "play.yml"
    path.write_text(yaml.safe_dump(playbook))
    full_env = os.environ | {
        "PATH": f"{root / 'bin'}{os.pathsep}{os.environ['PATH']}",
        "PBS_TEST_ROOT": str(root),
        "ANSIBLE_NOCOLOR": "1",
        "ANSIBLE_STDOUT_CALLBACK": "default",
        "ANSIBLE_HOST_KEY_CHECKING": "False",
    } | (env or {})
    return subprocess.run(
        [str(ansible), "-i", inventory, "-c", "local", *extra, str(path)],
        cwd=root, env=full_env, capture_output=True, text=True,
    )


# ── 1. Key creation and reuse (roles/pbs/tasks/encryption-key.yml) ───────────────────────

FAKE_KEY_CLIENT = f"""#!/bin/sh
# proxmox-backup-client key create --kdf none <path>
[ "$1 $2 $3 $4" = "key create --kdf none" ] || {{ echo "unexpected client call: $*" >&2; exit 9; }}
printf '%s' '{KEY}' > "$5"
echo created >> "$PBS_TEST_ROOT/key-creates.log"
echo "Encryption key fingerprint: aa:bb:cc"
"""

STUB_UPSERT = """\
- name: Stub the Vaultwarden write
  ansible.builtin.shell: |
    printf '%s\\n' '{{ vault_item_name }} {{ vault_item_fields | to_json }} merge={{ vault_item_merge | default(false) }}' >> "$PBS_TEST_ROOT/upserts.log"
  changed_when: false
  no_log: true
"""


def encryption_key_case(root, encryption, vault_key, native=False, expect_ok=True):
    for log in ("key-creates.log", "upserts.log", "client-installs.log"):
        (root / log).unlink(missing_ok=True)
    result = play(root, [{
        "hosts": "localhost",
        "gather_facts": False,
        "vars": {
            "homelabinfra_no_log": True,
            "pbs_manager_argv": ["proxmox-backup-manager"],
            "pbs_native": native,
            "homelabinfra_config": {"infrastructure": {"backups": {"encryption": encryption}}},
            "homelabinfra_infra": {"backups": {"encryption_key": vault_key} if vault_key else {}},
        },
        "tasks": [
            {"ansible.builtin.include_tasks": str(root / "ansible/roles/pbs/tasks/encryption-key.yml")},
            {"ansible.builtin.copy": {"dest": str(root / "result.json"),
                                      "content": "{{ {'key': _pbs_encryption_key} | to_json }}"}},
        ],
    }])
    assert (result.returncode == 0) == expect_ok, result.stdout + result.stderr
    assert "secret-key-bytes" not in result.stdout + result.stderr and "c2VjcmV0" not in result.stdout, \
        "the key reached the job output"
    if not expect_ok:
        return result
    creates = (root / "key-creates.log").read_text().count("created") if (root / "key-creates.log").exists() else 0
    upserts = (root / "upserts.log").read_text().splitlines() if (root / "upserts.log").exists() else []
    return json.loads((root / "result.json").read_text())["key"], creates, upserts


def check_key_creation():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "bin").mkdir()
        write_exec(root / "bin/proxmox-backup-client", FAKE_KEY_CLIENT)
        (root / "ansible/roles/pbs/tasks").mkdir(parents=True)
        (root / "ansible/tasks/bitwarden").mkdir(parents=True)
        (root / "ansible/tasks/backup").mkdir(parents=True)
        shutil.copy(repo / "ansible/tasks/backup/pbs-client-key-create.yml", root / "ansible/tasks/backup")
        shutil.copy(repo / "ansible/roles/pbs/tasks/encryption-key.yml", root / "ansible/roles/pbs/tasks")
        (root / "ansible/tasks/register-secret.yml").write_text("---\n- ansible.builtin.meta: noop\n")
        (root / "ansible/tasks/bitwarden/upsert-item.yml").write_text(STUB_UPSERT)
        (root / "ansible/tasks/backup/pbs-client-install.yml").write_text(
            "---\n- ansible.builtin.shell: echo installed >> \"$PBS_TEST_ROOT/client-installs.log\"\n  changed_when: false\n")

        key, creates, upserts = encryption_key_case(root, True, "")
        assert key == KEY and creates == 1, "a lab with no key gets one"
        assert len(upserts) == 1 and upserts[0].startswith("homelab-infra/backups ") \
            and "merge=True" in upserts[0], upserts
        assert json.loads(upserts[0].split(" ", 1)[1].rsplit(" merge=", 1)[0]) == {"encryption_key": KEY}, \
            "the key is stored whole, in the field `encryption_key`, without dropping the item's other fields"

        assert not (root / "client-installs.log").exists(), "a Docker or Kubernetes PBS installs no client"
        encryption_key_case(root, True, "", native=True)
        assert (root / "client-installs.log").exists(), "a fresh native PBS guest gets the client before the key"

        # No client where the key is made: stop with a clear message, create and store nothing.
        (root / "bin/proxmox-backup-client").rename(root / "bin/hidden-client")
        result = encryption_key_case(root, True, "", expect_ok=False)
        assert "proxmox-backup-client is not installed" in result.stdout
        assert not (root / "upserts.log").exists() or not (root / "upserts.log").read_text()
        (root / "bin/hidden-client").rename(root / "bin/proxmox-backup-client")

        key, creates, upserts = encryption_key_case(root, True, OTHER_KEY)
        assert key == OTHER_KEY and creates == 0 and upserts == [], "a stored key is reused, never replaced"

        key, creates, upserts = encryption_key_case(root, False, "")
        assert key == "" and creates == 0 and upserts == [], "no key is made while encryption is off"
        key, creates, upserts = encryption_key_case(root, False, OTHER_KEY)
        assert key == "" and creates == 0, "encryption off exports no key, so PVE's entry drops it"


# ── 2. The PVE storage entry (tasks/bootstrap/configure-pbs.yml) ─────────────────────────

def check_pve_storage_entry():
    for path, names in [
        ("ansible/tasks/bootstrap/configure-pbs.yml",
         ["PBS | Register PBS as a PVE storage backend", "PBS | Repair PVE storage endpoint and rotated API credentials"]),
        ("ansible/tasks/bootstrap/configure-pbs-second-copy.yml",
         ["PBS second copy | Register PVE storage backend for restores",
          "PBS second copy | Repair PVE storage credentials and fingerprint"]),
    ]:
        tasks = yaml.safe_load((repo / path).read_text())
        for name in names:
            task = next(t for t in tasks if t.get("name") == name)
            body = task["ansible.builtin.uri"]["body"]
            assert isinstance(body, str) and "encryption-key" in body, f"{name} must carry the key"
            assert task["no_log"] == "{{ homelabinfra_no_log | default(true) }}", f"{name} would print the key"
    text = (repo / "ansible/tasks/bootstrap/configure-pbs.yml").read_text()
    assert "['encryption-key'] | default('')) != _pbs_pve_key_fingerprint" in text, \
        "an entry whose key differs from the lab's is repaired"
    assert "'delete': 'encryption-key'" in text, "encryption off removes the key from the entry"

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "bin").mkdir()
        tasks = yaml.safe_load((repo / "ansible/tasks/bootstrap/configure-pbs.yml").read_text())
        post = next(t for t in tasks if t.get("name") == "PBS | Register PBS as a PVE storage backend")
        put = next(t for t in tasks if t.get("name") == "PBS | Repair PVE storage endpoint and rotated API credentials")
        for task, key in [(post, KEY), (post, ""), (put, KEY), (put, "")]:
            result = play(root, [{
                "hosts": "localhost",
                "gather_facts": False,
                "vars": {"body_expr": task["ansible.builtin.uri"]["body"], "pbs_encryption_key": key,
                         "_pbs_pve_server": "pbs.example.invalid", "_pbs_datastore": "store",
                         "pbs_pve_token_id": "root@pam!pve", "pbs_pve_token_secret": "token",
                         "_pbs_pve_fingerprint": "00:11"},
                "tasks": [{"ansible.builtin.copy": {"dest": str(root / "body.json"),
                                                    "content": "{{ body_expr | to_json }}"}}],
            }])
            assert result.returncode == 0, result.stdout + result.stderr
            body = json.loads((root / "body.json").read_text())
            if key:
                assert body["encryption-key"] == key and "delete" not in body
            elif task is put:
                assert body["delete"] == "encryption-key" and "encryption-key" not in body
            else:
                assert "encryption-key" not in body, "a plain entry is registered without a key"


# ── 3. The client script ─────────────────────────────────────────────────────────────────

FAKE_CLIENT = r'''#!/usr/bin/env python3
import json, os, stat, sys
root = os.environ["PBS_TEST_ROOT"]
state_file = os.path.join(root, "points.json")
points = json.load(open(state_file)) if os.path.exists(state_file) else {}
args = sys.argv[1:]
key_path = os.path.join(os.environ["XDG_CONFIG_HOME"] if "XDG_CONFIG_HOME" in os.environ else os.environ["HOME"] + "/.config",
                        "proxmox-backup", "encryption-key.json")
key = open(key_path).read() if os.path.exists(key_path) else ""
mode = oct(stat.S_IMODE(os.stat(key_path).st_mode)) if key else ""
with open(os.path.join(root, "client.log"), "a") as log:
    log.write(json.dumps({"args": args, "key": key, "mode": mode,
                          "env_key": bool(os.environ.get("PBS_ENCRYPTION_KEY"))}) + "\n")
def save(): json.dump(points, open(state_file, "w"))
if args[:2] == ["snapshot", "list"]:
    print(json.dumps([{"backup-time": p["time"]} for p in points.values() if p["group"] == args[2]]))
elif args[:2] == ["snapshot", "files"]:
    p = points.get(args[2])
    if not p:
        sys.exit(2)
    print(json.dumps([{"filename": f, "crypt-mode": p["mode"]} for f in p["files"]], indent=2))
elif args[0] == "backup":
    t = int(args[args.index("--backup-time") + 1])
    group = "host/" + args[args.index("--backup-id") + 1]
    import time
    name = group + "/" + time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))
    files = [spec.split(":")[0] + ".didx" for spec in args[1:] if ":" in spec and not spec.startswith("--")]
    points[name] = {"group": group, "time": t, "files": files, "mode": "encrypt" if key else "none"}
    save()
elif args[0] == "prune":
    pass
elif args[0] == "restore":
    open(os.path.join(args[3], "restored-" + args[2]), "w").write(args[1])
else:
    sys.exit(9)
'''

FAKE_UNSHARE = r'''#!/usr/bin/env python3
import os, re, subprocess, sys
root = os.environ["PBS_TEST_ROOT"]
args = sys.argv[1:]
shell = args.index("/bin/bash")
script, request = args[shell + 1], args[shell + 2:]
body = re.sub(r"(?<![\w/.])/tmp(?=[/\s])", os.path.join(root, "tmp"), open(script).read())
stage = os.path.join(root, "stage.sh")
open(stage, "w").write(body)
sys.exit(subprocess.run(["/bin/bash", stage] + request).returncode)
'''


def script_case(root, args, config_lines):
    settings = root / "settings.env"
    settings.write_text("\n".join([
        "PBS_REPOSITORY='gate@pbs.example.invalid:store'", "PBS_FINGERPRINT='00:11'",
        "PBS_PASSWORD='gate-only-secret'", "PBS_CLIENT_RUNTIME='native'", "PBS_CLIENT_TMPFS_SIZE='64M'",
        *config_lines]) + "\n")
    (root / "client.log").unlink(missing_ok=True)
    shutil.rmtree(root / "tmp")  # the real tmpfs disappears with each client process
    (root / "tmp").mkdir()
    return subprocess.run(
        [str(root / "pbs-client.sh"), *args], cwd=root, capture_output=True, text=True,
        env=os.environ | {"PATH": f"{root / 'bin'}{os.pathsep}{os.environ['PATH']}", "PBS_TEST_ROOT": str(root),
                          "PBS_CLIENT_CONFIG": str(settings)},
    )


def client_calls(root):
    return [json.loads(line) for line in (root / "client.log").read_text().splitlines()]


def check_client_script():
    # Archive paths may not be under /tmp, which the script keeps for the client's tmpfs.
    with tempfile.TemporaryDirectory(dir="/var/tmp") as tmp:
        root = Path(tmp)
        (root / "bin").mkdir()
        (root / "tmp").mkdir()
        (root / "data").mkdir()
        shutil.copy(repo / "ansible/tasks/backup/scripts/pbs-client.sh", root / "pbs-client.sh")
        write_exec(root / "bin/proxmox-backup-client", FAKE_CLIENT)
        write_exec(root / "bin/unshare", FAKE_UNSHARE)
        write_exec(root / "bin/mount", "#!/bin/sh\n")
        keyfile = root / "settings.key"
        keyfile.write_text(KEY)
        keyfile.chmod(0o600)

        # Encrypted backup: the client finds the key in its own key file only.
        done = script_case(root, ["backup", "--id", "gate-app", "data.pxar:" + str(root / "data")],
                           [f"PBS_ENCRYPTION_KEY_FILE='{keyfile}'"])
        assert done.returncode == 0, done.stdout + done.stderr
        backup = next(c for c in client_calls(root) if c["args"][0] == "backup")
        assert backup["key"] == KEY and backup["mode"] == "0o600" and not backup["env_key"], backup
        assert "secret-key-bytes" not in done.stdout + done.stderr and "c2VjcmV0" not in done.stdout + done.stderr
        encrypted_point = done.stdout.strip().splitlines()[-1]
        points = json.loads((root / "points.json").read_text())
        assert points[encrypted_point]["mode"] == "encrypt"

        # A plain backup while encryption is off: no key file reaches the client.
        done = script_case(root, ["backup", "--id", "gate-plain", "data.pxar:" + str(root / "data")], [])
        assert done.returncode == 0, done.stdout + done.stderr
        assert next(c for c in client_calls(root) if c["args"][0] == "backup")["key"] == ""
        plain_point = done.stdout.strip().splitlines()[-1]
        assert json.loads((root / "points.json").read_text())[plain_point]["mode"] == "none"

        stage = root / "stage"
        stage.mkdir()
        # Restores read both an encrypted and a plain point with the key.
        for point in (encrypted_point, plain_point):
            done = script_case(root, ["extract", "--point", point, f"data.pxar:{stage}"],
                               [f"PBS_ENCRYPTION_KEY_FILE='{keyfile}'"])
            assert done.returncode == 0 and done.stdout.strip().endswith("extracted"), done.stdout + done.stderr
        # A plain point needs no key.
        done = script_case(root, ["extract", "--point", plain_point, f"data.pxar:{stage}"], [])
        assert done.returncode == 0, done.stdout + done.stderr

        # An encrypted point without the key: stop with status 6 before any restore.
        done = script_case(root, ["extract", "--point", encrypted_point, f"data.pxar:{stage}"], [])
        assert done.returncode == 6, done.returncode
        assert "encryption_key" in done.stderr and "nothing was changed" in done.stderr, done.stderr
        assert not any(c["args"][0] == "restore" for c in client_calls(root)), "a restore ran without the key"
        done = script_case(root, ["verify", "--point", encrypted_point, "data.pxar"], [])
        assert done.returncode == 6


# ── 4. Vaultwarden recovery, and the Kubernetes templates ────────────────────────────────

def check_recovery_and_templates():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "bin").mkdir()
        (root / "state").mkdir()
        (root / "state/vault-mode").write_text("")
        (root / "state/cutover-complete").write_text("")
        seed = root / "seed.json"
        recovery = yaml.safe_load((repo / "ansible/playbooks/maintenance/vaultwarden-recovery.yml").read_text())
        play_ = recovery[0]
        # load-user-vars needs the repository's own tree; the gate states the config directly.
        play_["tasks"] = [t for t in play_["tasks"] if t.get("name") != "Load platform vars"]
        for encryption, seed_body, ok in [
            (True, {}, False), (True, {"backups": {"encryption_key": KEY}}, True),
            (False, {}, True),
        ]:
            for marker in ("vault-mode", "cutover-complete"):
                (root / "state" / marker).write_text("")
            seed.write_text(json.dumps(seed_body))
            play_["vars"] = play_["vars"] | {
                "homelabinfra_config": {"infrastructure": {"backups": {"encryption": encryption}}},
                "vault_recovery_confirm": "ENTER-SEED-RECOVERY", "seed_import_file": str(seed),
                "_recovery_state_dir": str(root / "state")}
            result = play(root, [play_])
            assert (result.returncode == 0) == ok, (encryption, seed_body, result.stdout + result.stderr)
            assert (not (root / "state/vault-mode").exists()) == ok, "markers move only when the key is in the seed"
            if not ok:
                assert "backups.encryption_key" in result.stdout and "No marker was changed" in result.stdout
            assert "c2VjcmV0" not in result.stdout and "secret-key-bytes" not in result.stdout

    for name in ("recovery-backup", "recovery-restore"):
        text = (repo / f"ansible/templates/kubernetes/{name}.yaml.j2").read_text()
        assert "key: pbs-encryption-key, optional: true" in text, f"{name} Job takes the key from its Secret"
        assert "proxmox-backup/encryption-key.json" in text, f"{name} Job writes the client's key file"
    restore = (repo / "ansible/templates/kubernetes/recovery-restore.yaml.j2").read_text()
    assert "exit 6" in restore and "nothing was changed" in restore, "the restore Job refuses without the key first"


# ── 5. refresh-pbs-client-settings.yml ───────────────────────────────────────────────────

FAKE_K3S = r'''#!/usr/bin/env python3
import base64, json, os, sys
root = os.environ["PBS_TEST_ROOT"]
state_file = os.path.join(root, "secrets.json")
state = json.load(open(state_file))
args = sys.argv[1:]
assert args[0] == "kubectl", args
args = args[1:]
if args[0] == "get" and args[1] == "cronjobs":
    for name in state:
        print(name.replace("/", " "))
elif args[0] == "get" and args[1] == "secret":
    name = args[args.index("--namespace") + 1] + "/" + args[2]
    if name == "broken/app-backup":
        print("Error from server (Forbidden)", file=sys.stderr)
        sys.exit(1)
    data = state[name]
    print(data.get("pbs-password", "") + "\n" + data.get("pbs-encryption-key", ""), end="")
elif args[0] == "get" and args[1] == "cronjob":
    name = args[args.index("--namespace") + 1] + "/" + args[2]
    print(state[name]["repository"], end="")
elif args[0] == "patch" and args[1] == "cronjob":
    name = args[args.index("--namespace") + 1] + "/" + args[2]
    patch = json.loads(sys.stdin.read())
    state[name]["repository"] = patch["spec"]["jobTemplate"]["spec"]["template"]["spec"]["containers"][0]["env"][0]["value"]
    json.dump(state, open(state_file, "w"))
    open(os.path.join(root, "patches.log"), "a").write(name + " repository\n")
elif args[0] == "patch":
    name = args[args.index("--namespace") + 1] + "/" + args[2]
    patch = json.loads(sys.stdin.read())["data"]
    for key, value in patch.items():
        if value is None:
            state[name].pop(key, None)
        else:
            state[name][key] = value
    json.dump(state, open(state_file, "w"))
    open(os.path.join(root, "patches.log"), "a").write(name + "\n")
else:
    sys.exit(9)
'''


def b64(value):
    import base64
    return base64.b64encode(value.encode()).decode()


def refresh_case(root, key, expect_ok=True):
    tasks_dir = root / "ansible/tasks/backup"
    result = play(root, [{
        "hosts": "localhost",
        "gather_facts": False,
        "vars": {
            "homelabinfra_no_log": True,
            "pbs_refresh_settings_dir": str(root / "guest-settings"),
            "pbs_refresh_script": str(root / "installed-pbs-client.sh"),
            "pbs_api_host": "https://pbs.example.invalid:8007",
            "pbs_api_token_id": "root@pam!ansible",
            "pbs_api_token_secret": "new-token-secret",
            "pbs_backup_fingerprint": "AA:BB",
            "pbs_encryption_key": key,
            "homelabinfra_infra": {"kubernetes": {"nodes": ["node"]}, "backups": {"datastore": "default-store"}},
        },
        "tasks": [{"ansible.builtin.include_tasks": str(tasks_dir / "refresh-pbs-client-settings.yml")}],
    }], inventory=str(root / "inventory.yml"), extra=["-e", "ansible_become=false"])
    assert (result.returncode == 0) == expect_ok, result.stdout + result.stderr
    assert "new-token-secret" not in result.stdout + result.stderr
    assert "secret-key-bytes" not in result.stdout + result.stderr and "c2VjcmV0" not in result.stdout
    return result


def check_refresh():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "bin").mkdir()
        tasks_dir = root / "ansible/tasks/backup"
        (root / "ansible/tasks/kubernetes").mkdir(parents=True)
        tasks_dir.mkdir(parents=True)
        for source in (repo / "ansible/tasks/backup").glob("refresh-pbs-client-settings*.yml"):
            shutil.copy(source, tasks_dir / source.name)
        # Stub the HTTP boundary; keep production target resolution.
        resolver = yaml.safe_load((repo / "ansible/tasks/backup/resolve-pbs-target.yml").read_text())
        resolver[1]["block"][0] = {"ansible.builtin.set_fact": {"_k8s_pbs_certs": {"status": 200}}}
        (tasks_dir / "resolve-pbs-target.yml").write_text(yaml.safe_dump(resolver))
        (tasks_dir / "scripts").mkdir()
        shutil.copy(repo / "ansible/tasks/backup/scripts/pbs-client.sh", tasks_dir / "scripts/pbs-client.sh")
        (root / "ansible/tasks/kubernetes/resolve-cluster.yml").write_text(
            "---\n- ansible.builtin.set_fact:\n    k8s_api_host: localhost\n")
        write_exec(root / "bin/k3s", FAKE_K3S)
        (root / "inventory.yml").write_text(yaml.safe_dump({"all": {"children": {"lab_managed": {"hosts": {
            "localhost": {"ansible_connection": "local", "ansible_host": "127.0.0.1"},
            "ghost": {"ansible_connection": "ssh", "ansible_host": "127.0.0.1", "ansible_port": 1,
                      "ansible_ssh_common_args": "-o ConnectTimeout=2 -o BatchMode=yes"},
        }}}}}))
        settings_dir = root / "guest-settings"
        settings_dir.mkdir()
        env_file = settings_dir / "gate-app.env"
        env_file.write_text("\n".join([
            "# Managed by homelab-infra for gate-app; read by /usr/local/lib/homelab-infra/pbs-client.sh.",
            "PBS_REPOSITORY='root@pam!ansible@old.example.invalid:own-store'",
            "PBS_FINGERPRINT='00:11'", "PBS_PASSWORD=old-secret", "PBS_CLIENT_RUNTIME=native"]) + "\n")
        (root / "secrets.json").write_text(json.dumps({
            "ns1/app-backup": {"pbs-password": b64("old-secret"), "other": "kept", "repository": "old@pbs.example.invalid:own-store"},
            "broken/app-backup": {"pbs-password": b64("old-secret")},
        }))

        missing_file = settings_dir / "no-repository.env"
        missing_file.write_text("PBS_FINGERPRINT=AA:BB\nPBS_PASSWORD=new-token-secret\n")
        cases = ["own-store", r"\1", "", "bad/store", "-bad", "_valid.2-3"]
        state = json.loads((root / "secrets.json").read_text())
        state["missing/app-backup"] = {"pbs-password": b64("old-secret"), "repository": ""}
        for index, datastore in enumerate(cases):
            (settings_dir / f"case-{index}.env").write_text(
                f"PBS_REPOSITORY='old@pbs.example.invalid:{datastore}'\n"
                "PBS_FINGERPRINT=AA:BB\nPBS_PASSWORD=new-token-secret\n")
            state[f"case{index}/app-backup"] = {"pbs-password": b64("old-secret"),
                "repository": f"old@pbs.example.invalid:{datastore}"}
        (root / "secrets.json").write_text(json.dumps(state))

        # Encryption on: the unreachable guest and the unreadable namespace are named, the rest done.
        result = refresh_case(root, KEY, expect_ok=False)
        assert "ghost" in result.stdout and "broken/app-backup" in result.stdout, result.stdout
        text = env_file.read_text()
        assert "PBS_REPOSITORY='root@pam!ansible@pbs.example.invalid:own-store'" in text, ("the app's datastore is kept", text, result.stdout)
        assert "PBS_FINGERPRINT=AA:BB" in text and "PBS_PASSWORD=new-token-secret" in text
        assert f"PBS_ENCRYPTION_KEY_FILE={settings_dir}/gate-app.key" in text and "PBS_CLIENT_RUNTIME=native" in text
        key_file = settings_dir / "gate-app.key"
        assert key_file.read_text() == KEY and stat.S_IMODE(key_file.stat().st_mode) == 0o600
        assert KEY not in text, "the key lives only in its key file"
        assert (root / "installed-pbs-client.sh").read_text() == (repo / "ansible/tasks/backup/scripts/pbs-client.sh").read_text(), "the guest's script is replaced"
        secrets = json.loads((root / "secrets.json").read_text())
        assert secrets["ns1/app-backup"]["pbs-password"] == b64("new-token-secret")
        assert secrets["ns1/app-backup"]["pbs-encryption-key"] == b64(KEY)
        assert secrets["ns1/app-backup"]["other"] == "kept", "other keys of the Secret stay"

        assert "PBS_REPOSITORY=" not in missing_file.read_text()
        assert secrets["missing/app-backup"]["repository"] == ""
        assert "missing/app-backup repository" not in (root / "patches.log").read_text()
        import shlex
        for index, datastore in enumerate(cases):
            expected_store = datastore if datastore in ("own-store", "_valid.2-3") else "default-store"
            expected = f"root@pam!ansible@pbs.example.invalid:{expected_store}"
            line = next(line for line in (settings_dir / f"case-{index}.env").read_text().splitlines()
                        if line.startswith("PBS_REPOSITORY="))
            assert shlex.split(line.split("=", 1)[1]) == [expected], line
            assert secrets[f"case{index}/app-backup"]["repository"] == expected

        # A second run changes nothing it already has right.
        (root / "patches.log").unlink()
        before = {p.name: p.read_bytes() for p in settings_dir.iterdir()}
        secrets_before = (root / "secrets.json").read_bytes()
        result = refresh_case(root, KEY, expect_ok=False)
        assert {p.name: p.read_bytes() for p in settings_dir.iterdir()} == before
        assert (root / "secrets.json").read_bytes() == secrets_before
        assert "changed=0" in result.stdout, result.stdout
        assert not (root / "patches.log").exists() or "ns1/" not in (root / "patches.log").read_text(), \
            "a Secret that is already current is not patched again"

        # Encryption off: the key leaves the settings and the Secret.
        refresh_case(root, "", expect_ok=False)
        assert "PBS_ENCRYPTION_KEY_FILE" not in env_file.read_text() and not key_file.exists()
        assert "pbs-encryption-key" not in json.loads((root / "secrets.json").read_text())["ns1/app-backup"]


# ── 6. The task files are wired ──────────────────────────────────────────────────────────

def check_wiring():
    native = yaml.safe_load((repo / "ansible/roles/pbs/tasks/provision-native.yml").read_text())
    existing = next(t for t in native if t.get("name") == "Add existing instance host to deploy group")
    assert existing["ansible.builtin.add_host"]["app_config"] == "{{ app_config }}"
    playbook = yaml.safe_load((repo / "ansible/playbooks/apps/pbs.yml").read_text())
    names = [t.get("name") for t in playbook[4]["tasks"]]
    refresh = next(t for t in playbook[4]["tasks"]
                   if t.get("name") == "PBS | Refresh the stored PBS client settings of app backups")
    assert refresh["ansible.builtin.include_tasks"] == "../../tasks/backup/refresh-pbs-client-settings.yml"
    assert names.index(refresh["name"]) > names.index("Configure datastore, backup job and notifications")
    for role_file in ("main.yml", "docker.yml", "kubernetes.yml"):
        assert "encryption-key.yml" in (repo / "ansible/roles/pbs/tasks" / role_file).read_text(), role_file
    token = (repo / "ansible/roles/pbs/tasks/token.yml").read_text()
    assert "vault_item_merge: true" in token, "writing the token must keep the item's encryption_key"
    for path in (repo / "ansible/vars/app-defaults").glob("*.yml"):
        defaults = yaml.safe_load(path.read_text()) or {}
        for value in defaults.values():
            if isinstance(value, dict) and isinstance(value.get("backup"), dict):
                assert "encryption" not in value["backup"], f"{path.name} still sets backup.encryption"


def check_target_from_app_guest():
    """A guest-run backup resolves its target on the app guest, where only localhost holds
    homelabinfra_config: the backup key must still follow backups.encryption."""
    import http.server
    import threading

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            body = json.dumps({"data": [{"fingerprint": "aa:bb"}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        for encryption, expect in ((True, KEY), (False, "")):
            with tempfile.TemporaryDirectory(prefix="pbs-guest-target.") as tmp:
                root = Path(tmp)
                (root / "bin").mkdir()
                result = play(root, [
                    {"hosts": "localhost", "gather_facts": False, "tasks": [{"ansible.builtin.set_fact": {
                        "homelabinfra_config": {"infrastructure": {"backups": {"encryption": encryption}}}}}]},
                    {"hosts": "guest", "gather_facts": False, "vars": {
                        "homelabinfra_infra": {"backups": {
                            "host": f"http://127.0.0.1:{server.server_port}", "datastore": "store",
                            "api_token_id": "root@pam!t", "api_token_secret": "s3cret", "fingerprint": "aa:bb",
                            "encryption_key": KEY}}},
                     "tasks": [
                         {"ansible.builtin.include_tasks": str(repo / "ansible/tasks/backup/resolve-pbs-target.yml")},
                         {"ansible.builtin.copy": {"content": "{{ k8s_pbs_backup_key | string }}",
                                                   "dest": str(root / "backup-key")}}]},
                ], inventory="localhost,guest,")
                assert result.returncode == 0, result.stdout[-1500:] + result.stderr[-500:]
                assert (root / "backup-key").read_text() == expect, (encryption, result.stdout[-500:])
    finally:
        server.shutdown()


if __name__ == "__main__":
    check_key_creation()
    check_pve_storage_entry()
    check_client_script()
    check_recovery_and_templates()
    check_refresh()
    check_wiring()
    check_target_from_app_guest()
    print("pbs encryption: key creation and reuse, PVE entry, client script, recovery and refresh checks passed")
