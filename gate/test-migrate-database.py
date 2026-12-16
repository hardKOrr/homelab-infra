#!/usr/bin/env python3
"""Exercise Migrate's shared database import and the Authentik and Immich migrate hooks.

Checks: the engine and major-version refusals before any dump; the dump taken inside a
named container and from a native server, with the database container left running and
the source's data untouched; the source's secret key put in the target's .env and in the
SSO item; the platform's SSO credentials set on an imported Authentik database from the
server's own environment and left alone otherwise; each hook's first-deploy check; the
dump restored through tasks/database/restore.yml; Immich's longest-prefix path rewrite.

Guards against: a dump of the wrong engine or a newer server loaded into the target, an
Authentik database that cannot be decrypted or whose platform token stops working, a
target with data replaced silently, and photo paths that still name the source.

The PostgreSQL backend is stubbed (no server here): resolve-app-database.yml, verify-dump.yml,
restore.yml and the vault upsert are replaced in a copy of ansible/, and database-import.yml
is checked to include the real restore.yml by name.
"""

import json
import os
import shutil
import sqlite3
import subprocess
import tempfile
from pathlib import Path

import yaml

repo = Path(__file__).resolve().parents[1]
ansible = Path.home() / ".venvs/homelab-ansible/bin/ansible-playbook"
WORK = Path(tempfile.mkdtemp(prefix="gate-migrate-db-"))
BIN = WORK / "bin"
COPY = WORK / "ansible"
LOG = WORK / "calls.log"

RESOLVE_STUB = """---
- ansible.builtin.add_host: {name: database_app_target, ansible_connection: local}
  changed_when: false
- ansible.builtin.set_fact:
    database_app_target:
      provider: "{{ stub_provider | default('postgresql') }}"
      server_version: "{{ stub_server_version | default('16') }}"
      label: Stub
      name: appdb
      port: 5432
      kubernetes: false
"""
LOG_STUB = """---
- ansible.builtin.lineinfile:
    path: "%s"
    line: "{{ '%s' }} {{ database_restore_file }} {{ database_client_runtime | default('') }} {{ database_app_instance }}"
    create: true
- ansible.builtin.copy: {src: "{{ database_restore_file }}", dest: "%s/restored.dump", remote_src: true}
"""
VAULT_STUB = """---
- ansible.builtin.copy:
    dest: "%s/vault-{{ vault_item_name | replace('/', '_') }}.json"
    content: "{{ vault_item_fields | to_json }}"
"""


def build_copy():
    shutil.copytree(repo / "ansible/tasks", COPY / "tasks")
    for role in ["authentik", "immich"]:
        shutil.copytree(repo / f"ansible/roles/{role}", COPY / "roles" / role)
    (COPY / "tasks/database/resolve-app-database.yml").write_text(RESOLVE_STUB)
    (COPY / "tasks/database/verify-dump.yml").write_text(LOG_STUB % (LOG, "verify", WORK / "verified"))
    (COPY / "tasks/database/restore.yml").write_text(LOG_STUB % (LOG, "restore", WORK))
    (COPY / "tasks/bitwarden/upsert-item.yml").write_text(VAULT_STUB % WORK)


def script(name, body):
    path = BIN / name
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(0o755)


def build_bin():
    BIN.mkdir()
    (WORK / "verified").mkdir()
    # docker logs its arguments and any stdin; `exec` prints a dump; `inspect` answers per flag.
    script("docker", f"""echo "$*" >> "{LOG}"
case "$*" in *"ak shell"*) cat > "{WORK}/ak-shell.py" ;; esac
case "$1" in
  inspect) if [ "$2" = --format ]; then echo true; else cat "{WORK}/inspect.json"; fi ;;
  exec) echo DUMP-FROM-CONTAINER ;;
esac
exit 0
""")
    script("runuser", f'echo "$*" >> "{LOG}"; echo DUMP-FROM-NATIVE\n')
    script("mariadb-dump", f'echo "mariadb-dump $*" >> "{LOG}"; echo DUMP-FROM-NATIVE-MARIADB\n')
    # psql reads {WORK}/psql.json: tables that exist and each table's row count.
    script("psql", f"""cat > "{WORK}/psql-stdin.sql"
echo "$*" >> "{LOG}"
exec python3 -I "{WORK}/fake-psql.py" "$@"
""")
    (WORK / "fake-psql.py").write_text(f"""import json, re, sys
cfg = json.load(open("{WORK}/psql.json"))
cmd = " ".join(sys.argv[1:])
if "information_schema.tables" in cmd:
    print("\\n".join(cfg["tables"]))
else:
    m = re.search(r'FROM "([a-z_]+)"', cmd)
    print(cfg["counts"].get(m.group(1), 0) if m else 0)
""")


