#!/usr/bin/env python3
"""Servarr peer links after migration: the notification, import list and audit tasks.

Runs tasks/app-wiring/arr-notification.yml, arr-import-list.yml and arr-peer-audit.yml
against fake Servarr APIs. Checks: a notification pointing at the media server's
`migrated_from` is rewritten in place (same id, no second record) and a second run changes
nothing; a missing notification and import list are created; a record at a host no registry
entry holds is named with its address and left unchanged; a record at a registered or
migrated_from host is not named.
"""
import json
import os
import subprocess
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import yaml

repo = Path(__file__).resolve().parents[1]
ansible = Path.home() / ".venvs/homelab-ansible/bin/ansible-playbook"
WORK = Path(tempfile.mkdtemp(prefix="gate-servarr-links-"))


def field(name, value=None):
    return {"name": name, "value": value} if value is not None else {"name": name}


SCHEMAS = {
    "notification": [{"implementation": "MediaBrowser", "name": "", "fields": [
        field("host", ""), field("port", 8096), field("useSsl", False), field("apiKey", ""),
        field("updateLibrary", False)]}],
    "importlist": [{"implementation": "SonarrImport", "name": "", "fields": [
        field("baseUrl", ""), field("apiKey", ""), field("profileIds", [])]}],
}


def serve(state):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply(self, body, code=200):
            data = json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def parts(self):
            return self.path.split("/")[3:]

        def do_GET(self):
            parts = self.parts()
            if parts[-1] == "schema":
                return self.reply(SCHEMAS[parts[0]])
            self.reply(state.get(parts[0], []))

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            rows = state.setdefault(self.parts()[0], [])
            body["id"] = max([r["id"] for r in rows] + [0]) + 1
            rows.append(body)
            state.setdefault("writes", []).append(("POST", self.parts()[0]))
            self.reply(body)

        def do_PUT(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            category, ident = self.parts()
            state[category] = [body if str(r["id"]) == ident else r for r in state[category]]
            state.setdefault("writes", []).append(("PUT", category))
            self.reply(body)

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def run(tasks, registry):
    play = [{"hosts": "localhost", "gather_facts": False, "vars": {
        "media_wiring": yaml.safe_load((repo / "ansible/vars/media-wiring.yml").read_text())["media_wiring"],
        "homelabinfra_vault": {"media": {}}, "homelabinfra_no_log": False,
        "media_registry": registry}, "tasks": tasks + [
            {"ansible.builtin.copy": {"dest": str(WORK / "results.json"),
                                      "content": "{{ media_wire_results | default([]) | to_json }}"}}]}]
    path = WORK / "play.yml"
    path.write_text(yaml.safe_dump(play))
    env = os.environ | {"ANSIBLE_NOCOLOR": "1", "ANSIBLE_ROLES_PATH": str(repo / "ansible/roles"),
                        "ANSIBLE_ACTION_PLUGINS": str(repo / "ansible/action_plugins"),
                        "ANSIBLE_LIBRARY": str(repo / "ansible/library")}
    out = subprocess.run([str(ansible), "-i", "localhost,", "-c", "local", str(path)], env=env,
                         text=True, capture_output=True, stdin=subprocess.DEVNULL)
    assert out.returncode == 0, out.stdout + out.stderr
    return json.loads((WORK / "results.json").read_text())


def include(name, **vars_):
    return {"ansible.builtin.include_tasks": str(repo / "ansible/tasks/app-wiring" / name), "vars": vars_}


def main():
    sonarr = {
        "notification": [{"id": 7, "name": "Old Jellyfin", "implementation": "MediaBrowser",
                          "fields": [field("host", "oldjf.example.invalid"), field("port", 8096),
                                     field("useSsl", False), field("apiKey", "********")]}],
        "downloadclient": [
            {"id": 1, "name": "Stray", "fields": [field("host", "stray.example.invalid"),
                                                  field("port", 8080)]},
            {"id": 2, "name": "Lab", "fields": [field("host", "127.0.0.1"), field("port", 8080)]}],
        "indexer": [{"id": 3, "name": "Moved", "fields": [
            field("baseUrl", "http://oldjf.example.invalid:9696/")]}],
        "importlist": [], "rootfolder": [{"id": 1, "path": "/tv"}],
        "qualityprofile": [{"id": 1, "name": "Any"}],
    }
    other = {"qualityprofile": [{"id": 4, "name": "HD"}], "importlist": []}
    sa, sb = serve(sonarr), serve(other)
    arr = {"app": "sonarr", "host": f"http://127.0.0.1:{sa.server_port}", "api_key": "k",
           "media_server": "jf", "import_lists": ["sonarr2"]}
    registry = {"sonarr": arr,
                "sonarr2": {"app": "sonarr", "host": f"http://127.0.0.1:{sb.server_port}", "api_key": "k2"},
                "jf": {"app": "jellyfin", "host": "http://127.0.0.1:8096", "api_key": "jfkey",
                       "migrated_from": "http://oldjf.example.invalid:8096"}}
    note = include("arr-notification.yml", mw_arr_name="sonarr", mw_arr=arr, mw_servers=registry)
    lst = include("arr-import-list.yml", mw_arr_name="sonarr", mw_arr=arr, mw_list_name="sonarr2",
                  mw_list_peer=registry["sonarr2"])
    audit = include("arr-peer-audit.yml", mw_audit_name="sonarr", mw_audit=arr, mw_servers=registry)

    run([note, lst], registry)
    notes = sonarr["notification"]
    assert len(notes) == 1 and notes[0]["id"] == 7 and notes[0]["name"] == "jf", notes
    fields = {f["name"]: f["value"] for f in notes[0]["fields"]}
    assert fields["host"] == "127.0.0.1" and fields["port"] == 8096 and fields["apiKey"] == "jfkey", fields
    lists = sonarr["importlist"]
    assert len(lists) == 1 and lists[0]["name"] == "sonarr2", lists
    assert {f["name"]: f["value"] for f in lists[0]["fields"]}["baseUrl"] == registry["sonarr2"]["host"]
    assert lists[0]["rootFolderPath"] == "/tv" and lists[0]["qualityProfileId"] == 1, lists[0]
    assert {f["name"]: f["value"] for f in lists[0]["fields"]}["profileIds"] == [4]

    sonarr["writes"] = []
    states = [r["state"] for r in run([note, lst], registry)]
    assert states == ["confirmed", "confirmed"] and not sonarr["writes"], (states, sonarr["writes"])

    seeded = json.dumps(sonarr["downloadclient"])
    # Exercise the production include's lazy item-derived vars under its outer loop.
    live = yaml.safe_load((repo / "ansible/playbooks/stacks/wire-media-stack.yml").read_text())
    caller = next(t for play in live for t in play.get("tasks", [])
                  if t.get("name") == "Name the peer records at hosts no media registry entry holds")
    caller["ansible.builtin.include_tasks"] = str(repo / "ansible/tasks/app-wiring/arr-peer-audit.yml")
    caller["loop"] = [{"key": "sonarr", "value": arr}]
    results = run([caller], registry)
    named = {r["connection"]: r for r in results if r["state"] == "unregistered"}
    assert set(named) == {"Stray (downloadclient) in sonarr"}, named
    assert "stray.example.invalid:8080" in named["Stray (downloadclient) in sonarr"]["detail"]
    assert json.dumps(sonarr["downloadclient"]) == seeded
    # `Moved` holds the media server's migrated_from host, so it is registered.
    print("servarr links: notification and import list rewritten in place, strays reported unchanged")


if __name__ == "__main__":
    main()
