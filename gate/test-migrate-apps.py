#!/usr/bin/env python3
"""Exercise the migrate hooks of Forgejo, n8n, Plane, LiteLLM, Odoo and BookStack.

Checks: each app's first-deploy check (which tables and conditions decide that the target
holds data of its own, on PostgreSQL and on MariaDB); the source key each hook adopts (from
the source containers' environment, else the app's own file) and where it lands (Forgejo's
app.ini, n8n's config file, the instance's Vaultwarden item); the files each copy unpacks
with the target's owner and the files it leaves out; the refusal of a source with no key
before anything is stopped; LiteLLM's model rows removed after an import, and its routing
rendered from config only. Lab regressions from #1285 also cover Odoo's stock XML-ID
records and native filestore destination, plus BookStack's native upload layout and the
writable PsySH config directory its post-migration password reset requires.

Guards against: a target that cannot read the imported data because its key differs, a
source's app.ini or .env replacing the target's domain, SSH port, database or URL, a
first-deploy target counted as data (so Migrate refuses it) or imported data counted as
none (so it is overwritten silently), and a source's model route deciding where LiteLLM
sends requests.

The database engines are stubbed as in test-migrate-database.py, whose helpers this reuses.
"""

import importlib.util
import json
import os
import sqlite3
import subprocess
from pathlib import Path

import yaml

repo = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("migdb", repo / "gate/test-migrate-database.py")
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
WORK, COPY = m.WORK, m.COPY
UID, GID = os.getuid(), os.getgid()
ROLES = ["forgejo", "n8n", "plane", "litellm", "odoo", "bookstack"]
PG = {"provider": "postgresql", "instance": "pg", "name": "appdb", "role": "appdb",
      "engines": ["postgresql"]}
MARIA = {"provider": "mariadb", "instance": "mdb", "name": "appdb", "role": "appdb"}


def build():
    m.build_bin()
    m.build_copy()
    for role in ROLES:
        m.shutil.copytree(repo / f"ansible/roles/{role}", COPY / "roles" / role)
    # The PostgreSQL stub of test-migrate-database.py matches lower-case table names only.
    (WORK / "fake-psql.py").write_text((WORK / "fake-psql.py").read_text().replace("[a-z_]+", "[A-Za-z_]+"))
    # Fake MariaDB client: the same tables/counts file as psql, FROM `table`.
    m.script("mariadb", f"""echo "mariadb $*" >> "{m.LOG}"
exec python3 -I "{WORK}/fake-mariadb.py" "$@"
""")
    (WORK / "fake-mariadb.py").write_text(f"""import json, re, sys
cfg = json.load(open("{WORK}/psql.json"))
cmd = " ".join(sys.argv[1:])
if "information_schema.tables" in cmd:
    print("\\n".join(cfg["tables"]))
else:
    r = re.search(r"FROM `([a-z_]+)`", cmd)
    print(cfg["counts"].get(r.group(1), 0) if r else 0)
""")


def tar(src_files, out):
    src = WORK / (out.stem + "-src")
    for rel, text in src_files.items():
        (src / rel).parent.mkdir(parents=True, exist_ok=True)
        (src / rel).write_text(text)
    subprocess.run(["tar", "-C", str(src), "-czf", str(out), "."], check=True)
    return out


def source_vars(name, **more):
    return {"instance": "t", "migrate_source_kind": "docker", "migrate_source_services": [f"{name}-app", f"{name}-db"],
            "migrate_source_running": [f"{name}-app", f"{name}-db"], "source_database_engine": "postgresql",
            "source_database_version": "16", "source_database_container": f"{name}-db"} | more


def inspect(*env_lists):
    (WORK / "inspect.json").write_text(json.dumps([{"Config": {"Env": e}} for e in env_lists]))


def vault(name="homelab-infra_apps_t"):
    return json.loads((WORK / f"vault-{name}.json").read_text())


def has_data(role, cfg, tables, counts, **extra):
    m.set_tables(tables, counts)
    m.reset()
    m.must_pass([m.hook(role, "target-state"), m.show("migrate_target_has_data")],
                {"instance": "t"} | cfg | extra)
    return m.facts()["migrate_target_has_data"]


