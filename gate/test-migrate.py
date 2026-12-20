#!/usr/bin/env python3
"""Exercise Migrate App's real task files and the Servarr and Vaultwarden migrate hooks.

Checks: the missing-guest, missing-hook and Kubernetes-target refusals; the no-change rerun;
the longest-prefix path map and the missing-path refusal; the non-empty-target refusal and
the overwrite backup; the source stopped for the copy, never written, and started again
after a failed copy; each `cutover` setting; the Servarr excluded directories and
missing-root-folder refusal; Vaultwarden's non-SQLite refusal, user detection and
config.json key removal; the Rundeck template and catalog opt-ins.

Guards against: Migrate copying from a source it should have refused, leaving the source
stopped after a failure, writing to the source's data, or the target keeping the source's
domain, admin token or SMTP settings.
"""

import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import tarfile
import tempfile
from pathlib import Path

import yaml

repo = Path(__file__).resolve().parents[1]
ansible = Path.home() / ".venvs/homelab-ansible/bin/ansible-playbook"
TASKS = repo / "ansible/tasks/migrate"
WORK = Path(tempfile.mkdtemp(prefix="gate-migrate-"))
BIN = WORK / "bin"
DOCKER_LOG = WORK / "docker.log"
TAR_LOG = WORK / "tar.log"
FAKE_DOCKER = """#!/bin/sh
echo "$*" >> "{log}"
case "$1" in
  ps) echo c1 ;;
  inspect) cat "{inspect}" ;;
esac
exit 0
"""


def run(tasks, extra=None, roles=None, pre=None):
    """Run `tasks` in one localhost play; returns (returncode, output)."""
    plays = []
    if pre:
        plays.append({"hosts": "localhost", "gather_facts": False, "tasks": pre})
    plays.append({"hosts": "localhost", "gather_facts": False, "vars": extra or {}, "tasks": tasks})
    path = WORK / "play.yml"
    path.write_text(yaml.safe_dump(plays))
    env = os.environ | {"ANSIBLE_STDOUT_CALLBACK": "default", "ANSIBLE_NOCOLOR": "1",
                        "ANSIBLE_CALLBACK_RESULT_FORMAT": "json",
                        "ANSIBLE_ROLES_PATH": str(roles or repo / "ansible/roles"),
                        "PATH": str(BIN) + os.pathsep + os.environ["PATH"]}
    result = subprocess.run([str(ansible), "-i", "localhost,", "-c", "local", str(path)],
                            env=env, text=True, capture_output=True, check=False,
                            stdin=subprocess.DEVNULL)
    return result.returncode, result.stdout + result.stderr


def must_pass(tasks, extra=None, **kw):
    rc, out = run(tasks, extra, **kw)
    assert rc == 0, out
    return out


def must_fail(tasks, extra, needles, **kw):
    rc, out = run(tasks, extra, **kw)
    assert rc != 0, out
    for needle in needles:
        assert needle in out, (needle, out[-3000:])
    return out


def include(path, **vars_):
    task = {"ansible.builtin.include_tasks": str(path)}
    if vars_:
        task["vars"] = vars_
    return task


def hook(phase):
    return {"ansible.builtin.include_role": {"name": "{{ fixture_role }}", "tasks_from": "migrate"},
            "vars": {"migrate_phase": phase}}


def show(*names):
    return {"ansible.builtin.copy": {
        "dest": str(WORK / "facts.json"),
        "content": "{{ " + "{" + ", ".join(f"'{n}': {n}" for n in names) + "}" + " | to_json }}"}}


def facts():
    return json.loads((WORK / "facts.json").read_text())


def hashes(root):
    return {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(Path(root).rglob("*")) if p.is_file()}


PREFLIGHT_BASE = {
    "instance": "vaultwarden", "migrate_app": "vaultwarden", "migrate_app_name": "Vaultwarden",
    "migrate_source_host": "source.example.invalid", "migrate_source_data_path": "/srv/vw/data/",
    "migrate_source_kind": "docker", "migrate_overwrite": False,
    "migrate_guest_hosts": ["vaultwarden"], "migrate_roles_dir": str(repo / "ansible/roles"),
    "homelabinfra_config": {"infrastructure": {}},
    "app_config": {"hosting": {"method": "native"}, "app": {"service_name": "vaultwarden"},
                   "backup": {"enabled": True, "application_consistent": True}},
}


