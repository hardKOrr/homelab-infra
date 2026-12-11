#!/usr/bin/env python3
"""Exercise the per-consumer PBS API tokens: the ACL each token is given, the migration from
the one shared Admin token, and the Admin grant kept when a stored copy is missed.

The production task files run unchanged against a fake `proxmox-backup-manager` and a small
HTTP stand-in for the PBS API that share one state file, plus a stub of the Vaultwarden
write. The test proves:
- Deploy PBS creates a Deploy PBS token (Admin on `/`), a client token
  (DatastorePowerUser + DatastoreReader) and a PVE token (DatastoreBackup + DatastoreReader), each on every datastore, the second copy's included, and a
  read-only token (DatastoreAudit), and no token but the Deploy PBS one holds a role on `/`,
  `/access` or `/system`; every secret goes to `homelab-infra/backups` in its own field;
- a second run reuses every token and changes no ACL entry;
- from a PBS where the shared token holds Admin on `/`, the groups it owns move to the
  narrowed token that continues them, and its Admin grant stays while the refresh of stored
  client settings misses a guest, and goes (token and all) once nothing is missed;
- a token recreated over stale ACL entries (PBS keeps them) ends with exactly its own roles;
- a narrowed token that fails its proof is revoked and the existing ones are kept.

Guards against: one stolen copy of a token being able to delete every datastore, a rewrite
that drops a stored copy's access, and an Admin grant removed before every copy moved.
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs

import yaml

sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents if (p / "repo_root.py").is_file())))
from repo_root import ROOT as repo  # noqa: E402

ansible = Path.home() / ".venvs/homelab-ansible/bin/ansible-playbook"
if not ansible.exists():
    ansible = Path(shutil.which("ansible-playbook") or ansible)

SPECS = yaml.safe_load((repo / "ansible/roles/pbs/defaults/main.yml").read_text())["pbs_token_specs"]

FAKE_MANAGER = r'''#!/usr/bin/env python3
import json, os, sys, uuid
root = os.environ["PBS_TEST_ROOT"]
path = os.path.join(root, "pbs.json")
state = json.load(open(path))
args = sys.argv[1:]
def save():
    json.dump(state, open(path, "w"))
    open(os.path.join(root, "mutations.log"), "a").write(" ".join(args) + "\n")
if args[:2] == ["user", "list-tokens"]:
    print(json.dumps([{"tokenid": t} for t in state["tokens"]]))
elif args[:2] == ["acl", "list"]:
    print(json.dumps(state["acl"]))
elif args[:2] == ["user", "generate-token"]:
    tid = f"{args[2]}!{args[3]}"
    if tid in state.get("fail_proof", []):
        secret = "broken-" + uuid.uuid4().hex
    else:
        secret = uuid.uuid4().hex
    state["tokens"][tid] = secret
    save()
    print("Result: " + json.dumps({"tokenid": tid, "value": secret}, indent=2))
elif args[:2] == ["user", "delete-token"]:
    tid = f"{args[2]}!{args[3]}"
    state["tokens"].pop(tid, None)  # like PBS, the token's ACL entries stay
    save()
elif args[:2] == ["acl", "update"]:
    p, role = args[2], args[3]
    who = args[args.index("--auth-id") + 1]
    state["acl"] = [e for e in state["acl"] if not (e["path"] == p and e["roleid"] == role and e["ugid"] == who)]
    if "--delete" not in args:
        if who in state.get("no_acl", []):
            pass  # the proof failure: the grant silently does not take effect
        else:
            state["acl"].append({"path": p, "roleid": role, "ugid": who, "propagate": 1})
    save()
else:
    sys.exit("unexpected call: " + " ".join(args))
'''


class Pbs(BaseHTTPRequestHandler):
    root = None

    def log_message(self, *a):
        pass

    def state(self):
        return json.loads((self.root / "pbs.json").read_text())

    def who(self, state):
        header = self.headers.get("Authorization", "")
        tid, _, secret = header.removeprefix("PBSAPIToken=").partition(":")
        return tid if state["tokens"].get(tid) == secret and secret else None

    def reply(self, code, data=None):
        body = json.dumps({"data": data}).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def handle_any(self, method):
        state = self.state()
        tid = self.who(state)
        if not tid:
            return self.reply(401)
        mine = [e for e in state["acl"] if e["ugid"] == tid]
        admin = any(e["path"] == "/" and e["roleid"] == "Admin" for e in mine)
        length = int(self.headers.get("Content-Length") or 0)
        form = parse_qs(self.rfile.read(length).decode()) if length else {}
        form = {k: v[0] for k, v in form.items()}
        path = self.path
        if method == "GET" and path.endswith("/access/permissions"):
            return self.reply(200, {e["path"]: {e["roleid"]: 1} for e in mine})
        if method == "GET" and path.endswith("/admin/datastore"):
            return self.reply(200, [{"store": s} for s in state["datastores"]])
        if "/admin/datastore/" in path and path.endswith("/groups"):
            return self.reply(200, state["groups"])
        if "/admin/datastore/" in path and path.endswith("/change-owner") and method == "POST":
            if not admin:
                return self.reply(403)
            for g in state["groups"]:
                if g["backup-type"] == form["backup-type"] and g["backup-id"] == form["backup-id"]:
                    g["owner"] = form["new-owner"]
            (self.root / "pbs.json").write_text(json.dumps(state))
            return self.reply(200)
        if path.endswith("/access/acl"):
            if not admin:
                return self.reply(403)
            if method == "GET":
                return self.reply(200, state["acl"])
            state["acl"] = [e for e in state["acl"] if not (
                e["path"] == form["path"] and e["roleid"] == form["role"] and e["ugid"] == form["auth-id"])]
            (self.root / "pbs.json").write_text(json.dumps(state))
            return self.reply(200)
        if "/access/users/" in path and method == "DELETE":
            # PBS refuses a token deleting another token of its own user; only the CLI can.
            return self.reply(403)
        return self.reply(404)

    def do_GET(self):
        self.handle_any("GET")

    def do_PUT(self):
        self.handle_any("PUT")

    def do_POST(self):
        self.handle_any("POST")

    def do_DELETE(self):
        self.handle_any("DELETE")


STUB_UPSERT = """\
- name: Stub the Vaultwarden write
  ansible.builtin.shell: |
    printf '%s\\n' '{{ vault_item_fields | to_json }}' > "$PBS_TEST_ROOT/vault.json"
  changed_when: false
  no_log: true
