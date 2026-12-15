#!/usr/bin/env python3
"""Exercise Deemix's Lidarr settings and secret-safe login tasks locally.

Guards against: Deemix Lidarr settings or login tasks that leak or lose a secret.
"""

import http.server
import json
import os
import subprocess
import tempfile
import threading
from pathlib import Path

import yaml

import task_parts


ROOT = Path(__file__).resolve().parents[1]
ANSIBLE = Path.home() / ".venvs/homelab-ansible/bin/ansible-playbook"
DEPLOY = [t for f in ("main", "configure") for t in yaml.safe_load((ROOT / f"ansible/roles/deemix/tasks/{f}.yml").read_text())]
AUTHENTIK = task_parts.inline(ROOT / "ansible/tasks/providers/sso/authentik/wire.yml")


def task(name, tasks=DEPLOY):
    return next(item for item in tasks if item.get("name") == name)


class LoginAPI(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        self.server.request_body = json.loads(self.rfile.read(length))
        body = json.dumps(self.server.response_body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        pass


class AuthentikBindingAPI(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.server.binding_queries.append(self.path)
        body = json.dumps({"results": self.server.bindings}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        self.server.created_bindings.append(json.loads(self.rfile.read(length)))
        body = json.dumps({"pk": "fixture-binding"}).encode()
        self.send_response(201)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        pass


def run_playbook(path):
    return subprocess.run(
        [str(ANSIBLE), "-i", "localhost,", "-c", "local", str(path)],
        text=True,
        capture_output=True,
        check=False,
    )


def check_settings_reconcile():
    names = [
        "Check the Deemix settings file",
        "Require Deemix to have created its settings file",
        "Read the current Deemix settings",
        "Parse the current Deemix settings",
        "Require Deemix settings to be a JSON object",
        "Enable the folder structure required by Lidarr",
        "Apply the Lidarr-compatible Deemix setting",
    ]
    tasks = [task(name) for name in names]
    assert tasks[2].get("no_log") and tasks[3].get("no_log")
    setting = tasks[5]
    assert setting.get("no_log")
    assert "createSingleFolder" in setting["ansible.builtin.copy"]["content"]
    assert "combine" in setting["ansible.builtin.copy"]["content"]
    assert "createSingleFolder" in setting["when"]

    with tempfile.TemporaryDirectory(prefix="deemix-deploy-") as directory:
        root = Path(directory)
        config = root / "config.json"
        config.write_text(json.dumps({
            "createSingleFolder": False,
            "tracknameTemplate": "keep-custom-template",
            "downloadLocation": "/downloads",
        }))
        plays = [{
            "hosts": "localhost",
            "gather_facts": False,
            "vars": {
                "app_config": {"app": {
                    "config_path": str(root),
                    "puid": os.getuid(),
                    "pgid": os.getgid(),
                }},
            },
            "tasks": tasks + tasks,
            "handlers": [{"name": "Apply Deemix settings", "ansible.builtin.debug": {
                "msg": "restart requested",
            }}],
        }]
        playbook = root / "settings.yml"
        playbook.write_text(yaml.safe_dump(plays))
        result = run_playbook(playbook)
        assert result.returncode == 0, result.stdout + result.stderr
        saved = json.loads(config.read_text())
        assert saved["createSingleFolder"] is True
        assert saved["tracknameTemplate"] == "keep-custom-template"
        assert saved["downloadLocation"] == "/downloads"
        assert result.stdout.count("RUNNING HANDLER [Apply Deemix settings]") == 1


def check_login_api():
    login = task("Sign in to Deezer with the stored ARL")
    require_login = task("Require Deemix to authenticate the stored ARL")
    assert login.get("no_log") == "{{ homelabinfra_no_log | default(true) }}"
    assert require_login.get("no_log") is not True
    assert login["ansible.builtin.uri"]["method"] == "POST"
    assert "/api/loginArl" in login["ansible.builtin.uri"]["url"]
    assert "_dmx_arl" in login["ansible.builtin.uri"]["body"]["arl"]

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), LoginAPI)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        secret = "fixture-arl-never-print"
        for response, expected_rc in [
            ({"status": 1, "user": {"username": "fixture"}}, 0),
            ({"status": 0}, 2),
        ]:
            server.response_body = response
            server.request_body = None
            with tempfile.TemporaryDirectory(prefix="deemix-login-") as directory:
                root = Path(directory)
                plays = [{
                    "hosts": "localhost",
                    "gather_facts": False,
                    "vars": {
                        "_dmx_base": f"http://127.0.0.1:{server.server_port}",
                        "_dmx_arl": secret,
                    },
                    "tasks": [login, require_login, task("Report that Deemix signed in to Deezer")],
                }]
                playbook = root / "login.yml"
                playbook.write_text(yaml.safe_dump(plays))
                result = run_playbook(playbook)
                assert result.returncode == expected_rc, result.stdout + result.stderr
                assert server.request_body == {"arl": secret}
                assert secret not in result.stdout + result.stderr
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def check_admin_binding_scope():
    # Only the SSO admin user is granted Deemix's route: deploy.yml turns
    # routing.auth_admin_only into wiring_auth_users, and only Deemix sets it.
    deploy = yaml.safe_load((ROOT / "ansible/playbooks/apps/deploy.yml").read_text())
    wire_vars = next(p for p in deploy if p["name"].endswith("| Record and wire"))["vars"]
    assert "sso.admin_user" in wire_vars["wiring_auth_users"]
    assert "routing.auth_admin_only" in wire_vars["wiring_auth_users"]
    occurrences = []
    for path in sorted((ROOT / "ansible/vars/app-defaults").glob("*.yml")):
        doc = yaml.safe_load(path.read_text()) or {}
        for defaults in doc.values():
            if ((defaults or {}).get("routing") or {}).get("auth_admin_only"):
                occurrences.append(path.name)
    assert occurrences == ["deemix.yml"], occurrences

    text = str(AUTHENTIK)
    assert "policy_engine_mode" in text and "'any'" in text
    assert "core/users/?username=" in text
    assert "'user': _ak_auth_user_pk_by_name[item]" in text
    assert "core/groups/" not in text[text.index("Find configured access users"):]
    find_bindings = task("Wire Authentik | Find existing application bindings", tasks=AUTHENTIK[0]["block"])
    bind_users = task("Wire Authentik | Bind configured users to the application", tasks=AUTHENTIK[0]["block"])
    assert "&user=" not in find_bindings["ansible.builtin.uri"]["url"]
    assert "selectattr('user', 'equalto'" in bind_users["when"][1]


def check_admin_binding_reconcile():
    find_bindings = task("Wire Authentik | Find existing application bindings", tasks=AUTHENTIK[0]["block"])
    bind_users = task("Wire Authentik | Bind configured users to the application", tasks=AUTHENTIK[0]["block"])
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), AuthentikBindingAPI)
    server.bindings = []
    server.binding_queries = []
    server.created_bindings = []
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        for bindings, expected_creates in [
            ([{"pk": "group", "user": None, "group": 42, "enabled": True}], 1),
            ([
                {"pk": "group", "user": None, "group": 42, "enabled": True},
                {"pk": "direct", "user": 77, "group": None, "enabled": True},
            ], 0),
        ]:
            server.bindings = bindings
            server.binding_queries = []
            server.created_bindings = []
            with tempfile.TemporaryDirectory(prefix="authentik-binding-") as directory:
                root = Path(directory)
                plays = [{
                    "hosts": "localhost",
                    "gather_facts": False,
                    "vars": {
                        "_ak_api": f"http://127.0.0.1:{server.server_port}/api/v3",
                        "_ak_headers": {"Authorization": "Bearer fixture-token-never-print"},
                        "_ak_app_final": {"json": {"pk": 123}},
                        "_ak_auth_usernames": ["fixture-admin"],
                        "_ak_auth_user_pk_by_name": {"fixture-admin": 77},
                    },
                    "tasks": [find_bindings, bind_users],
                }]
                playbook = root / "bindings.yml"
                playbook.write_text(yaml.safe_dump(plays))
                result = run_playbook(playbook)
                assert result.returncode == 0, result.stdout + result.stderr
                assert "fixture-token-never-print" not in result.stdout + result.stderr
                assert server.binding_queries == ["/api/v3/policies/bindings/?target=123&page_size=1000"]
                assert len(server.created_bindings) == expected_creates
                if expected_creates:
                    assert server.created_bindings[0]["user"] == 77
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


check_settings_reconcile()
check_login_api()
check_admin_binding_scope()
check_admin_binding_reconcile()