def check_preflight():
    task = include(TASKS / "preflight.yml")
    must_fail([task], PREFLIGHT_BASE | {"migrate_guest_hosts": []},
              ["No Proxmox guest is tagged _vaultwarden", "Run the Deploy Vaultwarden job"])
    must_fail([task], PREFLIGHT_BASE | {"migrate_app": "gatus", "migrate_app_name": "Gatus"},
              ["Gatus has no migrate hook (roles/gatus/tasks/migrate.yml)"])
    must_fail([task], PREFLIGHT_BASE | {"app_config": PREFLIGHT_BASE["app_config"]
                                        | {"hosting": {"method": "kubernetes"}}},
              ["vaultwarden is hosted on kubernetes"])
    # Each refusal comes before any contact: the hook check precedes the guest check.
    must_fail([task], PREFLIGHT_BASE | {"migrate_app": "gatus", "migrate_app_name": "Gatus",
                                        "migrate_guest_hosts": []}, ["Gatus has no migrate hook"])
    recorded = {"apps": {"vaultwarden": {"migrated_from": {
        "host": "source.example.invalid", "data_path": "/srv/vw/data"}}}}
    for overrides, rerun in [({}, False),
                             ({"homelabinfra_infra": recorded}, True),
                             ({"homelabinfra_infra": recorded, "migrate_overwrite": True}, False),
                             ({"homelabinfra_infra": recorded, "migrate_source_data_path": "/srv/other"}, False)]:
        must_pass([task, show("_mg_rerun", "_mg_role", "_mg_backup_available")], PREFLIGHT_BASE | overrides)
        assert facts()["_mg_rerun"] is rerun, overrides
    assert facts()["_mg_role"] == "vaultwarden" and facts()["_mg_backup_available"] is True
    must_pass([task, show("_mg_role")], PREFLIGHT_BASE | {
        "migrate_app": "radarr", "app_config": {"deploy": {"role": "servarr"}, "stack": "media"}})
    assert facts()["_mg_role"] == "servarr"


def check_map_path():
    paths = {"/mnt/media": "/data", "/mnt/media/films/": "/films", "/": "/root-map"}
    cases = {"/mnt/media/films/A": "/films/A", "/mnt/media/films": "/films",
             "/mnt/media/tv/B": "/data/tv/B", "/mnt/media2/x": "/root-map/mnt/media2/x"}
    for source, target in cases.items():
        must_pass([include(TASKS / "map-path.yml"), show("migrate_mapped_path")],
                  {"migrate_paths": paths, "migrate_map_path": source})
        assert facts()["migrate_mapped_path"] == target, (source, facts())
    must_pass([include(TASKS / "map-path.yml"), show("migrate_mapped_path")],
              {"migrate_paths": {"/mnt/media": "/data"}, "migrate_map_path": "/srv/x"})
    assert facts()["migrate_mapped_path"] == "/srv/x"


def check_target():
    roles = WORK / "roles"
    (roles / "fixture/tasks").mkdir(parents=True)
    (roles / "fixture/tasks/migrate.yml").write_text(yaml.safe_dump([
        {"ansible.builtin.set_fact": {"migrate_target_has_data": "{{ fixture_has_data }}"},
         "when": "migrate_phase == 'target-state'"}]))
    exists = WORK / "target-path"
    exists.mkdir()
    base = {"instance": "fixture", "migrate_role": "fixture", "migrate_overwrite": False,
            "migrate_backup_available": True, "fixture_has_data": False,
            "migrate_paths": {"/a": str(exists)}}
    task = include(TASKS / "target-check.yml")
    must_fail([task], base | {"migrate_paths": {"/a": str(exists), "/b": "/gate/missing-1",
                                                "/c": "/gate/missing-2"}},
              ["/gate/missing-1, /gate/missing-2"], roles=roles)
    must_pass([task, show("migrate_backup_needed")], base, roles=roles)
    assert facts()["migrate_backup_needed"] is False
    must_fail([task], base | {"fixture_has_data": True},
              ["already holds data beyond its first deploy"], roles=roles)
    must_pass([task, show("migrate_backup_needed")], base | {"fixture_has_data": True,
                                                            "migrate_overwrite": True}, roles=roles)
    assert facts()["migrate_backup_needed"] is True
    must_fail([task], base | {"fixture_has_data": True, "migrate_overwrite": True,
                              "migrate_backup_available": False},
              ["Backup App cannot back it up"], roles=roles)