def run(tasks, extra=None, pre=None):
    plays = []
    if pre:
        plays.append({"hosts": "localhost", "gather_facts": False, "tasks": pre})
    plays.append({"hosts": "localhost", "gather_facts": False,
                  "vars": {"ansible_become": False} | (extra or {}), "tasks": tasks})
    path = WORK / "play.yml"
    path.write_text(yaml.safe_dump(plays))
    env = os.environ | {"ANSIBLE_STDOUT_CALLBACK": "default", "ANSIBLE_NOCOLOR": "1",
                        "ANSIBLE_ROLES_PATH": str(COPY / "roles"),
                        "ANSIBLE_ACTION_PLUGINS": str(repo / "ansible/action_plugins"),
                        "PATH": str(BIN) + os.pathsep + os.environ["PATH"]}
    result = subprocess.run([str(ansible), "-i", "localhost,", "-c", "local", str(path)],
                            env=env, text=True, capture_output=True, check=False,
                            stdin=subprocess.DEVNULL)
    return result.returncode, result.stdout + result.stderr


def must_pass(tasks, extra=None, pre=None):
    rc, out = run(tasks, extra, pre)
    assert rc == 0, out[-4000:]
    return out


def must_fail(tasks, extra, needles, pre=None):
    rc, out = run(tasks, extra, pre)
    assert rc != 0, out[-2000:]
    for needle in needles:
        assert needle in out, (needle, out[-3000:])


def include(rel, **vars_):
    task = {"ansible.builtin.include_tasks": str(COPY / rel)}
    if vars_:
        task["vars"] = vars_
    return task


def hook(role, phase):
    return {"ansible.builtin.include_role": {"name": role, "tasks_from": "migrate"},
            "vars": {"migrate_phase": phase}}


def show(*names):
    return {"ansible.builtin.copy": {
        "dest": str(WORK / "facts.json"),
        "content": "{{ " + "{" + ", ".join(f"'{n}': {n}" for n in names) + "}" + " | to_json }}"}}


def facts():
    return json.loads((WORK / "facts.json").read_text())


def calls():
    return LOG.read_text().splitlines() if LOG.exists() else []


def reset():
    LOG.write_text("")


SOURCE = {"engine": "postgresql", "version": "16", "container": "ak-db", "name": "authentik",
          "user": "authentik"}
APP = {"database": {"provider": "postgresql", "instance": "pg", "name": "appdb", "role": "appdb"}}


def check_refusals():
    check = include("tasks/migrate/database-check.yml")
    base = {"instance": "t", "app_config": {"app": APP}, "migrate_source_database": SOURCE,
            "stub_server_version": "16"}
    must_pass([check], base)
    must_pass([check], base | {"stub_server_version": "17"})
    must_fail([check], base | {"migrate_source_database": SOURCE | {"engine": "mariadb"}},
              ["The source database is mariadb", "provider is postgresql", "not stopped or dumped"])
    must_fail([check], base | {"stub_server_version": "15"},
              ["major version (16) is newer", "server (15)"])
    # MariaDB and MySQL majors are major.minor.
    my = base | {"stub_provider": "mariadb", "migrate_source_database": SOURCE | {"engine": "mariadb"}}
    must_pass([check], my | {"stub_server_version": "10.11"} | {
        "migrate_source_database": SOURCE | {"engine": "mariadb", "version": "10.6"}})
    must_fail([check], my | {"stub_server_version": "10.6"} | {
        "migrate_source_database": SOURCE | {"engine": "mariadb", "version": "10.11"}},
              ["(10.11) is newer"])
    # The check never contacts the source: it makes no docker or psql call.
    assert calls() == []


