#!/usr/bin/env python3
"""Exercise the migrate hooks of Plex, Tautulli, Seerr, Maintainerr, Bazarr, SABnzbd and Slskd,
and the link audit of media wiring.

Checks: each hook's first-deploy check (an empty database is none, one row is data); the
refusal of a source lacking its database before anything is stopped; the copy unpacking the
source's files with the target's owner; Plex leaving out Cache, Codecs and Crash Reports
while keeping Preferences.xml; Plex rewriting each library root and media file path through
`migrate.paths` (longest prefix), and refusing a mapped root missing on the target;
SABnzbd's folder settings and Slskd's share and download directories rewritten and nothing
else; and Seerr, Maintainerr and Bazarr links at an unregistered host named with the
address they hold and left unchanged, while a registered or migrated_from host is not named.

Guards against: a target with data replaced silently, a library that still names the
source's paths, a Plex that must be claimed again, and a link to a host homelab-infra does
not know being rewritten or going unnoticed.

Reuses the stubs of test-migrate-database.py (docker and the vault are stubbed).
"""

import hashlib
import importlib.util
import json
import os
import shutil
import sqlite3
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import yaml

repo = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("migdb", repo / "gate/test-migrate-database.py")
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
WORK, COPY = m.WORK, m.COPY
UID, GID = os.getuid(), os.getgid()
APPS = ["plex", "tautulli", "jellyseerr", "maintainerr", "bazarr", "sabnzbd", "slskd"]
PLEX_DIR = "Library/Application Support/Plex Media Server"
PLEX_DB = "Plug-in Support/Databases/com.plexapp.plugins.library.db"


def build():
    m.build_bin()
    m.build_copy()
    for role in APPS:
        shutil.copytree(repo / f"ansible/roles/{role}", COPY / "roles" / role)


def make_db(path, statements):
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as db:
        for sql in statements:
            db.execute(sql)


def tar(files, name, **dbs):
    src = WORK / (name + "-src")
    for rel, text in files.items():
        (src / rel).parent.mkdir(parents=True, exist_ok=True)
        (src / rel).write_text(text)
    out = WORK / (name + ".tar.gz")
    subprocess.run(["tar", "-C", str(src), "-czf", str(out), "."], check=True)
    return out


def app_vars(role, **app):
    return {"instance": "t", "app_config": {"app": app, "hosting": {"method": "docker"}},
            f"{role}_native": False}


def check_catalog():
    catalog = yaml.safe_load((repo / "catalog/applications.yml").read_text())["applications"]
    for app in APPS:
        assert "migrate" in catalog[app]["extra"], app
        assert (repo / f"ansible/roles/{app}/tasks/migrate.yml").is_file()


# role, database below the data path, a statement creating one row of data, and the
# app-vars key holding the data path
DATA = {
    "tautulli": ("tautulli.db", ["CREATE TABLE session_history (id INTEGER)"], "INSERT INTO session_history VALUES (1)", "config_path"),
    "jellyseerr": ("db/db.sqlite3", ["CREATE TABLE media_request (id INTEGER)"], "INSERT INTO media_request VALUES (1)", "config_path"),
    "maintainerr": ("maintainerr.sqlite", ["CREATE TABLE collection (id INTEGER)"], "INSERT INTO collection VALUES (1)", "data_path"),
    "bazarr": ("db/bazarr.db", ["CREATE TABLE table_history (id INTEGER)"], "INSERT INTO table_history VALUES (1)", "config_path"),
    "sabnzbd": ("admin/history1.db", ["CREATE TABLE history (id INTEGER)"], "INSERT INTO history VALUES (1)", "config_path"),
    "slskd": ("data/transfers.db", ['CREATE TABLE "Transfers" (id INTEGER)'], 'INSERT INTO "Transfers" VALUES (1)', "config_path"),
}