def check_first_deploy():
    cfg = {"app_config": {"app": PG | {"admin_user": "Homelab"}}}
    # Forgejo: only a user beyond the administrator and the system users (negative ids), or a repository.
    assert has_data("forgejo", cfg, ["user", "repository"], {"user": 0, "repository": 0}) is False
    sql = m.LOG.read_text()
    assert "id > 0 AND lower_name <> 'homelab'" in sql, sql
    assert has_data("forgejo", cfg, ["user", "repository"], {"user": 0, "repository": 3}) is True
    assert has_data("forgejo", cfg, [], {}) is False

    # n8n: a user with an e-mail, a workflow or a credential; the owner row without one is first-deploy state.
    assert has_data("n8n", cfg, ["user", "workflow_entity", "credentials_entity"], {}) is False
    assert "email IS NOT NULL" in m.LOG.read_text()
    assert has_data("n8n", cfg, ["user", "workflow_entity", "credentials_entity"], {"credentials_entity": 2}) is True

    assert has_data("plane", cfg, ["users", "workspaces", "issues"], {}) is False
    assert has_data("plane", cfg, ["users", "workspaces", "issues"], {"issues": 1}) is True

    # LiteLLM tables are mixed case and quoted.
    llm = ["LiteLLM_VerificationToken", "LiteLLM_TeamTable", "LiteLLM_UserTable"]
    assert has_data("litellm", cfg, llm, {}) is False
    assert "user_id <> 'default_user_id'" in m.LOG.read_text()
    assert has_data("litellm", cfg, llm, {"LiteLLM_VerificationToken": 1}) is True

    odoo = ["res_users", "res_partner", "crm_lead", "sale_order"]
    assert has_data("odoo", cfg, odoo, {}) is False
    # The lab's Odoo 18 first deploy includes public/default/portal template users
    # and partners. Execute the actual SQL predicates against their XML identities;
    # high IDs alone must not mean user data, and new rows must still refuse migration.
    tables = yaml.safe_load((repo / "ansible/roles/odoo/tasks/migrate.yml").read_text())[0]["block"][0]["vars"]["migrate_database_tables"]
    with sqlite3.connect(":memory:") as db:
        db.execute("CREATE TABLE ir_model_data (res_id INTEGER, module TEXT, model TEXT, name TEXT)")
        for table, model, names in [
            ("res_users", "res.users", ["user_root", "user_admin", "default_user", "public_user", "template_portal_user_id"]),
            ("res_partner", "res.partner", ["main_partner", "partner_root", "partner_admin", "public_partner", "default_user_res_partner", "template_portal_user_id_res_partner"]),
        ]:
            db.execute(f"CREATE TABLE {table} (id INTEGER)")
            for number, name in enumerate(names, 100):
                db.execute(f"INSERT INTO {table} VALUES (?)", (number,))
                db.execute("INSERT INTO ir_model_data VALUES (?, 'base', ?, ?)", (number, model, name))
            where = next(t["where"] for t in tables if t["table"] == table)
            assert db.execute(f"SELECT count(*) FROM {table} WHERE {where}").fetchone()[0] == 0
            db.execute(f"INSERT INTO {table} VALUES (1)")
            assert db.execute(f"SELECT count(*) FROM {table} WHERE {where}").fetchone()[0] == 1
    assert has_data("odoo", cfg, odoo, {"crm_lead": 1}) is True

    # BookStack runs on MariaDB: the rows go through that engine's client.
    maria = {"app_config": {"app": MARIA | {"admin_user": "admin@example.invalid"}}, "stub_provider": "mariadb"}
    bs = ["users", "books", "pages"]
    assert has_data("bookstack", maria, bs, {}) is False
    log = m.LOG.read_text()
    assert "mariadb --protocol=socket" in log and "system_name IS NULL AND email <> 'admin@example.invalid'" in log, log
    assert not any(c.startswith("psql") or " psql " in c for c in m.calls()), m.calls()
    assert has_data("bookstack", maria, bs, {"pages": 4}) is True