"""


def play(root, playbook, inventory="localhost,"):
    path = root / "play.yml"
    path.write_text(yaml.safe_dump(playbook))
    env = os.environ | {"PATH": f"{root / 'bin'}{os.pathsep}{os.environ['PATH']}", "PBS_TEST_ROOT": str(root),
                        "ANSIBLE_NOCOLOR": "1", "ANSIBLE_HOST_KEY_CHECKING": "False"}
    return subprocess.run([str(ansible), "-i", inventory, "-c", "local", str(path)],
                          cwd=root, env=env, capture_output=True, text=True)


def seed(root, **state):
    base = {"tokens": {}, "acl": [], "datastores": ["homelab", "homelab-copy"], "groups": []}
    (root / "pbs.json").write_text(json.dumps(base | state))
    for log in ("mutations.log", "vault.json"):
        (root / log).unlink(missing_ok=True)


def pbs(root):
    return json.loads((root / "pbs.json").read_text())


def vault(root):
    return json.loads((root / "vault.json").read_text())


def token_play(root, port, backups, second_copy, follow=(), extra_vars=None):
    tasks = [
        {"ansible.builtin.include_tasks": str(root / "ansible/roles/pbs/tasks/token.yml")},
        {"ansible.builtin.set_fact": {"_pbs_encryption_key": ""}},
        {"ansible.builtin.include_tasks": str(root / "ansible/roles/pbs/tasks/export.yml")},
        *follow,
    ]
    return play(root, [{
        "hosts": "localhost", "gather_facts": False,
        "vars": {
            "homelabinfra_no_log": True, "instance": "pbs", "pbs_auth_id": "root@pam",
            "pbs_manager_argv": ["proxmox-backup-manager"], "pbs_api_base": f"http://127.0.0.1:{port}",
            "pbs_endpoint": f"http://127.0.0.1:{port}", "pbs_token_specs": SPECS,
            "pbs_legacy_token_name": "ansible",
            "app_config": {"app": {"datastore_name": "homelab"},
                           "second_copy": {"enabled": second_copy, "datastore_name": "homelab-copy"}},
            "homelabinfra_infra": {"backups": backups},
        } | (extra_vars or {}),
        "tasks": tasks,
    }])


def acl_of(state, tid):
    return sorted((e["path"], e["roleid"]) for e in state["acl"] if e["ugid"] == tid)


def check_acls(root, state, second_copy):
    stores = ["/datastore/homelab"] + (["/datastore/homelab-copy"] if second_copy else [])
    full = sorted((s, r) for s in stores for r in ("DatastoreBackup", "DatastoreReader"))
    client = sorted((s, r) for s in stores for r in ("DatastorePowerUser", "DatastoreReader"))
    assert acl_of(state, "root@pam!deploy") == [("/", "Admin")]
    assert acl_of(state, "root@pam!backup") == client, "the client token writes and restores snapshots"
    assert acl_of(state, "root@pam!pve") == full, "the PVE token backs up, restores and lists"
    assert acl_of(state, "root@pam!reader") == sorted((s, "DatastoreAudit") for s in stores), \
        "the read-only token only audits"
    for entry in state["acl"]:
        if entry["ugid"] != "root@pam!deploy":
            assert entry["path"] != "/" and not entry["path"].startswith(("/access", "/system")), entry
            assert entry["roleid"] != "Admin", entry


def check_install_and_reuse(root, port):
    for second_copy in (False, True):
        seed(root)
        result = token_play(root, port, {}, second_copy)
        assert result.returncode == 0, result.stdout[-2500:] + result.stderr[-800:]
        state = pbs(root)
        check_acls(root, state, second_copy)
        fields = vault(root)
        for spec in SPECS:
            assert fields[spec["id_field"]] == f"root@pam!{spec['name']}"
            assert fields[spec["secret_field"]] == state["tokens"][f"root@pam!{spec['name']}"], spec["key"]
        assert len({fields[s["secret_field"]] for s in SPECS}) == len(SPECS), "each token has its own secret"
        for secret in {fields[s["secret_field"]] for s in SPECS}:
            assert secret not in result.stdout + result.stderr, "a token secret reached the job output"

        # A second run reuses every token and reports no ACL change.
        (root / "mutations.log").unlink()
        again = token_play(root, port, fields, second_copy)
        assert again.returncode == 0, again.stdout[-2500:]
        assert not (root / "mutations.log").exists(), (root / "mutations.log").read_text()
        assert pbs(root) == state


def check_migration_and_kept_grant(root, port):
    legacy_secret = "legacy-secret"
    legacy = {"tokens": {"root@pam!ansible": legacy_secret},
              "acl": [{"path": "/", "roleid": "Admin", "ugid": "root@pam!ansible", "propagate": 1}],
              "groups": [{"backup-type": "vm", "backup-id": "100", "owner": "root@pam!ansible"},
                         {"backup-type": "ct", "backup-id": "101", "owner": "root@pam!ansible"},
                         {"backup-type": "host", "backup-id": "app", "owner": "root@pam!ansible"}]}
    old_registry = {"api_token_id": "root@pam!ansible", "api_token_secret": legacy_secret}
    seed(root, **legacy)
    result = token_play(root, port, old_registry, False)
    assert result.returncode == 0, result.stdout[-2500:]
    assert acl_of(pbs(root), "root@pam!ansible") == [("/", "Admin")], \
        "creating the narrowed tokens leaves the shared token's grant for the copies to move first"
    fields = vault(root)
    assert fields["api_token_id"] == "root@pam!backup" and fields["api_token_secret"] != legacy_secret

    api = f"http://127.0.0.1:{port}"
    admin = {"pbs_api_host": api, "pbs_admin_token_id": fields["admin_token_id"],
             "pbs_admin_token_secret": fields["admin_token_secret"], "pbs_legacy_token_id": "root@pam!ansible",
             "pbs_pve_token_id": fields["pve_token_id"], "pbs_api_token_id": fields["api_token_id"],
             "pbs_owner_datastores": ["homelab"], "pbs_api_token_secret": fields["api_token_secret"],
             "pbs_backup_fingerprint": "AA:BB", "pbs_legacy_manager_argv": ["proxmox-backup-manager"]}
    tasks = ansible_tasks = root / "ansible/tasks"

    def migrate(refresh_missed):
        steps = [{"ansible.builtin.include_tasks": str(tasks / "bootstrap/migrate-pbs-group-owners.yml")},
                 {"ansible.builtin.include_tasks": str(tasks / "backup/refresh-pbs-client-settings.yml")},
                 {"ansible.builtin.include_tasks": str(tasks / "bootstrap/retire-legacy-pbs-token.yml")}]
        inventory = {"all": {"children": {"lab_managed": {"hosts": {
            "ghost": {"ansible_connection": "ssh", "ansible_host": "127.0.0.1", "ansible_port": 1,
                      "ansible_ssh_common_args": "-o ConnectTimeout=2 -o BatchMode=yes"}} if refresh_missed else {}}}}}
        (root / "inventory.yml").write_text(yaml.safe_dump(inventory))
        return play(root, [{"hosts": "localhost", "gather_facts": False,
                            "vars": {"homelabinfra_no_log": True, "homelabinfra_infra": {"backups": {"datastore": "homelab"}}} | admin,
                            "tasks": steps}], inventory=str(root / "inventory.yml"))

    # A guest the refresh cannot reach: the failure names it and the Admin grant stays.
    missed = migrate(True)
    assert missed.returncode != 0 and "ghost" in missed.stdout, missed.stdout[-2000:]
    state = pbs(root)
    assert acl_of(state, "root@pam!ansible") == [("/", "Admin")], "a missed copy keeps the old grant"
    assert "root@pam!ansible" in state["tokens"]
    owners = {(g["backup-type"], g["backup-id"]): g["owner"] for g in state["groups"]}
    assert owners == {("vm", "100"): "root@pam!pve", ("ct", "101"): "root@pam!pve",
                      ("host", "app"): "root@pam!backup"}, "each group moved to the token that continues it"

    # Nothing missed: the old grant and token go, and only the Deploy PBS token holds Admin on `/`.
    done = migrate(False)
    assert done.returncode == 0, done.stdout[-2500:]
    state = pbs(root)
    assert "root@pam!ansible" not in state["tokens"] and acl_of(state, "root@pam!ansible") == []
    assert [e["ugid"] for e in state["acl"] if e["path"] == "/"] == ["root@pam!deploy"]
    check_acls(root, state, False)

    # A run after the migration changes nothing.
    before = pbs(root)
    assert migrate(False).returncode == 0 and pbs(root) == before


def check_legacy_name_collision(root, port):
    """An old shared token named like a new one still has its groups moved; the writer's own stay."""
    seed(root, tokens={"root@pam!backup": "legacy"},
         acl=[{"path": "/", "roleid": "Admin", "ugid": "root@pam!backup", "propagate": 1}],
         groups=[{"backup-type": "vm", "backup-id": "100", "owner": "root@pam!backup"},
                 {"backup-type": "host", "backup-id": "app", "owner": "root@pam!backup"}])
    registry = {"api_token_id": "root@pam!backup", "api_token_secret": "legacy"}
    assert token_play(root, port, registry, False).returncode == 0
    fields = vault(root)
    steps = [{"ansible.builtin.include_tasks": str(root / "ansible/tasks/bootstrap/migrate-pbs-group-owners.yml")}]
    result = play(root, [{"hosts": "localhost", "gather_facts": False, "vars": {
        "homelabinfra_no_log": True, "pbs_api_host": f"http://127.0.0.1:{port}",
        "pbs_admin_token_id": fields["admin_token_id"], "pbs_admin_token_secret": fields["admin_token_secret"],
        "pbs_legacy_token_id": "root@pam!backup", "pbs_pve_token_id": fields["pve_token_id"],
        "pbs_api_token_id": fields["api_token_id"], "pbs_owner_datastores": ["homelab"]}, "tasks": steps}])
    assert result.returncode == 0, result.stdout[-2000:]
    owners = {(g["backup-type"], g["backup-id"]): g["owner"] for g in pbs(root)["groups"]}
    assert owners == {("vm", "100"): "root@pam!pve", ("host", "app"): "root@pam!backup"}, owners
    check_acls(root, pbs(root), False)