def check_playbook():
    plays = yaml.safe_load((repo / "ansible/playbooks/apps/migrate.yml").read_text())
    names = [p["name"] for p in plays]
    backup = next(p for p in plays if "import_playbook" in str(p))
    assert backup["ansible.builtin.import_playbook"] == "../maintenance/backup-app.yml"
    assert "_mg_backup_needed" in backup["when"]
    # Backup runs after the target check and before anything stops the source.
    assert names.index(backup["name"]) < names.index("Migrate App | Archive the source")
    check = next(p for p in plays if p["name"] == "Migrate App | Check the source against the target")
    assert "_application_backup_complete" in str(check["tasks"][0])
    # The no-change rerun adds neither end, so no play reaches the source or the target,
    # and the record play writes nothing.
    resolve = plays[0]
    for task in resolve["tasks"]:
        assert task["when"] == "not _mg_rerun | bool", task
    record = plays[-1]
    for task in record["tasks"]:
        assert task["when"] == "not _mg_rerun | bool", task
    for play in plays[1:]:
        if "hosts" in play:
            assert play["hosts"] in {"migrate_source", "migrate_target", "localhost"}
    # A failure on any host ends the whole run, and the source is stopped only after the
    # target's checks all passed: Play 5 publishes that as its last task.
    for play in plays:
        if "hosts" in play:
            assert play.get("any_errors_fatal") is True, play["name"]
    assert check["tasks"][-1]["ansible.builtin.set_fact"] == {"_mg_target_ready": True}
    assert check["tasks"][-1]["delegate_to"] == "localhost"
    archive = next(p for p in plays if p["name"] == "Migrate App | Archive the source")
    assert archive["tasks"][0]["ansible.builtin.assert"]["that"] == "hostvars['localhost']._mg_target_ready | bool"
    # Success is a positive fact set only after the hook's copy returned; cutover and the
    # record both require it, so a copy that never ran can neither retire nor record.
    assert resolve["pre_tasks"][1]["ansible.builtin.set_fact"]["_mg_copy_ok"] is False
    copy = next(p for p in plays if p["name"] == "Migrate App | Copy into the target")
    block = copy["tasks"][0]["block"]
    assert block[0]["vars"]["migrate_phase"] == "copy"
    assert block[1]["ansible.builtin.set_fact"] == {"_mg_copy_ok": True}
    assert "_mg_copy_ok" not in str(copy["tasks"][0]["rescue"])
    settle = next(p for p in plays if p["name"] == "Migrate App | Settle the source")
    assert settle["tasks"][0]["vars"]["migrate_copy_ok"] == "{{ hostvars['localhost']._mg_copy_ok | bool }}"
    assert record["tasks"][0]["ansible.builtin.assert"]["that"] == "_mg_copy_ok | bool"


def source_fixture(name):
    data = WORK / name
    data.mkdir()
    inspect = WORK / f"{name}.inspect.json"
    inspect.write_text(json.dumps([{"Name": "/vw", "State": {"Running": True},
                                    "Mounts": [{"Source": str(data)}],
                                    "Config": {"Env": ["TZ=UTC"]}},
                                   {"Name": "/other", "State": {"Running": True},
                                    "Mounts": [{"Source": "/srv/elsewhere"}]}]))
    (BIN / "docker").write_text(FAKE_DOCKER.format(log=DOCKER_LOG, inspect=inspect))
    (BIN / "docker").chmod(0o755)
    DOCKER_LOG.write_text("")
    return data, inspect


def docker_calls():
    return [line.split() for line in DOCKER_LOG.read_text().splitlines()]


def source_vars(data, **more):
    return {"instance": f"gate-{os.getpid()}", "migrate_source_data_path": str(data),
            "migrate_source_kind": "docker", "migrate_source_unit": "unused",
            "migrate_archive_local": str(WORK / "fetched.tar.gz")} | more