def check_forgejo():
    data = WORK / "fg-src"
    ini = data / "gitea/conf"
    ini.mkdir(parents=True)
    (ini / "app.ini").write_text("APP_NAME = Old\n[server]\nDOMAIN = old.example\n[security]\n"
                                 "INSTALL_LOCK = true\nSECRET_KEY = fg-secret-1\nINTERNAL_TOKEN = fg-token-2\n")
    src = source_vars("fg", migrate_source_data_path=str(data))
    m.must_pass([m.hook("forgejo", "source-check"),
                 m.show("_fg_mg_secret_key", "_fg_mg_internal_token", "migrate_excludes", "migrate_source_database")],
                src | {"migrate_excludes": []})
    got = m.facts()
    assert got["_fg_mg_secret_key"] == "fg-secret-1" and got["_fg_mg_internal_token"] == "fg-token-2", got
    assert got["migrate_excludes"] == ["gitea/conf/app.ini"] and got["migrate_source_database"]["name"] == "forgejo"
    # A source without the keys is refused before anything is stopped.
    (ini / "app.ini").write_text("[security]\nSECRET_KEY = only-secret\n")
    m.must_fail([m.hook("forgejo", "source-check")], src | {"migrate_excludes": []}, ["INTERNAL_TOKEN"])

    # Copy: the archive's files unpack, the target's app.ini keeps its settings and takes the keys.
    target = WORK / "fg-target"
    (target / "gitea/conf").mkdir(parents=True)
    target_ini = target / "gitea/conf/app.ini"
    target_ini.write_text("[server]\nDOMAIN = new.example\nSSH_PORT = 2222\n[runner]\nX = 1\n[security]\n"
                          "SECRET_KEY = target-secret\nINTERNAL_TOKEN = target-token\n")
    archive = tar({"git/repositories/o/r.git/HEAD": "ref", "gitea/data/x": "y"}, WORK / "fg.tar.gz")
    dump = WORK / "fg.dump"
    dump.write_text("FG-DUMP")
    m.reset()
    m.must_pass([m.hook("forgejo", "copy")], {
        "instance": "t", "forgejo_project_dir": str(target), "forgejo_app_ini": str(target_ini),
        "forgejo_data_owner": UID, "app_config": {"app": PG | {"data_path": str(target), "admin_user": "homelab"},
                                                  "hosting": {"method": "docker"}},
        "migrate_archive": str(archive), "migrate_database_dump": str(dump)},
        pre=m.source_host_pre(_fg_mg_secret_key="fg-secret-1", _fg_mg_internal_token="fg-token-2"))
    text = target_ini.read_text()
    assert "SECRET_KEY = fg-secret-1" in text and "INTERNAL_TOKEN = fg-token-2" in text, text
    assert "target-secret" not in text and "target-token" not in text
    assert "DOMAIN = new.example" in text and "SSH_PORT = 2222" in text and "[runner]" in text
    assert (target / "git/repositories/o/r.git/HEAD").read_text() == "ref"
    assert (WORK / "restored.dump").read_text() == "FG-DUMP"
    assert any(c.endswith(f"--project-directory {target} stop forgejo") for c in m.calls()), m.calls()
    assert (target / ".migrated-credentials-pending").is_file()

    # Deploy's side: the administrator and the hooks come back; a plain Deploy touches neither.
    admin = (repo / "ansible/roles/forgejo/tasks/admin.yml").read_text()
    for needle in ["change-password", "'--password', _forgejo_admin_password", "regenerate', 'hooks'",
                   ".migrated-credentials-pending"]:
        assert needle in admin, needle


