#!/usr/bin/env python3
"""Exercise the migrate hooks of Home Assistant, Actual Budget, Karakeep and Frigate.

Checks: each hook's first-deploy check (a target holding only what Deploy creates is empty;
a user, budget, bookmark or event makes it data); the source check that refuses a directory
that is not the app's and leaves out what is not copied (Home Assistant and Frigate keep
only `.storage` and the event database, Karakeep leaves out its search index); the copy
into the target with the target's owner, and that it leaves the rendered configuration.yaml,
secrets.yaml and config.yml as they were; Home Assistant's address rewrite (`host:port`
beats `host`, an unmapped device keeps its address, URLs are rewritten) and its refusal of
an instance homelab-infra does not hold; Frigate's recording-path rewrite through
`migrate.paths`.

Guards against: a rendered file replaced by the source's, a device that is not moving
repointed, an integration left at an address the move retires, and a source stopped before
an unknown instance is found.
"""

import hashlib
import importlib.util
import json
import os
import sqlite3
import subprocess
from pathlib import Path

repo = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("migdb", repo / "gate/test-migrate-database.py")
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
WORK, COPY = m.WORK, m.COPY
UID = os.getuid()
ROLES = ["home-assistant", "actual-budget", "karakeep", "frigate"]
INFRA = {"apps": {"vw": {"host": "10.0.0.9", "port": 8080}, "mqtt": {"host": "10.0.0.7"}}}


def build():
    m.build_bin()
    m.build_copy()
    for role in ROLES:
        m.shutil.copytree(repo / f"ansible/roles/{role}", COPY / "roles" / role)


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def tar(files, name):
    src = WORK / (name + "-src")
    m.shutil.rmtree(src, ignore_errors=True)
    for rel, data in files.items():
        (src / rel).parent.mkdir(parents=True, exist_ok=True)
        if isinstance(data, bytes):
            (src / rel).write_bytes(data)
        else:
            (src / rel).write_text(data)
    out = WORK / f"{name}.tar.gz"
    subprocess.run(["tar", "-C", str(src), "-czf", str(out), "."], check=True)
    return out


def sqlite_bytes(name, statements):
    path = WORK / f"{name}.sqlite"
    path.unlink(missing_ok=True)
    con = sqlite3.connect(path)
    for s in statements:
        con.execute(s)
    con.commit()
    con.close()
    return path.read_bytes()


def target(name, files):
    root = WORK / f"target-{name}"
    m.shutil.rmtree(root, ignore_errors=True)
    for rel, data in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_bytes(data if isinstance(data, bytes) else data.encode())
    root.mkdir(exist_ok=True)
    return root


def cfg(role, **app):
    return {"instance": "t", "app_config": {"app": app, "hosting": {"method": "docker"}},
            "homelabinfra_infra": INFRA}


def first_deploy(role, extra, target_files, want):
    root = target(role, target_files)
    key = "config_path" if role in ("home-assistant", "frigate") else "data_path"
    c = cfg(role, **{key: str(root)})
    c["app_config"]["app"]["port"] = 1
    m.must_pass([m.hook(role, "target-state"), m.show("migrate_target_has_data")], c | extra)
    got = m.facts()["migrate_target_has_data"]
    assert got is want, (role, target_files.keys(), got)
    if role == "frigate":
        media = target("fr-recordings", {"recordings/canary": "clip"})
        c["app_config"]["app"]["recordings_path"] = str(media)
        m.must_pass([m.hook(role, "target-state"), m.show("migrate_target_path_prefixes")], c | extra)
        assert m.facts()["migrate_target_path_prefixes"] == {"/media/frigate": str(media)}