def source_vars(data, db, **more):
    return {"instance": "t", "migrate_source_data_path": str(data), "migrate_source_kind": "docker",
            "migrate_source_unit": "unused", "migrate_source_services": ["ak-server", "ak-db"],
            "migrate_source_running": ["ak-server", "ak-db"], "migrate_source_database": db,
            "migrate_archive_local": str(WORK / "out/data.tar.gz"),
            "migrate_database_dump_local": str(WORK / "out/database.dump")} | more


def check_dump_sources():
    data = WORK / "data"
    data.mkdir()
    (data / "file").write_text("x")
    (WORK / "out").mkdir()
    before = (data / "file").read_text()
    describe = include("tasks/migrate/database-source.yml", migrate_database_default_name="authentik",
                       migrate_database_default_user="authentik")

    # source_database_* describe the source; the database container leaves the stop list.
    reset()
    must_pass([describe, show("migrate_source_database", "migrate_source_services", "migrate_source_running")],
              {"source_database_engine": "postgresql", "source_database_version": 16,
               "source_database_container": "ak-db", "migrate_source_services": ["ak-server", "ak-db"],
               "migrate_source_running": ["ak-server", "ak-db"], "instance": "t"})
    got = facts()
    assert got["migrate_source_database"] == SOURCE | {"version": "16"}, got
    assert got["migrate_source_services"] == got["migrate_source_running"] == ["ak-server"], got
    must_fail([describe], {"source_database_engine": "oracle", "source_database_version": "16",
                           "migrate_source_services": [], "migrate_source_running": [], "instance": "t"},
              ["needs the source database"])
    must_fail([describe], {"migrate_source_services": [], "migrate_source_running": [], "instance": "t"},
              ["source_database_engine"])

    # Container: the client runs inside it; only the app is stopped, never the database.
    reset()
    must_pass([include("tasks/migrate/source-copy.yml")],
              source_vars(data, SOURCE, migrate_source_services=["ak-server"], migrate_source_running=["ak-server"]))
    assert (WORK / "out/database.dump").read_text().strip() == "DUMP-FROM-CONTAINER"
    got = calls()
    exec_call = next(c for c in got if c.startswith("exec ak-db pg_dump"))
    for flag in ["--format=custom", "--no-owner", "--no-acl", "--username=authentik", "--dbname=authentik"]:
        assert flag in exec_call, exec_call
    assert "stop ak-server" in got and not any("ak-db" in c and c.startswith(("stop", "start")) for c in got), got

    # Native server: the client runs on the host as the postgres OS user.
    reset()
    native = SOURCE | {"container": ""}
    must_pass([include("tasks/migrate/source-copy.yml")],
              source_vars(data, native, migrate_source_services=["ak-server"], migrate_source_running=["ak-server"]))
    assert (WORK / "out/database.dump").read_text().strip() == "DUMP-FROM-NATIVE"
    assert any(c.startswith("-u postgres -- pg_dump --format=custom") for c in calls()), calls()
    assert not any(c.startswith("exec ") for c in calls())

    # MariaDB: the container's own root password is read inside it, never passed in.
    reset()
    maria = {"engine": "mariadb", "version": "10.11", "container": "db", "name": "app", "user": "app"}
    must_pass([include("tasks/migrate/source-copy.yml")],
              source_vars(data, maria, migrate_source_services=["ak-server"], migrate_source_running=["ak-server"]))
    exec_call = next(c for c in calls() if c.startswith("exec db "))
    assert "MARIADB_ROOT_PASSWORD" in exec_call and "--no-create-db" in exec_call, exec_call
    reset()
    must_pass([include("tasks/migrate/source-copy.yml")],
              source_vars(data, maria | {"container": ""}, migrate_source_services=["ak-server"],
                          migrate_source_running=["ak-server"]))
    assert (WORK / "out/database.dump").read_text().strip() == "DUMP-FROM-NATIVE-MARIADB"
    # An app without a database hook value dumps nothing.
    reset()
    must_pass([include("tasks/migrate/source-copy.yml")],
              source_vars(data, {}, migrate_source_services=["ak-server"], migrate_source_running=["ak-server"]))
    assert not any(c.startswith("exec ") for c in calls())
    assert (data / "file").read_text() == before