def check_first_deploy():
    for role, (db, create, insert, key) in DATA.items():
        target = WORK / f"fd-{role}"
        extra = app_vars(role, **{key: str(target)})
        for expect in (False, True):
            # No database at all, then an empty one, then one row.
            shutil.rmtree(target, ignore_errors=True)
            if expect is not None:
                make_db(target / db, create)
            if expect:
                make_db(target / db, [insert])
            m.must_pass([m.hook(role, "target-state"), m.show("migrate_target_has_data")], extra)
            assert m.facts()["migrate_target_has_data"] is expect, (role, expect)
        shutil.rmtree(target)
        m.must_pass([m.hook(role, "target-state"), m.show("migrate_target_has_data")], extra)
        assert m.facts()["migrate_target_has_data"] is False, role

    # Plex: a library section, an item or a watch is data; the claimed first deploy has none.
    target = WORK / "fd-plex"
    shutil.rmtree(target, ignore_errors=True)
    state = target / PLEX_DIR
    create = ["CREATE TABLE library_sections (id INTEGER)", "CREATE TABLE metadata_items (id INTEGER)",
              "CREATE TABLE metadata_item_views (id INTEGER)"]
    make_db(state / PLEX_DB, create)
    extra = app_vars("plex", config_path=str(target))
    m.must_pass([m.hook("plex", "target-state"), m.show("migrate_target_has_data")], extra)
    assert m.facts()["migrate_target_has_data"] is False
    make_db(state / PLEX_DB, ["INSERT INTO metadata_item_views VALUES (1)"])
    m.must_pass([m.hook("plex", "target-state"), m.show("migrate_target_has_data")], extra)
    assert m.facts()["migrate_target_has_data"] is True


def check_slskd_bind_paths():
    # Lab #1283: /downloads is a container path, not a guest directory. Shares
    # have numbered container aliases rather than their host paths as well.
    extra = app_vars("slskd", config_path=str(WORK / "bind-config"),
                     download_path=str(WORK / "bind-downloads"),
                     shared_dirs=[str(WORK / "bind-music"), str(WORK / "bind-other")])
    for native in (False, True):
        extra["slskd_native"] = native
        m.must_pass([m.hook("slskd", "target-state"), m.show("migrate_target_path_prefixes")], extra)
        got = m.facts()["migrate_target_path_prefixes"]
        expected = {} if native else {"/app": str(WORK / "bind-config"),
            "/downloads": str(WORK / "bind-downloads"),
            "/shared/0": str(WORK / "bind-music"), "/shared/1": str(WORK / "bind-other")}
        assert got == expected, (native, got)


def check_source_refusal():
    src = WORK / "empty-src"
    src.mkdir()
    for role, needle in [("tautulli", "tautulli.db"), ("sabnzbd", "history1.db"), ("slskd", "transfers.db"),
                         ("bazarr", "bazarr.db"), ("maintainerr", "maintainerr.sqlite"),
                         ("jellyseerr", "settings.json"), ("plex", "Preferences.xml")]:
        m.must_fail([m.hook(role, "source-check")],
                    {"instance": "t", "migrate_source_data_path": str(src), "migrate_excludes": []},
                    [needle, "Nothing was stopped"])


def plex_source():
    src = WORK / "plex-src"
    shutil.rmtree(src, ignore_errors=True)
    (src / PLEX_DIR / "Cache").mkdir(parents=True)
    (src / PLEX_DIR / "Preferences.xml").write_text('<Preferences PlexOnlineToken="tok"/>')
    make_db(src / PLEX_DIR / PLEX_DB, [
        "CREATE TABLE section_locations (id INTEGER PRIMARY KEY, root_path TEXT)",
        "CREATE TABLE media_parts (id INTEGER PRIMARY KEY, file TEXT)",
        "CREATE TABLE metadata_item_views (id INTEGER)", "INSERT INTO metadata_item_views VALUES (1)",
        "INSERT INTO section_locations (root_path) VALUES ('/srv/tv'), ('/srv/tv2'), ('/srv/film'), ('/m/shows')",
        "INSERT INTO media_parts (file) VALUES ('/srv/tv/A/a.mkv'), ('/srv/tv2/B/b.mkv'), "
        "('/srv/film/f.mkv'), ('/elsewhere/x.mkv'), ('/m/shows/z.mkv')"])
    return src