def check_source():
    data, _ = source_fixture("source")
    # Record the mode of the directory tar writes its archive into, then run the real tar.
    real_tar = shutil.which("tar")
    (BIN / "tar").write_text(f"""#!/bin/sh
for a in "$@"; do [ "$prev" = -czf ] && stat -c %a "$(dirname "$a")" >> "{TAR_LOG}"; prev="$a"; done
exec "{real_tar}" "$@"
""")
    (BIN / "tar").chmod(0o755)
    TAR_LOG.write_text("")
    (data / "db.sqlite3").write_text("db")
    (data / "keep").mkdir()
    (data / "keep/file").write_text("x")
    (data / "MediaCover").mkdir()
    (data / "MediaCover/poster").write_text("x")
    before = hashes(data)
    steps = [include(TASKS / "source-inspect.yml"), include(TASKS / "source-copy.yml"),
             show("migrate_source_services", "migrate_source_running")]
    must_pass(steps, source_vars(data, migrate_excludes=["MediaCover"]))
    assert facts() == {"migrate_source_services": ["vw"], "migrate_source_running": ["vw"]}
    calls = docker_calls()
    assert ["stop", "vw"] in calls and not any(c[0] == "start" for c in calls), calls
    with tarfile.open(WORK / "fetched.tar.gz") as archive:
        members = archive.getnames()
    assert "./db.sqlite3" in members and "./keep/file" in members
    assert not any("MediaCover" in m for m in members), members
    assert hashes(data) == before
    # tar wrote into a private directory no other local user can enter, removed afterwards.
    assert TAR_LOG.read_text().split() == ["700"], TAR_LOG.read_text()
    assert not list(Path("/var/tmp").glob(f"homelab-migrate-gate-{os.getpid()}-*"))
    # A data path holding /var/tmp is refused before anything is created or stopped.
    DOCKER_LOG.write_text("")
    must_fail([include(TASKS / "source-copy.yml")],
              source_vars("/var", migrate_source_running=["vw"]), ["inside the source data path /var"])
    assert docker_calls() == []

    # A failed copy starts what it stopped again and fails the run.
    DOCKER_LOG.write_text("")
    secret = data / "unreadable"
    secret.write_text("x")
    secret.chmod(0)
    try:
        if not os.access(secret, os.R_OK):  # as root tar still reads it, so skip this case
            must_fail(steps, source_vars(data), ["The copy failed. vw on localhost was started again"])
            calls = docker_calls()
            assert calls.index(["stop", "vw"]) < calls.index(["start", "vw"]), calls
    finally:
        secret.chmod(0o600)
        secret.unlink()

    # Settle: a rehearsal starts the source again, a cutover leaves it stopped and disabled.
    settle = include(TASKS / "source-settle.yml")
    common = {"migrate_source_kind": "docker", "migrate_source_services": ["vw"],
              "migrate_source_running": ["vw"]}
    for cutover, expected, absent in [(False, ["start", "vw"], "update"),
                                      (True, ["update", "--restart=no", "vw"], "start")]:
        DOCKER_LOG.write_text("")
        must_pass([settle], common | {"migrate_copy_ok": True, "migrate_cutover": cutover})
        calls = docker_calls()
        assert expected in calls and not any(c[0] == absent for c in calls), (cutover, calls)
    DOCKER_LOG.write_text("")
    must_fail([settle], common | {"migrate_copy_ok": False, "migrate_cutover": True},
              ["The copy failed"])
    assert ["start", "vw"] in docker_calls()
    assert hashes(data) == before