def check_import():
    text = (repo / "ansible/tasks/migrate/database-import.yml").read_text()
    assert "include_tasks: ../database/restore.yml" in text
    assert "include_tasks: ../database/verify-dump.yml" in text
    dump = WORK / "in.dump"
    dump.write_text("SOURCE-DUMP")
    reset()
    must_pass([include("tasks/migrate/database-import.yml")],
              {"instance": "t", "app_config": {"app": APP}, "migrate_database_dump": str(dump),
               "migrate_database_runtime": "native"})
    got = calls()
    assert len(got) == 2 and got[0].startswith("verify ") and got[1].startswith("restore "), got
    assert got[1].endswith(" native t"), got
    assert (WORK / "restored.dump").read_text() == "SOURCE-DUMP"
    assert not list(Path(tempfile.gettempdir()).glob("homelab-migrate-db-t-*"))
    must_fail([include("tasks/migrate/database-import.yml")],
              {"instance": "t", "app_config": {"app": APP}, "migrate_database_dump": str(WORK / "none")},
              ["was not fetched"])


def set_tables(tables, counts):
    (WORK / "psql.json").write_text(json.dumps({"tables": tables, "counts": counts}))


def check_first_deploy():
    cfg = {"app_config": {"app": APP}, "instance": "t"}
    probe = [hook("authentik", "target-state"), show("migrate_target_has_data")]
    set_tables([], {})
    must_pass(probe, cfg)
    assert facts()["migrate_target_has_data"] is False
    # Only users beyond akadmin and the service accounts, or an application, are the target's own.
    set_tables(["authentik_core_user", "authentik_core_application"],
               {"authentik_core_user": 0, "authentik_core_application": 0})
    must_pass(probe, cfg)
    assert facts()["migrate_target_has_data"] is False
    set_tables(["authentik_core_user"], {"authentik_core_user": 2})
    must_pass(probe, cfg)
    assert facts()["migrate_target_has_data"] is True
    assert "NOT IN ('akadmin', 'AnonymousUser')" in (WORK / "calls.log").read_text()
    must_fail(probe, {"app_config": {"app": {"database": APP["database"] | {"instance": ""}}}, "instance": "t"},
              ["embedded PostgreSQL"])

    cfg["app_config"]["media_storage"] = {"mounts": [{"path": "/mnt/immich"}]}
    probe = [hook("immich", "target-state"), show("migrate_target_has_data")]
    set_tables(["user", "asset"], {"user": 0, "asset": 0})
    must_pass(probe, cfg | {"immich_native": False})
    assert facts()["migrate_target_has_data"] is False
    set_tables(["user", "asset"], {"user": 0, "asset": 5})
    must_pass(probe, cfg)
    assert facts()["migrate_target_has_data"] is True


def source_host_pre(**host_vars):
    return [{"ansible.builtin.add_host": {"name": "migrate_source", **host_vars}}]