def check_n8n():
    data = WORK / "n8n-src"
    data.mkdir()
    base = source_vars("n8n", migrate_source_data_path=str(data))
    # The key from the containers' environment wins; the config file is the fallback.
    inspect(["TZ=UTC", "N8N_ENCRYPTION_KEY=env-key-1"])
    m.must_pass([m.hook("n8n", "source-check"), m.show("_n8n_mg_key", "migrate_excludes")],
                base | {"migrate_excludes": []})
    assert m.facts() == {"_n8n_mg_key": "env-key-1", "migrate_excludes": ["config"]}, m.facts()
    inspect(["TZ=UTC"])
    (data / "config").write_text(json.dumps({"encryptionKey": "file-key-2"}))
    m.must_pass([m.hook("n8n", "source-check"), m.show("_n8n_mg_key")], base | {"migrate_excludes": []})
    assert m.facts()["_n8n_mg_key"] == "file-key-2"
    (data / "config").unlink()
    m.must_fail([m.hook("n8n", "source-check")], base | {"migrate_excludes": []}, ["encryptionKey"])

    target = WORK / "n8n-target"
    target.mkdir()
    (target / "config").write_text(json.dumps({"encryptionKey": "target-key"}))
    archive = tar({"binaryData/f": "b", "config": "source-config-must-not-win"}, WORK / "n8n.tar.gz")
    dump = WORK / "n8n.dump"
    dump.write_text("N8N-DUMP")
    m.reset()
    m.must_pass([m.hook("n8n", "copy")], {
        "instance": "t", "n8n_project_dir": str(WORK), "n8n_data_owner": UID, "n8n_native": False,
        "app_config": {"app": PG | {"data_path": str(target)}, "hosting": {"method": "docker"}},
        "migrate_archive": str(archive), "migrate_database_dump": str(dump)},
        pre=m.source_host_pre(_n8n_mg_key="env-key-1"))
    assert json.loads((target / "config").read_text()) == {"encryptionKey": "env-key-1"}
    assert (target / "binaryData/f").read_text() == "b"
    assert vault() == {"encryption_key": "env-key-1"}, vault()
    assert (WORK / "restored.dump").read_text() == "N8N-DUMP"
    assert any(c.endswith(f"--project-directory {WORK} stop") for c in m.calls())


def check_plane():
    src = source_vars("pl", migrate_source_data_path=str(WORK))
    inspect(["SECRET_KEY=plane-key-1", "OTHER=x"], ["SECRET_KEY=plane-key-1"])
    m.must_pass([m.hook("plane", "source-check"), m.show("_plane_mg_secret_key")], src | {"migrate_excludes": []})
    assert m.facts()["_plane_mg_secret_key"] == "plane-key-1"
    inspect(["TZ=UTC"])
    m.must_fail([m.hook("plane", "source-check")], src | {"migrate_excludes": []}, ["sets SECRET_KEY"])

    data, objects = WORK / "pl-data", WORK / "pl-objects"
    data.mkdir()
    objects.mkdir()
    archive = tar({"api/media/a.png": "png", "object-storage/plane/up/1": "obj"}, WORK / "pl.tar.gz")
    dump = WORK / "pl.dump"
    dump.write_text("PL-DUMP")
    cfg = {"instance": "t", "plane_project_dir": str(WORK), "plane_native_owner": UID, "plane_native": False,
           "app_config": {"app": PG | {"data_path": str(data), "object_storage_path": str(objects)},
                          "hosting": {"method": "docker"}},
           "migrate_archive": str(archive), "migrate_database_dump": str(dump)}
    m.reset()
    m.must_pass([m.hook("plane", "copy")], cfg, pre=m.source_host_pre(_plane_mg_secret_key="plane-key-1"))
    assert (data / "api/media/a.png").read_text() == "png"
    assert not (data / "object-storage").exists()
    assert (objects / "plane/up/1").read_text() == "obj", list(objects.rglob("*"))
    assert vault() == {"secret_key": "plane-key-1"}, vault()
    # A source without its own object storage copies none.
    objects2 = WORK / "pl-objects2"
    objects2.mkdir()
    only = tar({"api/media/b.png": "png"}, WORK / "pl2.tar.gz")
    cfg["app_config"]["app"]["object_storage_path"] = str(objects2)
    cfg["migrate_archive"] = str(only)
    m.must_pass([m.hook("plane", "copy")], cfg, pre=m.source_host_pre(_plane_mg_secret_key="plane-key-1"))
    assert list(objects2.iterdir()) == []