def check_plex():
    src = plex_source()
    pre = {"instance": "t", "migrate_source_data_path": str(src), "migrate_excludes": []}
    # Lab #1283: mode=ro created WAL/SHM beside a stopped Plex source. Cover
    # both that stopped layout and committed roots still held in a live WAL.
    db_path = src / PLEX_DIR / PLEX_DB
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.close()
    def hashes():
        return {str(p.relative_to(src)): hashlib.sha256(p.read_bytes()).hexdigest()
                for p in src.rglob("*") if p.is_file()}
    for live_wal in (False, True):
        if live_wal:
            conn = sqlite3.connect(db_path)
            conn.execute("INSERT INTO section_locations (root_path) VALUES ('/wal-only')")
            conn.commit()
        before = hashes()
        m.must_pass([m.hook("plex", "source-check"), m.show("plex_migrate_root_paths", "migrate_excludes")], pre)
        got = m.facts()
        assert hashes() == before, "source-check changed the source database sidecars"
        if live_wal:
            assert "/wal-only" in got["plex_migrate_root_paths"], got
            conn.execute("DELETE FROM section_locations WHERE root_path = '/wal-only'")
            conn.commit()
            conn.close()
    got["plex_migrate_root_paths"].remove("/wal-only")
    assert got["plex_migrate_root_paths"] == ["/m/shows", "/srv/film", "/srv/tv", "/srv/tv2"], got
    excludes = got["migrate_excludes"]
    assert excludes == [f"{PLEX_DIR}/{d}" for d in ("Cache", "Codecs", "Crash Reports")], excludes
    assert not any("Preferences" in e for e in excludes)

    # The shared copy's tar command, with the excludes the hook set: the left-out directories
    # are gone from the archive and Preferences.xml, the databases and Metadata stay.
    (src / PLEX_DIR / "Codecs").mkdir()
    (src / PLEX_DIR / "Codecs/c.so").write_text("x")
    (src / PLEX_DIR / "Cache/c.bin").write_text("x")
    (src / PLEX_DIR / "Crash Reports").mkdir()
    (src / PLEX_DIR / "Metadata").mkdir()
    (src / PLEX_DIR / "Metadata/m.bundle").write_text("keep")
    archive = WORK / "plex.tar.gz"
    subprocess.run(["tar", "-C", str(src), "-czf", str(archive)]
                   + [f"--exclude=./{e}" for e in excludes] + ["."], check=True)
    listing = subprocess.run(["tar", "-tzf", str(archive)], check=True, text=True, capture_output=True).stdout
    assert "Preferences.xml" in listing and "Metadata/m.bundle" in listing and "com.plexapp.plugins.library.db" in listing
    assert "Cache" not in listing and "Codecs" not in listing and "Crash Reports" not in listing, listing

    # A mapped root that does not exist on the target is refused before anything stops.
    mapped = WORK / "mapped"
    (mapped / "tv").mkdir(parents=True)
    host = m.source_host_pre(plex_migrate_root_paths=["/srv/tv", "/srv/film"])
    paths = {"/srv/tv": str(mapped / "tv"), "/srv/film": str(mapped / "film")}
    m.must_fail([m.hook("plex", "target-check")], {"instance": "t", "migrate_paths": paths},
                [str(mapped / "film"), "Nothing was stopped"], pre=host)
    (mapped / "film").mkdir()
    m.must_pass([m.hook("plex", "target-check")], {"instance": "t", "migrate_paths": paths}, pre=host)

    # Copy: the target's own directory is set aside, the source's data unpacks with the
    # target's owner, and every stored library path follows the longest matching prefix.
    target = WORK / "plex-target"
    shutil.rmtree(target, ignore_errors=True)
    for old in WORK.glob("plex-target.replaced-*"):
        shutil.rmtree(old)
    (target / "old").mkdir(parents=True)
    # /m/shows is both a destination and a source: nothing may be moved twice.
    paths = {"/srv/tv": "/m/shows", "/srv/tv2": "/m/other", "/srv/film": "/m/films", "/m/shows": "/m/old"}
    m.reset()
    # Plex's SQLite stands in as a docker stub that runs the statements on the mounted directory.
    m.script("docker", f"""echo "$*" >> "{m.LOG}"
case "$1" in run) python3 -I -c '
import sqlite3, sys
args = sys.argv[1:]
host = args[args.index("-v") + 1].split(":")[0]
db = args[-1].replace("/config", host, 1)
sql = sys.stdin.read()
open("{WORK}/plex-sql.txt", "w").write(sql + "|" + " ".join(args))
sqlite3.connect(db).executescript(sql)' "$@" || exit 1 ;; esac
exit 0
""")
    m.must_pass([m.hook("plex", "copy")], app_vars("plex", config_path=str(target), puid=UID, pgid=GID, image="plex:test")
                | {"plex_project_dir": str(target), "migrate_archive": str(archive), "migrate_paths": paths})
    # The write ran through Plex's own SQLite binary in the pinned image, as the app's user.
    sent = (WORK / "plex-sql.txt").read_text()
    assert "--entrypoint /usr/lib/plexmediaserver/Plex SQLite" in sent and f"--user {UID}:{GID}" in sent, sent
    assert (target / PLEX_DIR / "Preferences.xml").read_text() == '<Preferences PlexOnlineToken="tok"/>'
    assert not (target / PLEX_DIR / "Cache").exists() and not (target / "old").exists()
    assert len(list(WORK.glob("plex-target.replaced-*"))) == 1
    assert (target / PLEX_DIR / "Preferences.xml").stat().st_uid == UID
    assert any("stop t" in c for c in m.calls()), m.calls()
    with sqlite3.connect(target / PLEX_DIR / PLEX_DB) as db:
        roots = sorted(r[0] for r in db.execute("SELECT root_path FROM section_locations"))
        files = sorted(r[0] for r in db.execute("SELECT file FROM media_parts"))
        views = db.execute("SELECT COUNT(*) FROM metadata_item_views").fetchone()[0]
    assert roots == ["/m/films", "/m/old", "/m/other", "/m/shows"], roots
    assert files == ["/elsewhere/x.mkv", "/m/films/f.mkv", "/m/old/z.mkv", "/m/other/B/b.mkv", "/m/shows/A/a.mkv"], files
    assert views == 1