def check_first_deploy():
    auth = lambda *users: json.dumps({"data": {"users": list(users)}})
    first = auth({"system_generated": True})
    first_deploy("home-assistant", {}, {".storage/auth": first}, False)
    first_deploy("home-assistant", {}, {}, False)
    first_deploy("home-assistant", {}, {".storage/auth": auth({"system_generated": True}, {"name": "Owner"})}, True)
    ab = sqlite_bytes("ab-empty", ["CREATE TABLE auth(password TEXT)", "CREATE TABLE files(id TEXT)"])
    first_deploy("actual-budget", {}, {"server-files/account.sqlite": ab}, False)
    ab = sqlite_bytes("ab-full", ["CREATE TABLE files(id TEXT)", "INSERT INTO files VALUES('b')"])
    first_deploy("actual-budget", {}, {"server-files/account.sqlite": ab}, True)
    first_deploy("actual-budget", {}, {"user-files/file-b.blob": "x"}, True)
    kk = sqlite_bytes("kk-empty", ["CREATE TABLE user(id TEXT)", "CREATE TABLE bookmarks(id TEXT)"])
    first_deploy("karakeep", {}, {"db.db": kk}, False)
    kk = sqlite_bytes("kk-full", ["CREATE TABLE user(id TEXT)", "CREATE TABLE bookmarks(id TEXT)",
                                  "INSERT INTO bookmarks VALUES('b')"])
    first_deploy("karakeep", {}, {"db.db": kk}, True)
    fr = sqlite_bytes("fr-empty", ["CREATE TABLE event(id TEXT)", "CREATE TABLE recordings(id TEXT)"])
    first_deploy("frigate", {}, {"frigate.db": fr}, False)
    fr = sqlite_bytes("fr-full", ["CREATE TABLE event(id TEXT)", "INSERT INTO event VALUES('e')"])
    first_deploy("frigate", {}, {"frigate.db": fr}, True)


def source_check(role, files, extra=None):
    src = WORK / f"source-{role}"
    m.shutil.rmtree(src, ignore_errors=True)
    for rel, data in files.items():
        (src / rel).parent.mkdir(parents=True, exist_ok=True)
        (src / rel).write_text(data)
    src.mkdir(exist_ok=True)
    c = {"instance": "t", "migrate_source_data_path": str(src), "migrate_excludes": []} | (extra or {})
    return c, [m.hook(role, "source-check"), m.show("migrate_excludes")]


# Needles are single words: ansible folds a long message at the terminal's width.
def check_source():
    c, t = source_check("home-assistant", {".storage/auth": "{}", "configuration.yaml": "a", "secrets.yaml": "b",
                                           "home-assistant_v2.db": "c"})
    m.must_pass(t, c)
    assert sorted(m.facts()["migrate_excludes"]) == ["configuration.yaml", "home-assistant_v2.db", "secrets.yaml"]
    c, t = source_check("home-assistant", {"configuration.yaml": "a"})
    m.must_fail(t, c, ["Home Assistant's"])
    c, t = source_check("frigate", {"frigate.db": "d", "config.yml": "rtsp://user:pw@cam", "model_cache/x": "y"})
    m.must_pass(t, c)
    assert sorted(m.facts()["migrate_excludes"]) == ["config.yml", "model_cache"]
    c, t = source_check("frigate", {"config.yml": "a"})
    m.must_fail(t, c, ["Frigate's"])
    c, t = source_check("karakeep", {"db.db": "d", "assets/a": "x"})
    m.must_pass(t, c)
    assert {"meili_data", "meilisearch"} <= set(m.facts()["migrate_excludes"])
    c, t = source_check("karakeep", {"assets/a": "x"})
    m.must_fail(t, c, ["Karakeep's"])
    c, t = source_check("actual-budget", {"server-files/account.sqlite": "x"})
    m.must_pass(t, c)
    c, t = source_check("actual-budget", {"other": "x"})
    m.must_fail(t, c, ["Actual"])


ENTRIES = {"data": {"entries": [
    {"domain": "vaultwarden_x", "data": {"host": "192.0.2.10", "port": 80, "url": "http://192.0.2.10:80/api"}},
    {"domain": "mqtt", "data": {"host": "192.0.2.20", "port": 1883}},
    {"domain": "hue", "data": {"host": "192.0.2.30", "port": 443}},
    {"domain": "rest", "data": {"resource": "https://user@192.0.2.11:9000/x", "other": "http://192.0.2.40/y"}},
]}}
ADDRESSES = {"192.0.2.10:80": "vw", "192.0.2.20": "mqtt", "192.0.2.11:9000": "vw"}