def check_recreation_with_stale_grants(root, port):
    """PBS keeps a deleted token's ACL entries, so a recreated identity must be reconciled."""
    stale = [{"path": "/", "roleid": "Admin", "ugid": "root@pam!backup", "propagate": 1},
             {"path": "/datastore/homelab-copy", "roleid": "DatastoreBackup", "ugid": "root@pam!pve", "propagate": 1}]
    seed(root, acl=stale)
    result = token_play(root, port, {}, False)
    assert result.returncode == 0, result.stdout[-2500:]
    check_acls(root, pbs(root), False)


def check_failed_proof(root, port):
    """A narrowed token whose grant does not take effect is revoked; the existing ones stay."""
    seed(root)
    assert token_play(root, port, {}, False).returncode == 0
    existing = pbs(root)["tokens"]
    fields = vault(root)
    state = pbs(root)
    state["tokens"].pop("root@pam!reader")
    state["acl"] = [e for e in state["acl"] if e["ugid"] != "root@pam!reader"]
    state["no_acl"] = ["root@pam!reader"]
    (root / "pbs.json").write_text(json.dumps(state))
    result = token_play(root, port, fields, False)
    assert result.returncode != 0 and "root@pam!reader" in result.stdout, result.stdout[-2000:]
    after = pbs(root)
    assert "root@pam!reader" not in after["tokens"], "the token this run created is revoked"
    for key in ("root@pam!deploy", "root@pam!backup", "root@pam!pve"):
        assert after["tokens"][key] == existing[key], "existing tokens are left intact"