def check_authentik():
    ak = WORK / "ak"
    (ak / "data/media").mkdir(parents=True)
    # The key comes from the source containers' environment.
    (WORK / "inspect.json").write_text(json.dumps([
        {"Config": {"Env": ["TZ=UTC", "AUTHENTIK_SECRET_KEY=source-key-123"]}},
        {"Config": {"Env": ["AUTHENTIK_SECRET_KEY=source-key-123"]}}]))
    src = {"migrate_source_services": ["ak-server"], "migrate_source_running": ["ak-server"],
           "migrate_source_kind": "docker", "instance": "t", "source_database_engine": "postgresql",
           "source_database_version": "16", "source_database_container": "ak-db"}
    must_pass([hook("authentik", "source-check"), show("_ak_mg_secret_key", "migrate_source_database")], src)
    assert facts()["_ak_mg_secret_key"] == "source-key-123"
    assert facts()["migrate_source_database"]["name"] == "authentik"
    (WORK / "inspect.json").write_text(json.dumps([{"Config": {"Env": ["TZ=UTC"]}}]))
    must_fail([hook("authentik", "source-check")], src, ["sets AUTHENTIK_SECRET_KEY"])
    must_fail([hook("authentik", "source-check")], src | {"migrate_source_kind": "native"},
              ["give source_kind docker"])
    must_fail([hook("authentik", "target-check")], {"instance": "t", "app_config": {"app": APP},
                                                      "migrate_source_database": SOURCE | {"engine": "mysql"}},
              ["The source database is mysql"])

    # Copy: database loaded, media unpacked, the key in .env and in the SSO item, the SSO
    # credentials left to Deploy.
    env = ak / ".env"
    env.write_text("PG_PASS=pg\nAUTHENTIK_SECRET_KEY=target-key\nAUTHENTIK_BOOTSTRAP_TOKEN=tok\n")
    archive = WORK / "media.tar.gz"
    (WORK / "media-src").mkdir()
    (WORK / "media-src/photo").write_text("m")
    subprocess.run(["tar", "-C", str(WORK / "media-src"), "-czf", str(archive), "."], check=True)
    dump = WORK / "ak.dump"
    dump.write_text("AK-DUMP")
    reset()
    must_pass([hook("authentik", "copy")], {
        "instance": "t", "authentik_project_dir": str(ak), "authentik_env_file": str(env), "authentik_media_uid": os.getuid(), "authentik_media_gid": os.getgid(),
        "app_config": {"app": APP | {"data_path": str(ak / "data")}, "routing": {"estate": ""},
                       "hosting": {"method": "docker"}},
        "homelabinfra_infra": {"sso": {"token": "tok", "admin_password": "pw"}},
        "migrate_archive": str(archive), "migrate_database_dump": str(dump), "authentik_next": False},
        pre=source_host_pre(_ak_mg_secret_key="source-key-123"))
    assert (WORK / "restored.dump").read_text() == "AK-DUMP"
    assert any(c.endswith(f"--project-directory {ak} stop server worker") for c in calls()), calls()
    assert (ak / "data/media/photo").read_text() == "m"
    assert "AUTHENTIK_SECRET_KEY=source-key-123" in env.read_text()
    assert "target-key" not in env.read_text() and "PG_PASS=pg" in env.read_text()
    item = json.loads((WORK / "vault-homelab-infra_sso.json").read_text())
    assert item == {"secret_key": "source-key-123"}, item
    assert (ak / ".migrated-credentials-pending").is_file()


def check_credentials():
    ak = WORK / "ak"
    marker = ak / ".migrated-credentials-pending"
    step = include("roles/authentik/tasks/migrate-credentials.yml")
    base = {"instance": "t", "authentik_project_dir": str(ak), "authentik_admin_user": "akadmin"}
    marker.write_text("pending")
    reset()
    (WORK / "ak-shell.py").unlink(missing_ok=True)
    must_pass([step], base)
    assert any(" exec -T server ak shell" in c for c in calls()), calls()
    code = (WORK / "ak-shell.py").read_text()
    # The server's own environment supplies both credentials: no secret is on a command line.
    assert 'os.environ["AUTHENTIK_BOOTSTRAP_PASSWORD"]' in code
    assert 'os.environ["AUTHENTIK_BOOTSTRAP_TOKEN"]' in code and "set_password" in code
    assert "authentik-bootstrap-token" in code and "INTENT_API" in code
    assert not marker.exists()
    # Without the marker (a plain Deploy) nothing is touched.
    reset()
    must_pass([step], base)
    assert calls() == []