def check_litellm():
    src = source_vars("ll", migrate_source_data_path=str(WORK))
    inspect(["LITELLM_SALT_KEY=salt-1", "LITELLM_MASTER_KEY=master"])
    m.must_pass([m.hook("litellm", "source-check"), m.show("_litellm_mg_salt_key")], src)
    assert m.facts()["_litellm_mg_salt_key"] == "salt-1"
    inspect(["LITELLM_MASTER_KEY=master"])
    m.must_fail([m.hook("litellm", "source-check")], src, ["sets LITELLM_SALT_KEY"])

    dump = WORK / "ll.dump"
    dump.write_text("LL-DUMP")
    m.reset()
    m.must_pass([m.hook("litellm", "copy")], {
        "instance": "t", "litellm_project_dir": str(WORK), "litellm_native": False,
        "app_config": {"app": PG, "hosting": {"method": "docker"}},
        "migrate_archive": str(WORK / "unused.tar.gz"), "migrate_database_dump": str(dump)},
        pre=m.source_host_pre(_litellm_mg_salt_key="salt-1"))
    assert vault() == {"salt_key": "salt-1"}, vault()
    got = m.calls()
    delete = next(c for c in got if 'DELETE FROM "LiteLLM_ProxyModelTable"' in c)
    assert "to_regclass" in delete and "--username=postgres" in delete
    # The model rows go after the import and before anything starts again.
    assert got.index(next(c for c in got if c.startswith("restore "))) < got.index(delete)

    # Deploy renders routing from config only, whatever rows the database holds.
    models = [{"model_name": "local", "litellm_params": {"model": "ollama/llama3"}}]
    m.must_pass([{"ansible.builtin.template": {"src": str(COPY / "roles/litellm/templates/config.yaml.j2"),
                                                "dest": str(WORK / "litellm-config.yaml")}}],
                {"app_config": {"app": {"models": models}}})
    out = (WORK / "litellm-config.yaml").read_text()
    cfg = yaml.safe_load(out)
    assert [x["model_name"] for x in cfg["model_list"]] == ["local"]
    assert cfg["general_settings"]["store_model_in_db"] is False


def check_odoo():
    fs = WORK / "odoo-fs"
    (fs / "filestore/odoo").mkdir(parents=True)
    (fs / "filestore/odoo/own").write_text("target-attachment")
    archive = tar({"filestore/srcdb/ab/cd": "attachment", "sessions/s": "x"}, WORK / "odoo.tar.gz")
    dump = WORK / "odoo.dump"
    dump.write_text("OD-DUMP")
    cfg = {"instance": "t", "odoo_project_dir": str(WORK), "odoo_owner": UID, "odoo_group": GID, "odoo_native": False,
           "app_config": {"app": PG | {"filestore_path": str(fs), "name": "odoo"}, "hosting": {"method": "docker"}},
           "migrate_archive": str(archive), "migrate_database_dump": str(dump)}
    cfg["app_config"]["app"]["database"] = PG | {"name": "odoo"}
    m.reset()
    m.must_pass([m.hook("odoo", "copy")], cfg,
                pre=m.source_host_pre(migrate_source_database={"engine": "postgresql", "name": "srcdb"}))
    assert (fs / "filestore/odoo/ab/cd").read_text() == "attachment"
    assert not (fs / "filestore/srcdb").exists() and not (fs / "filestore/odoo/own").exists()
    assert not (fs / "sessions").exists()
    assert (WORK / "restored.dump").read_text() == "OD-DUMP"
    # The same database name needs no move.
    archive2 = tar({"filestore/odoo/zz": "z"}, WORK / "odoo2.tar.gz")
    m.must_pass([m.hook("odoo", "copy")], cfg | {"migrate_archive": str(archive2)},
                pre=m.source_host_pre(migrate_source_database={"engine": "postgresql", "name": "odoo"}))
    assert (fs / "filestore/odoo/zz").read_text() == "z"


    # Native Odoo's configured filestore is already the filestore directory; Docker's
    # bind mount is its parent. Stub only systemd and execute the actual native copy.
    native_hook = COPY / "roles/odoo/tasks/migrate.yml"
    tasks = yaml.safe_load(native_hook.read_text())
    for task in tasks[-1]["block"]:
        if "ansible.builtin.systemd_service" in task:
            task.pop("ansible.builtin.systemd_service")
            task["ansible.builtin.debug"] = {"msg": "stub stop native Odoo"}
    native_hook.write_text(yaml.safe_dump(tasks, sort_keys=False))
    native_root = WORK / "odoo-native"
    (native_root / "filestore/odoo").mkdir(parents=True)
    (native_root / "filestore/odoo/own").write_text("old native attachment")
    native_cfg = cfg | {"odoo_native": True, "odoo_native_data_dir": str(native_root),
                        "odoo_native_service": "odoo"}
    native_cfg["app_config"] = {"app": cfg["app_config"]["app"] | {"filestore_path": str(native_root / "filestore")}}
    m.must_pass([m.hook("odoo", "copy")], native_cfg,
                pre=m.source_host_pre(migrate_source_database={"engine": "postgresql", "name": "srcdb"}))
    assert (native_root / "filestore/odoo/ab/cd").read_text() == "attachment"
    assert not (native_root / "filestore/filestore").exists()
    assert not (native_root / "filestore/odoo/own").exists()