def ha_copy(addresses, automations=True):
    root = target("ha", {"configuration.yaml": "rendered\n", "secrets.yaml": "s: 1\n",
                         ".storage/auth": "old", "automations.yaml": "[]\n", ".storage/http": "target-http",
                         ".storage/core.config": json.dumps({"data": {"external_url": "https://target.invalid"}})})
    os.chmod(root / "secrets.yaml", 0o600)
    before = {n: sha(root / n) for n in ("configuration.yaml", "secrets.yaml")}
    files = {".storage/core.config_entries": json.dumps(ENTRIES), ".storage/auth": "new",
             ".storage/http": "source-http", ".storage/core.config": json.dumps({"data": {"external_url": "https://source.invalid", "internal_url": "http://source.invalid", "location_name": "Source home"}})}
    if automations:
        files["automations.yaml"] = "- alias: migration canary\n"
    archive = tar(files, "ha")
    c = cfg("home-assistant", config_path=str(root))
    c["app_config"]["migrate"] = {"addresses": addresses}
    return root, before, c | {"migrate_archive": str(archive)}


def check_home_assistant():
    root, before, c = ha_copy(ADDRESSES)
    m.reset()
    m.must_pass([m.hook("home-assistant", "target-check")], c)
    m.must_pass([m.hook("home-assistant", "copy")], c)
    assert (root / ".storage/auth").read_text() == "new"
    assert (root / ".storage/http").read_text() == "target-http"
    assert json.loads((root / ".storage/core.config").read_text())["data"] == {"external_url": "https://target.invalid", "location_name": "Source home"}
    assert (root / "automations.yaml").read_text() == "- alias: migration canary\n"
    assert any(p.name.startswith(".storage.replaced-") for p in root.iterdir())
    assert (root / ".storage").stat().st_uid == UID
    assert {n: sha(root / n) for n in before} == before  # rendered files untouched
    entries = json.loads((root / ".storage/core.config_entries").read_text())["data"]["entries"]
    assert entries[0]["data"] == {"host": "10.0.0.9", "port": 8080, "url": "http://10.0.0.9:8080/api"}, entries[0]
    assert entries[1]["data"] == {"host": "10.0.0.7", "port": 1883}, entries[1]  # no port on the instance
    assert entries[2]["data"] == {"host": "192.0.2.30", "port": 443}, entries[2]  # not moving
    assert entries[3]["data"] == {"resource": "https://user@10.0.0.9:8080/x",
                                  "other": "http://192.0.2.40/y"}, entries[3]
    assert any("compose" in x and "stop" in x for x in m.calls())
    # No mapping: .storage is placed as it came.
    root, before, c = ha_copy({}, automations=False)
    (root / ".storage/http").unlink()
    m.must_pass([m.hook("home-assistant", "copy")], c)
    assert json.loads((root / ".storage/core.config_entries").read_text()) == ENTRIES
    assert (root / "automations.yaml").read_text() == "[]\n"
    assert not (root / ".storage/http").exists()
    # An instance homelab-infra does not hold: refused before the source is stopped.
    root, before, c = ha_copy({"192.0.2.10": "ghost"})
    m.must_fail([m.hook("home-assistant", "target-check")], c, ["ghost"])


def check_actual():
    root = target("ab", {"server-files/account.sqlite": "old", ".homelab-infra-password-initialized": ""})
    archive = tar({"server-files/account.sqlite": "new", "user-files/file-b.blob": "b"}, "ab")
    c = cfg("actual-budget", data_path=str(root)) | {"migrate_archive": str(archive)}
    m.must_pass([m.hook("actual-budget", "copy")], c)
    assert (root / "server-files/account.sqlite").read_text() == "new"
    assert (root / "user-files/file-b.blob").is_file() and (root / "user-files").stat().st_uid == UID
    assert not (root / ".homelab-infra-password-initialized").exists()
    assert list(root.parent.glob(f"{root.name}.replaced-*"))