def check_immich():
    media = WORK / "immich-media"
    media.mkdir()
    archive = WORK / "immich.tar.gz"
    (WORK / "photos").mkdir()
    (WORK / "photos/p1.jpg").write_text("jpg")
    subprocess.run(["tar", "-C", str(WORK / "photos"), "-czf", str(archive), "."], check=True)
    dump = WORK / "im.dump"
    dump.write_text("IM-DUMP")
    cfg = {"instance": "t", "app_config": {"app": APP, "hosting": {"method": "docker"},
                                           "media_storage": {"mounts": [{"path": str(media)}],
                                                             "owner": {"uid": os.getuid(), "gid": os.getgid()}}},
           "migrate_archive": str(archive), "migrate_database_dump": str(dump),
           "immich_project_dir": str(WORK), "immich_native": False}
    paths = {"/usr/src/app/upload": "/mnt/photos", "/usr/src/app/upload/library": "/mnt/lib/"}
    reset()
    must_pass([hook("immich", "copy")], cfg | {"migrate_paths": paths})
    assert (WORK / "restored.dump").read_text() == "IM-DUMP"
    assert (media / "p1.jpg").read_text() == "jpg"
    sql = (WORK / "psql-stdin.sql").read_text()
    for needle in ["'/usr/src/app/upload'", "'/mnt/photos'", "'/usr/src/app/upload/library'", "'/mnt/lib'",
                   "('asset', 'originalPath')", "('person', 'thumbnailPath')"]:
        assert needle in sql, (needle, sql)
    # Without a map no path is rewritten.
    reset()
    (WORK / "psql-stdin.sql").write_text("")
    must_pass([hook("immich", "copy")], cfg | {"migrate_paths": {}})
    assert (WORK / "psql-stdin.sql").read_text() == ""

    # The generated UPDATE, run on SQLite (left() is substr), rewrites the longest prefix once.
    update = sql[sql.index("UPDATE %1$I"):sql.index("$q$, c.table_name")]
    update = (update.replace("%1$I", "asset").replace("%2$I", '"originalPath"')
              .replace("left(x.\"originalPath\", length(m.src) + 1)", "substr(x.\"originalPath\", 1, length(m.src) + 1)")
              .replace("left(x.\"originalPath\", length(p.src) + 1)", "substr(x.\"originalPath\", 1, length(p.src) + 1)")
)
    update = update.replace("UPDATE asset x", "UPDATE asset AS x")
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE asset (\"originalPath\" text)")
    db.execute("CREATE TABLE migrate_paths (src text, dst text)")
    db.executemany("INSERT INTO migrate_paths VALUES (?, ?)",
                   [("/usr/src/app/upload", "/mnt/photos"), ("/usr/src/app/upload/library", "/mnt/lib")])
    rows = ["/usr/src/app/upload/library/a.jpg", "/usr/src/app/upload/thumbs/b.jpg",
            "/usr/src/app/upload2/c.jpg", "/other/d.jpg", "/usr/src/app/upload"]
    db.executemany("INSERT INTO asset VALUES (?)", [(r,) for r in rows])
    db.execute(update)
    got = sorted(r[0] for r in db.execute('SELECT "originalPath" FROM asset'))
    assert got == sorted(["/mnt/lib/a.jpg", "/mnt/photos/thumbs/b.jpg", "/usr/src/app/upload2/c.jpg",
                          "/other/d.jpg", "/mnt/photos"]), got

    # The hook refuses a source whose database is not described.
    must_fail([hook("immich", "source-check")], {"instance": "t", "migrate_source_services": [],
                                                 "migrate_source_running": []}, ["source_database_engine"])


def check_catalog():
    catalog = yaml.safe_load((repo / "catalog/applications.yml").read_text())["applications"]
    for app in ["authentik", "immich"]:
        assert "migrate" in catalog[app]["extra"], app
        assert (repo / f"ansible/roles/{app}/tasks/migrate.yml").is_file()


def main():
    build_bin()
    build_copy()
    check_catalog()
    reset()
    check_refusals()
    check_dump_sources()
    check_import()
    check_first_deploy()
    check_authentik()
    check_credentials()
    check_immich()
    print("migrate-database: refusals, dump sources, key adoption, credentials, path rewrite behave")


if __name__ == "__main__":
    main()