def check_bookstack():
    data = WORK / "bs-src"
    (data / "www").mkdir(parents=True)
    src = source_vars("bs", migrate_source_data_path=str(data), source_database_engine="mariadb",
                      source_database_version="10.11")
    inspect(["PUID=1000", "APP_KEY=base64:env-key"])
    m.must_pass([m.hook("bookstack", "source-check"), m.show("_bs_mg_app_key", "migrate_excludes", "migrate_source_database")],
                src | {"migrate_excludes": []})
    got = m.facts()
    assert got["_bs_mg_app_key"] == "base64:env-key" and got["migrate_excludes"] == ["www/.env"], got
    assert got["migrate_source_database"]["engine"] == "mariadb" and got["migrate_source_database"]["name"] == "bookstack"
    inspect(["PUID=1000"])
    (data / "www/.env").write_text('DB_HOST=old\nAPP_KEY="base64:file-key"\nAPP_URL=https://old\n')
    m.must_pass([m.hook("bookstack", "source-check"), m.show("_bs_mg_app_key")], src | {"migrate_excludes": []})
    assert m.facts()["_bs_mg_app_key"] == "base64:file-key"
    (data / "www/.env").unlink()
    m.must_fail([m.hook("bookstack", "source-check")], src | {"migrate_excludes": []}, ["sets no APP_KEY"])

    target = WORK / "bs-target"
    target.mkdir()
    archive = tar({"www/uploads/images/p.png": "img", "www/themes/t": "theme"}, WORK / "bs.tar.gz")
    dump = WORK / "bs.dump"
    dump.write_text("BS-DUMP")
    m.reset()
    m.must_pass([m.hook("bookstack", "copy")], {
        "instance": "t", "bookstack_project_dir": str(WORK), "bookstack_owner": UID, "bookstack_group": GID,
        "bookstack_native": False,
        "app_config": {"app": MARIA | {"data_path": str(target), "admin_user": "admin@example.invalid"},
                       "hosting": {"method": "docker"}},
        "migrate_archive": str(archive), "migrate_database_dump": str(dump)},
        pre=m.source_host_pre(_bs_mg_app_key="base64:env-key"))
    assert (target / "www/uploads/images/p.png").read_text() == "img"
    assert vault() == {"app_key": "base64:env-key"}, vault()
    assert (WORK / "restored.dump").read_text() == "BS-DUMP"
    assert (WORK / ".migrated-credentials-pending").is_file()
    native_hook = COPY / "roles/bookstack/tasks/migrate.yml"
    tasks = yaml.safe_load(native_hook.read_text())
    for task in tasks[-1]["block"]:
        if task.get("ansible.builtin.include_tasks") == "php-version.yml":
            task.pop("ansible.builtin.include_tasks")
            task["ansible.builtin.debug"] = {"msg": "stub native service discovery"}
    native_hook.write_text(yaml.safe_dump(tasks, sort_keys=False))
    native_target = WORK / "bs-native"
    native_target.mkdir()
    native_archive = tar({"www/uploads/images/p.png": "public", "www/files/f": "private",
                          "www/images/i": "private-image", "www/themes/t": "theme"}, WORK / "bs-native.tar.gz")
    m.must_pass([m.hook("bookstack", "copy")], {
        "instance": "t", "bookstack_project_dir": str(WORK), "bookstack_owner": UID, "bookstack_group": GID,
        "bookstack_native": True, "bookstack_native_services": [],
        "app_config": {"app": MARIA | {"data_path": str(native_target), "admin_user": "admin@example.invalid"},
                       "hosting": {"method": "native"}},
        "migrate_archive": str(native_archive), "migrate_database_dump": str(dump)},
        pre=m.source_host_pre(_bs_mg_app_key="base64:env-key"))
    for path, content in {"public-uploads/images/p.png": "public", "storage-uploads/files/f": "private",
                          "storage-uploads/images/i": "private-image", "themes/t": "theme"}.items():
        assert (native_target / path).read_text() == content
    admin = (repo / "ansible/roles/bookstack/tasks/admin.yml").read_text()
    assert "bookstack:create-admin" in admin and "Hash::make" in admin and ".migrated-credentials-pending" in admin