def check_text_rewrites():
    ini = ("[misc]\r\ndownload_dir = /dl/inc\r\ncomplete_dir = /dl/done\r\nadmin_dir = admin\r\n"
           "api_key = abc\r\n[categories]\r\n[[movies]]\r\ndir = /dl/done/movies\r\n")
    yml = ("web:\n  port: 5030\ndirectories:\n  incomplete: /dl/inc   # keep\n  downloads: \"/dl/done\"\n"
           "shares:\n  directories:\n    - /mnt/music\n    - '[Alias]/mnt/music/x'\n    - '!/mnt/music/private'\n"
           "  filters:\n    - /mnt/music/ignore\n")
    for role, rel, text, files in [("sabnzbd", "sabnzbd.ini", ini, {"sabnzbd.ini": ini, "admin/history1.db": "x"}),
                                   ("slskd", "slskd.yml", yml, {"slskd.yml": yml, "data/transfers.db": "x"})]:
        target = WORK / f"{role}-target"
        shutil.rmtree(target, ignore_errors=True)
        target.mkdir()
        archive = tar(files, role)
        paths = {"/dl": "/new/dl", "/mnt/music": "/new/music"}
        m.must_pass([m.hook(role, "copy")], app_vars(role, config_path=str(target), puid=UID, pgid=GID)
                    | {f"{role}_project_dir": str(target), f"{role}_service": role,
                       "migrate_archive": str(archive), "migrate_paths": paths})
        out = (target / rel).read_bytes().decode()
        if role == "sabnzbd":
            assert out == ini.replace("/dl/", "/new/dl/"), out
            assert "admin_dir = admin" in out and "api_key = abc" in out
        else:
            assert "incomplete: /new/dl/inc   # keep" in out and 'downloads: "/new/dl/done"' in out, out
            assert "    - /new/music\n" in out and "    - '[Alias]/new/music/x'\n" in out, out
            assert "    - '!/new/music/private'\n" in out and "    - /mnt/music/ignore\n" in out, out
            assert "port: 5030" in out
    # No paths mapped: the files come across untouched.
    target = WORK / "sab-plain"
    target.mkdir(exist_ok=True)
    m.must_pass([m.hook("sabnzbd", "copy")], app_vars("sabnzbd", config_path=str(target), puid=UID, pgid=GID)
                | {"sabnzbd_project_dir": str(target), "sabnzbd_service": "sabnzbd",
                   "migrate_archive": str(WORK / "sabnzbd.tar.gz")})
    assert (target / "sabnzbd.ini").read_bytes().decode() == ini