def check_vaultwarden():
    data, inspect = source_fixture("vw-source")
    sqlite3.connect(data / "db.sqlite3").close()
    base = {"fixture_role": "vaultwarden", "instance": "vaultwarden",
            "migrate_source_data_path": str(data), "migrate_source_kind": "docker",
            "migrate_source_services": ["vw"], "app_config": {"app": {"data_path": str(data)}}}
    must_pass([hook("source-check"), show("migrate_excludes")], base)
    assert facts()["migrate_excludes"] == ["icon_cache", "tmp"]
    inspect.write_text(json.dumps([{"Config": {"Env": ["DATABASE_URL=postgresql://vw@db/vw"]}}]))
    must_fail([hook("source-check")], base, ["uses PostgreSQL, not SQLite"])
    (data / "config.json").write_text(json.dumps({"database_url": "mysql://vw@db/vw"}))
    must_fail([hook("source-check")], base, ["uses MySQL, not SQLite"])
    (data / "config.json").unlink()

    # The target holds data once it has any user.
    target = WORK / "vw-target"
    target.mkdir()
    tbase = base | {"app_config": {"app": {"data_path": str(target)}}}
    must_pass([hook("target-state"), show("migrate_target_has_data")], tbase)
    assert facts()["migrate_target_has_data"] is False
    db = sqlite3.connect(target / "db.sqlite3")
    db.execute("CREATE TABLE users (uuid TEXT)")
    db.commit()
    must_pass([hook("target-state"), show("migrate_target_has_data")], tbase)
    assert facts()["migrate_target_has_data"] is False
    db.execute("INSERT INTO users VALUES ('u1')")
    db.commit()
    db.close()
    must_pass([hook("target-state"), show("migrate_target_has_data")], tbase)
    assert facts()["migrate_target_has_data"] is True

    # The copy keeps every file and drops the config.json keys Deploy owns.
    staged = WORK / "vw-staged"
    for rel in ["db.sqlite3", "rsa_key.pem", "attachments/c1/a1", "sends/s1/f1"]:
        (staged / rel).parent.mkdir(parents=True, exist_ok=True)
        (staged / rel).write_text(rel)
    (staged / "config.json").write_text(json.dumps({
        "domain": "https://old.example.invalid", "admin_token": "old", "smtp_host": "mail",
        "smtp_port": 25, "signups_allowed": True, "invitations_allowed": False}))
    archive = WORK / "vw.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        tar.add(staged, arcname=".")
    fresh = WORK / "vw-fresh"
    fresh.mkdir(mode=0o750)
    must_pass([{"ansible.builtin.stat": {"path": str(fresh)}, "register": "_vw_mg_target"},
               include(repo / "ansible/roles/vaultwarden/tasks/migrate-unpack.yml")],
              {"app_config": {"app": {"data_path": str(fresh)}}, "migrate_archive": str(archive)})
    for rel in ["db.sqlite3", "rsa_key.pem", "attachments/c1/a1", "sends/s1/f1"]:
        assert (fresh / rel).read_text() == rel
    kept = json.loads((fresh / "config.json").read_text())
    assert kept == {"signups_allowed": True, "invitations_allowed": False}, kept
    assert (fresh / "config.json").stat().st_mode & 0o777 == 0o600
    assert not any(p.stat().st_mode & 0o007 for p in fresh.rglob("*"))


def check_servarr():
    data, _ = source_fixture("servarr-source")
    (data / "config.xml").write_text("<Config><Port>7878</Port><ApiKey>k</ApiKey></Config>")
    excluded = ["MediaCover", "logs", "Backups", "Sentry", "UpdateLogs"]
    for name in excluded + ["Definitions"]:
        (data / name).mkdir()
        (data / name / "f").write_text("x")
    (data / "radarr.db").write_text("db")
    base = {"fixture_role": "servarr", "instance": "radarr", "migrate_source_data_path": str(data),
            "ansible_host": "source.example.invalid", "app_config": {"app": {"service_name": "radarr"}}}
    must_pass([hook("source-check"), show("migrate_excludes", "servarr_migrate_address")], base)
    assert facts() == {"migrate_excludes": excluded,
                       "servarr_migrate_address": "http://source.example.invalid:7878"}
    must_pass([include(TASKS / "source-inspect.yml"), include(TASKS / "source-copy.yml")],
              source_vars(data, migrate_excludes=excluded))
    with tarfile.open(WORK / "fetched.tar.gz") as archive:
        tops = {m.split("/")[1] for m in archive.getnames() if m.count("/") >= 1}
    assert tops == {"config.xml", "radarr.db", "Definitions"}, tops

    present = WORK / "library"
    present.mkdir()
    pre = [{"ansible.builtin.add_host": {"name": "migrate_source", "servarr_migrate_root_paths": [
        str(present), "/gate/films", "/gate/tv"]}}]
    must_fail([hook("target-check")], {"fixture_role": "servarr", "instance": "radarr"},
              ["library at /gate/films, /gate/tv, which does not exist"], pre=pre)
    out = must_fail([hook("target-check")], {"fixture_role": "servarr", "instance": "radarr"},
                    ["/gate/films"], pre=pre)
    assert str(present) + "," not in out.split("library at")[-1].split("which")[0]

    # A mapped root folder is checked at its mapped path, not the source's.
    mapped = WORK / "mapped-films"
    mapped.mkdir()
    pre = [{"ansible.builtin.add_host": {"name": "migrate_source", "servarr_migrate_root_paths": [
        str(present), "/gate/films"]}}]
    must_pass([hook("target-check")], {"fixture_role": "servarr", "instance": "radarr",
              "migrate_paths": {"/gate/films": str(mapped)}}, pre=pre)
    pre = [{"ansible.builtin.add_host": {"name": "migrate_source", "servarr_migrate_root_paths": [
        "/gate/films/a"]}}]
    must_fail([hook("target-check")], {"fixture_role": "servarr", "instance": "radarr",
              "migrate_paths": {"/gate/films": str(mapped)}},
              [str(mapped) + "/a, which does not exist"], pre=pre)
    check_servarr_path_rewrite()