def check_bookstack_password():
    """The recorded password reaches tinker as base64, so `$` in it is not interpolated by PHP."""
    marker = WORK / ".migrated-credentials-pending"
    marker.write_text("pending")
    password = "p$word${x}$"
    m.reset()
    m.must_pass([{"ansible.builtin.include_role": {"name": "bookstack", "tasks_from": "admin"}}], {
        "instance": "t", "bookstack_project_dir": str(WORK), "bookstack_native": False,
        "bookstack_owner": UID, "bookstack_group": GID, "bookstack_admin_marker": str(WORK / "admin-marker"),
        "_bookstack_admin_password": password, "homelabinfra_no_log": False, "homelabinfra_vault": {"apps": {"t": {"admin_password": password}}},
        "app_config": {"app": {"admin_user": "a$b@example.invalid", "admin_name": "A"}}})
    call = next(c for c in m.calls() if "tinker" in c)
    import base64
    assert base64.b64encode(password.encode()).decode() in call and password not in call, call
    assert base64.b64encode(b"a$b@example.invalid").decode() in call and "a$b" not in call, call
    assert not marker.exists()
    marker.write_text("pending")
    m.script("php", f"""test "$XDG_CONFIG_HOME" = "{WORK}/storage" || exit 42
echo reset
""")
    m.must_pass([{"ansible.builtin.include_role": {"name": "bookstack", "tasks_from": "admin"}}], {
        "instance": "t", "bookstack_project_dir": str(WORK), "bookstack_native": True,
        "bookstack_native_current": str(WORK), "bookstack_artisan": ["php", "artisan"],
        "bookstack_artisan_chdir": str(WORK), "bookstack_artisan_user": str(UID),
        "bookstack_owner": UID, "bookstack_group": GID, "bookstack_admin_marker": str(WORK / "admin-marker"),
        "_bookstack_admin_password": password, "homelabinfra_no_log": False,
        "homelabinfra_vault": {"apps": {"t": {"admin_password": password}}},
        "app_config": {"app": {"admin_user": "admin@example.invalid", "admin_name": "A"}}})
    assert not marker.exists()


def check_catalog():
    catalog = yaml.safe_load((repo / "catalog/applications.yml").read_text())["applications"]
    for app in ROLES:
        assert "migrate" in catalog[app]["extra"], app
        assert (repo / f"ansible/roles/{app}/tasks/migrate.yml").is_file(), app


def main():
    build()
    check_catalog()
    check_first_deploy()
    check_forgejo()
    check_n8n()
    check_plane()
    check_litellm()
    check_odoo()
    check_bookstack()
    check_bookstack_password()
    print("migrate-apps: first-deploy checks, key adoption, file copies, LiteLLM model rows behave")


if __name__ == "__main__":
    main()