def check_copy_other():
    for role in ["tautulli", "jellyseerr", "maintainerr", "bazarr"]:
        key = "data_path" if role == "maintainerr" else "config_path"
        target = WORK / f"cp-{role}"
        shutil.rmtree(target, ignore_errors=True)
        target.mkdir()
        archive = tar({"keep/me.txt": role}, f"cp-{role}")
        m.must_pass([m.hook(role, "copy")], app_vars(role, **{key: str(target), "puid": UID, "pgid": GID})
                    | {f"{role}_project_dir": str(target), "migrate_archive": str(archive)})
        assert (target / "keep/me.txt").read_text() == role
        assert (target / "keep/me.txt").stat().st_uid == UID


# ── Link audit ─────────────────────────────────────────────────────────────────────────
REGISTRY = {
    "plex": {"app": "plex", "host": "http://10.0.0.5:32400"},
    "sonarr": {"app": "sonarr", "host": "http://sonarr.lab:8989", "api_key": "k",
               "migrated_from": "http://10.9.9.9:8989"},
    "seerr": {"app": "jellyseerr", "host": "http://10.0.0.6:5055", "api_key": "k"},
    "maint": {"app": "maintainerr", "host": "http://10.0.0.7:6246"},
    "bazarr": {"app": "bazarr", "host": "http://10.0.0.8:6767", "api_key": "k"},
}
SETTINGS = {
    "/api/v1/settings/sonarr": [{"id": 0, "name": "old", "hostname": "10.1.1.1", "port": 8989},
                                {"id": 1, "name": "ok", "hostname": "sonarr.lab", "port": 8989},
                                {"id": 2, "name": "moved", "hostname": "10.9.9.9", "port": 8989}],
    "/api/v1/settings/radarr": [],
    "/api/v1/settings/plex": {"ip": "10.2.2.2", "port": 32400},
    "/api/settings/sonarr": [{"id": 1, "serverName": "m", "url": "http://10.3.3.3:8989"}],
    "/api/settings/radarr": [],
    "/api/settings": {"plex_hostname": "10.0.0.5", "plex_port": 32400},
    "/api/system/settings": {"general": {"use_sonarr": True, "use_radarr": False},
                             "sonarr": {"ip": "10.4.4.4", "port": 8989},
                             "radarr": {"ip": "10.5.5.5", "port": 7878}},
}