def check_karakeep():
    root = target("kk", {"db.db": "old", "assets/old": "x"})
    meili = target("kk-meili", {"indexes/i": "stale"})
    archive = tar({"db.db": "new", "assets/a/1": "x"}, "kk")
    c = cfg("karakeep", data_path=str(root)) | {"migrate_archive": str(archive)}
    c["app_config"]["app"]["data_path"] = str(root)
    m.must_pass([m.hook("karakeep", "copy")], c | {"karakeep_meilisearch_data_path": str(meili)})
    assert (root / "db.db").read_text() == "new" and not (root / "assets/old").exists()
    assert (root / "assets/a/1").is_file() and list(meili.iterdir()) == []
    marker = Path(str(root) + ".migrate-reindex")
    assert marker.exists()
    reindex = [{"ansible.builtin.include_role": {"name": "karakeep", "tasks_from": "migrate-reindex"}}]
    inputs = c | {"karakeep_data_path": str(root), "karakeep_native": False}
    docker = m.BIN / "docker"
    original = docker.read_text()
    try:
        docker.write_text("#!/bin/sh\nexit 1\n")
        m.must_fail(reindex, inputs, ["FAILED"])
        assert marker.exists(), "a failed submission must remain retryable"
    finally:
        docker.write_text(original)
    m.must_pass(reindex, inputs)
    assert not marker.exists()
    # A normal subsequent Deploy must not submit the same migration again.
    before = m.LOG.read_text()
    m.must_pass(reindex, inputs)
    assert m.LOG.read_text() == before


def check_frigate():
    db = sqlite_bytes("fr-src", [
        "CREATE TABLE recordings(id TEXT, path TEXT)", "CREATE TABLE previews(id TEXT, path TEXT)",
        "CREATE TABLE export(id TEXT, video_path TEXT, thumb_path TEXT)", "CREATE TABLE event(id TEXT)",
        "INSERT INTO recordings VALUES('r1','/media/frigate/recordings/2026-01-01/00/cam/00.00.mp4')",
        "INSERT INTO recordings VALUES('r2','/other/recordings/x.mp4')",
        "INSERT INTO previews VALUES('p','/media/frigate/clips/previews/p.mp4')",
        "INSERT INTO export VALUES('x','/media/frigate/exports/x.mp4','/media/frigate/clips/x.jpg')",
        "INSERT INTO event VALUES('e')"])
    root = target("fr", {"config.yml": "rendered\n", "frigate.db": "old", "frigate.db-wal": "stale"})
    before = sha(root / "config.yml")
    archive = tar({"frigate.db": db}, "fr")
    c = cfg("frigate", config_path=str(root)) | {"migrate_archive": str(archive),
                                                 "migrate_paths": {"/media/frigate": "/mnt/rec"}}
    m.must_pass([m.hook("frigate", "copy")], c)
    assert sha(root / "config.yml") == before
    assert not (root / "frigate.db-wal").exists() and (root / "frigate.db").stat().st_uid == UID
    con = sqlite3.connect(root / "frigate.db")
    rows = dict(con.execute("SELECT id, path FROM recordings"))
    assert rows == {"r1": "/mnt/rec/recordings/2026-01-01/00/cam/00.00.mp4", "r2": "/other/recordings/x.mp4"}, rows
    assert con.execute("SELECT path FROM previews").fetchone()[0] == "/mnt/rec/clips/previews/p.mp4"
    assert con.execute("SELECT video_path, thumb_path FROM export").fetchone() == ("/mnt/rec/exports/x.mp4", "/mnt/rec/clips/x.jpg")
    con.close()
    # No mapping: the database is placed as it came.
    root = target("fr2", {"config.yml": "rendered\n"})
    c = cfg("frigate", config_path=str(root)) | {"migrate_archive": str(archive)}
    m.must_pass([m.hook("frigate", "copy")], c)
    assert (root / "frigate.db").read_bytes() == db


def check_catalog():
    import yaml
    catalog = yaml.safe_load((repo / "catalog/applications.yml").read_text())["applications"]
    for app in ROLES:
        assert "migrate" in catalog[app]["extra"], app
        assert (repo / f"ansible/roles/{app}/tasks/migrate.yml").is_file(), app


def main():
    try:
        build()
        check_catalog()
        check_first_deploy()
        check_source()
        check_home_assistant()
        check_actual()
        check_karakeep()
        check_frigate()
    finally:
        m.shutil.rmtree(WORK, ignore_errors=True)
    print("migrate files: ok")


main()
