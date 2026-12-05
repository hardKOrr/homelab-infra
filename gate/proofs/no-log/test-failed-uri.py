#!/usr/bin/env python3
"""A real Authentik task reports a 404 and its body without printing the credential."""

from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread

sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents
                            if (p / "repo_root.py").is_file())))
from repo_root import ROOT  # noqa: E402


PLAY = """
- hosts: localhost
  connection: local
  gather_facts: false
  vars_files:
    - "{ansible}/inventory/group_vars/all.yml"
  vars:
    instance: masking-fixture
    app_config:
      app:
        port: 9000
      flows:
        - slug: unused
          designation: authentication
    _authentik_local_url: "{{ lookup('ansible.builtin.env', 'FIXTURE_ORIGIN') }}/wrong"
    _authentik_api_token: "{{ lookup('ansible.builtin.env', 'FIXTURE_TOKEN') }}"
  tasks:
    - name: Register the fixture credential
      ansible.builtin.include_tasks: "{ansible}/tasks/register-secret.yml"
      vars:
        register_secret_values: "{{ _authentik_api_token }}"
    - name: Run the Authentik flow tasks
      ansible.builtin.include_tasks: "{ansible}/roles/authentik/tasks/flows.yml"
"""


def main():
    ansible = ROOT / "ansible"
    token = secrets.token_urlsafe(32)

    class Fixture(BaseHTTPRequestHandler):
        def do_GET(self):
            authorization = self.headers.get("Authorization")
            expected = (self.path == "/wrong/api/v3/flows/instances/?page_size=1000"
                        and authorization == f"Bearer {token}")
            body = json.dumps({"diagnostic": "fixture route is missing",
                               "received": authorization}).encode()
            self.send_response(404 if expected else 400)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    with TemporaryDirectory() as tmp, HTTPServer(("127.0.0.1", 0), Fixture) as server:
        play = Path(tmp) / "failed-uri.yml"
        play.write_text(PLAY.replace("{ansible}", str(ansible)), encoding="utf-8")
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            command = os.environ.get("GATE_ANSIBLE_PLAYBOOK") or shutil.which("ansible-playbook")
            if not command:
                raise SystemExit("ansible-playbook is required")
            result = subprocess.run(
                [command, "-i", "localhost,", str(play)],
                cwd=ansible, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                env=os.environ | {"ANSIBLE_CONFIG": str(ansible / "ansible.cfg"),
                                  "ANSIBLE_NOCOLOR": "1",
                                  "FIXTURE_ORIGIN": f"http://127.0.0.1:{server.server_port}",
                                  "FIXTURE_TOKEN": token},
                timeout=45,
            )
        finally:
            server.shutdown()
            worker.join()

    assert token not in result.stdout, "the fixture credential reached the log"
    assert result.returncode == 2, "the Authentik URI task should fail"
    assert re.search(r"^\s*status: 404\s*$", result.stdout, re.MULTILINE), "missing HTTP status"
    assert "diagnostic: fixture route is missing" in result.stdout, "missing response body"
    assert re.search(r"""received: ['"]?Bearer \*\*\*""", result.stdout), "missing masked header in body"
    print("PASS: Authentik URI failure shows HTTP 404 and the response body with its credential masked")


if __name__ == "__main__":
    main()