def check_audit():
    spec = importlib.util.spec_from_file_location("mc", repo / "ansible/library/media_connections.py")
    mc = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mc)
    wiring = yaml.safe_load((repo / "ansible/vars/media-wiring.yml").read_text())["media_wiring"]
    writes = []

    class Fake:
        def __init__(self, host, headers=None):
            self.headers = headers or {}

        def call(self, path, method="GET", body=None):
            if method != "GET":
                writes.append((method, path))
            if path in SETTINGS:
                return SETTINGS[path]
            raise mc.ConnectionError(f"GET {path}: HTTP 404")

    for name, expect in [("seerr", ["seerr sonarr old link", "10.1.1.1:8989", "seerr plex link", "10.2.2.2:32400"]),
                         ("maint", ["maint sonarr m link", "http://10.3.3.3:8989"])]:
        worker = mc.Reconciler(name, REGISTRY, wiring, {}, Fake)
        worker.audit()
        text = json.dumps(worker.results)
        for needle in expect:
            assert needle in text, (needle, text)
        assert all(r["state"] == "unregistered" and "left unchanged" in r["detail"] for r in worker.results)
        assert writes == [], writes
    # The registered host, the migrated_from host and Maintainerr's registered Plex are not named.
    seerr = mc.Reconciler("seerr", REGISTRY, wiring, {}, Fake)
    seerr.audit()
    assert len(seerr.results) == 2 and "ok" not in json.dumps(seerr.results) and "moved" not in json.dumps(seerr.results)
    maint = mc.Reconciler("maint", REGISTRY, wiring, {}, Fake)
    maint.audit()
    assert len(maint.results) == 1


def check_bazarr_audit():
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            body = json.dumps(SETTINGS["/api/system/settings"]).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            raise AssertionError("the audit must not write")

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        entry = {"app": "bazarr", "host": f"http://127.0.0.1:{server.server_port}", "api_key": "k"}
        m.must_pass([m.include("tasks/app-wiring/bazarr-arr.yml"),
                     m.include("tasks/app-wiring/bazarr-peer-audit.yml"), m.show("media_wire_results")],
                    {"mw_audit_name": "bazarr", "mw_audit": entry, "mw_servers": REGISTRY | {"bazarr": entry},
                     "media_registry": REGISTRY | {"bazarr": entry}, "mw_bazarr_name": "bazarr", "mw_bazarr": entry,
                     "mw_arr_name": "sonarr", "mw_arr": {"app": "sonarr", "host": "http://lab.example.invalid:8989", "api_key": "fixture"}})
    finally:
        server.shutdown()
    results = [r for r in m.facts()["media_wire_results"] if r["state"] == "unregistered"]
    # Radarr is not in use, so only Sonarr's link is named.
    assert [r["connection"] for r in results] == ["bazarr sonarr link"], results
    assert results[0]["state"] == "unregistered" and "holds 10.4.4.4:8989" in results[0]["detail"]


def check_sab_browser_hostname():
    state = {"host_whitelist": ["source.example.invalid", "operator.example.invalid"],
             "max_art_tries": 7}
    writes = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            query = parse_qs(urlsplit(self.path).query)
            assert query["apikey"] == ["fixture-key"]
            if query["mode"] == ["set_config"]:
                assert query["keyword"] == ["host_whitelist"]
                state["host_whitelist"] = query["value"][0].split(",")
                writes.append(True)
            body = json.dumps({"config": {"misc": state}}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        task = m.include("roles/sabnzbd/tasks/main/hostname.yml")
        m.must_pass([task, task], {"_sab_base": f"http://127.0.0.1:{server.server_port}",
                                 "_sab_effective_key": "fixture-key", "_sab_host_headers": {},
                                 "_sab_host_whitelist": ["target.example.invalid", "source.example.invalid"]})
        assert writes == [True], writes
        assert state == {"host_whitelist": ["source.example.invalid", "operator.example.invalid",
                                            "target.example.invalid"], "max_art_tries": 7}, state
    finally:
        server.shutdown()


def main():
    build()
    check_catalog()
    check_first_deploy()
    check_slskd_bind_paths()
    check_source_refusal()
    check_plex()
    check_text_rewrites()
    check_copy_other()
    check_audit()
    check_bazarr_audit()
    check_sab_browser_hostname()
    print("migrate-media: first-deploy checks, Plex exclusions and path rewrites, folder rewrites, link audit behave")


if __name__ == "__main__":
    main()
