#!/usr/bin/env python3
"""Guard Mautic's native method: pins, rendered services and shared-operation inputs.

Guards against: Mautic's native method drifting to unpinned releases or wrong rendered services.
"""

import subprocess
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import yaml

from restore_swap_inputs import swap_inputs

repo = Path(__file__).resolve().parents[1]
ansible = Path.home() / ".venvs/homelab-ansible/bin/ansible-playbook"
role = repo / "ansible/roles/mautic"
defaults = yaml.safe_load((repo / "ansible/vars/app-defaults/mautic.yml").read_text())["mautic_defaults"]

# One exact release for both methods, and a verified package.
app = defaults["app"]
assert app["image"].startswith(f"docker.io/mautic/mautic:{app['native_version']}-")
assert len(app["native_sha256"]) == 64
native = (role / "tasks/native.yml").read_text() + (role / "tasks/native-services.yml").read_text()
assert "native_sha256" in native and "releases/download/" in native


class HTTPSRedirect(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(301)
        self.send_header("Location", "https://127.0.0.1:1/")
        self.end_headers()

    def log_message(self, *_args):
        pass


with tempfile.TemporaryDirectory() as directory:
    root = Path(directory)
    # The shared task resolves the proxy's source addresses the Apache site trusts.
    render = [{"ansible.builtin.include_tasks": str(repo / "ansible/tasks/wiring/proxy-sources.yml")}]
    for src, dest in [("mautic-apache.conf.j2", "site"), ("mautic-worker.service.j2", "worker"),
                      ("mautic-cron.service.j2", "cron"), ("mautic-cron.sh.j2", "cron.sh")]:
        render.append({"ansible.builtin.template": {"src": str(role / "templates" / src), "dest": str(root / dest)}})
    # Exercise the real health probe: native Mautic redirects HTTP to Caddy's HTTPS,
    # which is deliberately unavailable on the guest's loopback interface.
    server = HTTPServer(("127.0.0.1", 0), HTTPSRedirect)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    health = next(task["ansible.builtin.uri"]
                  for task in yaml.safe_load((role / "tasks/native-services.yml").read_text())
                  if task.get("name", "").endswith("Wait for health endpoint"))
    render.append({"ansible.builtin.uri": dict(health, url=f"http://127.0.0.1:{server.server_port}/")})
    playbook = root / "render.yml"
    playbook.write_text(yaml.safe_dump([{
        "hosts": "localhost", "gather_facts": False,
        "vars": {"ansible_managed": "generated", "instance": "mautic", "mautic_native_root": "/var/www/mautic",
                 # Caddy on Kubernetes: its address is not where its requests come from.
                 "homelabinfra_infra": {"reverse_proxy": {"host": "http://192.0.2.10",
                                                          "source_addresses": ["192.0.2.21", "192.0.2.22"]}},
                 "app_config": {"app": {"port": app["port"]}}},
        "tasks": render}]))
    result = subprocess.run([str(ansible), "-i", "localhost,", "-c", "local", str(playbook)],
                            text=True, capture_output=True, check=False)
    server.shutdown()
    server.server_close()
    assert result.returncode == 0, result.stdout + result.stderr
    site, worker, cron, script = [(root / name).read_text() for name in ("site", "worker", "cron", "cron.sh")]
assert f"<VirtualHost *:{app['port']}>" in site and "DocumentRoot /var/www/mautic" in site
assert "AllowOverride All" in site and "FollowSymLinks" in site
assert "SetEnvIfExpr" in site and "%{REMOTE_ADDR} in { '192.0.2.21', '192.0.2.22' }" in site
assert "req('X-Forwarded-Proto') == 'https'" in site and "HTTPS=on" in site
assert "messenger:consume email hit failed" in worker and "User=www-data" in worker
assert "ExecStart=/usr/local/bin/mautic-cron" in cron
assert "mautic:segments:update" in script and "mautic:campaigns:trigger" in script
assert script.startswith("#!/bin/sh")

# Backup and restore go through the shared operations with the method's runtime, and the
# cron and worker run apart from the web process.
services = yaml.safe_load((role / "defaults/main.yml").read_text())["mautic_native_services"]
assert services == ["mautic-cron", "mautic-worker", "apache2"]
handlers = yaml.safe_load((role / "handlers/main.yml").read_text())
native_handlers = [h for h in handlers if h.get("listen") == "Restart mautic"]
assert [h.get("ansible.builtin.systemd", {}).get("state") for h in native_handlers] == ["stopped", None, None]
assert native_handlers[2]["ansible.builtin.include_tasks"].endswith("tasks/apps/restart.yml")
assert native_handlers[2]["vars"]["restart_services"] == "{{ mautic_native_services | reverse | list }}"
assert native_handlers[0]["loop"] == "{{ mautic_native_services }}"
backup = yaml.safe_load((role / "tasks/backup.yml").read_text())
upload = next(t for block in backup for t in ([block] + block.get("block", []))
              if "pbs-client-backup.yml" in str(t.get("ansible.builtin.include_tasks", "")))
assert "app_config.hosting.method" in upload["vars"]["pbs_client_runtime"]
swap = swap_inputs("mautic", "restore-guest.yml")
assert "app_config.hosting.method" in swap["recovery_swap_runtime"]
dispatch = (role / "tasks/restore.yml").read_text()
assert "restore-guest.yml" in dispatch and "'native'" in dispatch

print("Mautic native renders its services and uses the shared backup and restore")