def check_wiring():
    native = yaml.safe_load((repo / "ansible/roles/pbs/tasks/provision-native.yml").read_text())
    existing = next(t for t in native if t.get("name") == "Add existing instance host to deploy group")
    assert existing["ansible.builtin.add_host"]["app_config"] == "{{ app_config }}"
    playbook = yaml.safe_load((repo / "ansible/playbooks/apps/pbs.yml").read_text())
    names = [t.get("name") for t in playbook[4]["tasks"]]
    refresh = names.index("PBS | Refresh the stored PBS client settings of app backups")
    retire = names.index("PBS | Retire the shared token")
    assert retire > refresh, "the old grant goes only after every stored copy is rewritten"
    assert names.index("PBS | Move the old token's backup groups to the narrowed tokens") < names.index(
        "Configure datastore, backup job and notifications")
    configure = (repo / "ansible/tasks/bootstrap/configure-pbs.yml").read_text()
    assert "'username': pbs_pve_token_id" in configure and "PBSAPIToken={{ pbs_admin_token_id }}" in configure
    status = (repo / "ansible/playbooks/maintenance/status.yml").read_text()
    assert "reader_token_secret" in status and "api_token_secret" not in status


def main():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "bin").mkdir()
        (root / "bin/proxmox-backup-manager").write_text(FAKE_MANAGER)
        (root / "bin/proxmox-backup-manager").chmod(0o755)
        for sub in ("ansible/roles/pbs/tasks", "ansible/tasks/bitwarden", "ansible/tasks/backup", "ansible/tasks/bootstrap",
                    "ansible/tasks/kubernetes"):
            (root / sub).mkdir(parents=True)
        for name in ("token.yml", "token-one.yml", "export.yml"):
            shutil.copy(repo / "ansible/roles/pbs/tasks" / name, root / "ansible/roles/pbs/tasks")
        for name in ("migrate-pbs-group-owners.yml", "retire-legacy-pbs-token.yml"):
            shutil.copy(repo / "ansible/tasks/bootstrap" / name, root / "ansible/tasks/bootstrap")
        for source in (repo / "ansible/tasks/backup").glob("refresh-pbs-client-settings*.yml"):
            shutil.copy(source, root / "ansible/tasks/backup" / source.name)
        shutil.copy(repo / "ansible/tasks/backup/resolve-pbs-target.yml", root / "ansible/tasks/backup")
        (root / "ansible/tasks/register-secret.yml").write_text("---\n- ansible.builtin.meta: noop\n")
        (root / "ansible/tasks/bitwarden/upsert-item.yml").write_text(STUB_UPSERT)
        Pbs.root = root
        server = HTTPServer(("127.0.0.1", 0), Pbs)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            port = server.server_port
            check_install_and_reuse(root, port)
            check_migration_and_kept_grant(root, port)
            check_legacy_name_collision(root, port)
            check_recreation_with_stale_grants(root, port)
            check_failed_proof(root, port)
        finally:
            server.shutdown()
    check_wiring()
    print("pbs token scopes: ACLs, reuse, migration, kept grant and failed proof checks passed")


main()