def check_servarr_path_rewrite():
    """The copy phase rewrites every stored library path through migrate.paths."""
    # The archive is not unpacked here: the rewrite runs on a database already in place.
    src = WORK / "arr-src"
    src.mkdir()
    db = sqlite3.connect(src / "sonarr.db")
    db.execute("CREATE TABLE RootFolders (Id INTEGER PRIMARY KEY, Path TEXT)")
    db.execute("CREATE TABLE Series (Id INTEGER PRIMARY KEY, Path TEXT)")
    db.execute("CREATE TABLE Movies (Id INTEGER PRIMARY KEY, Path TEXT)")
    db.executemany("INSERT INTO RootFolders (Path) VALUES (?)", [("/old/tv",), ("/other/kids",)])
    db.executemany("INSERT INTO Series (Path) VALUES (?)",
                   [("/old/tv/A",), ("/old/tv2/B",), ("/other/kids/C",), ("/unmapped/D",)])
    db.commit()
    db.close()
    config = src
    extra = {"fixture_role": "servarr", "instance": "sonarr",
             "app_config": {"app": {"config_path": str(config), "media_kind": "sonarr"}},
             "migrate_paths": {"/old/tv": "/new/series", "/other": "/new/other/"}}
    must_pass([include(repo / "ansible/roles/servarr/tasks/migrate-paths.yml")], extra)
    rows = sqlite3.connect(config / "sonarr.db")
    assert sorted(r[0] for r in rows.execute("SELECT Path FROM RootFolders")) == [
        "/new/other/kids", "/new/series"], list(rows.execute("SELECT Path FROM RootFolders"))
    assert sorted(r[0] for r in rows.execute("SELECT Path FROM Series")) == [
        "/new/other/kids/C", "/new/series/A", "/old/tv2/B", "/unmapped/D"]


def check_rundeck():
    catalog = yaml.safe_load((repo / "catalog/applications.yml").read_text())["applications"]
    actions = yaml.safe_load((repo / "rundeck/app-actions.yml").read_text())
    assert actions["app_actions"]["migrate"]["template"] == "migrate-app.yaml"
    job = yaml.safe_load((repo / "rundeck/jobs/migrate-app.yaml").read_text())[0]
    script = job["sequence"]["commands"][0]["script"]
    assert "exec lab-run playbooks/apps/migrate.yml" in script
    options = {o["name"]: o for o in job["options"]}
    assert set(options) == {"instance", "source_host", "source_data_path", "source_kind",
                            "overwrite", "cutover", "source_database_engine",
                            "source_database_version", "source_database_container",
                            "source_database_name", "source_database_user"}
    assert options["overwrite"]["value"] == "false" and options["cutover"]["value"] == "false"
    assert options["source_kind"]["values"] == ["docker", "native"]
    migrating = {app for app, entry in catalog.items() if "migrate" in entry.get("extra", [])}
    assert {"vaultwarden", "radarr", "sonarr", "lidarr", "prowlarr"} <= migrating, migrating
    for app in migrating:
        defaults = yaml.safe_load((repo / f"ansible/vars/app-defaults/{app}.yml").read_text())
        role = (defaults[f"{app.replace('-', '_')}_defaults"].get("deploy") or {}).get("role", app)
        assert (repo / f"ansible/roles/{role}/tasks/migrate.yml").is_file(), app
    for gone in ["ansible/playbooks/apps/migrate-servarr.yml", "rundeck/jobs/migrate-servarr.yaml"]:
        assert not (repo / gone).exists()
    tracked = subprocess.run(["git", "-C", str(repo), "grep", "-l", "migrate-servarr", "--", ".", ":!gate/test-migrate.py"],
                             text=True, capture_output=True, check=False).stdout.split()
    assert tracked == [], tracked


def main():
    BIN.mkdir()
    check_rundeck()
    check_playbook()
    check_preflight()
    check_map_path()
    check_target()
    check_source()
    check_vaultwarden()
    check_servarr()
    print("migrate: refusals, path map, source safety, cutover and both hooks behave")


if __name__ == "__main__":
    main()
