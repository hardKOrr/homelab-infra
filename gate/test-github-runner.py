#!/usr/bin/env python3
"""Check GitHub Runner Deploy reconciliation and Remove App against a fake GitHub API.

Guards against: wrong runner counts or labels, duplicate registrations on a second Deploy,
removal of runners the instance does not own, a leaked token, and runners left on GitHub
after Remove App.
"""

import http.server
import json
import os
import re
import subprocess
import tempfile
import threading
from pathlib import Path

import yaml

repo = Path(__file__).resolve().parents[1]
ansible = Path.home() / ".venvs/homelab-ansible/bin/ansible-playbook"
role = repo / "ansible/roles/github-runner"
GITHUB_TOKEN = "github-token-secret"
REG_PREFIX = "registration-secret"


class Github(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, status, body=None):
        data = json.dumps(body or {}).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def route(self):
        state = self.server.state
        m = re.fullmatch(r"/repos/([^/]+/[^/]+)/actions/runners(/registration-token|/(\d+))?", self.path.split("?")[0])
        if not m:
            return None
        if self.headers.get("Authorization") != f"Bearer {GITHUB_TOKEN}" or m.group(1) in state["denied"]:
            self.reply(403, {"message": "denied"})
            return None
        return m

    def do_GET(self):
        m = self.route()
        if m:
            runners = self.server.state["runners"].setdefault(m.group(1), [])
            self.reply(200, {"total_count": len(runners), "runners": runners})

    def do_POST(self):
        m = self.route()
        if m and m.group(2) == "/registration-token":
            state = self.server.state
            state["tokens"].append(m.group(1))
            self.reply(201, {"token": f"{REG_PREFIX}-{len(state['tokens'])}"})

    def do_DELETE(self):
        m = self.route()
        if m:
            state = self.server.state
            runners = state["runners"].setdefault(m.group(1), [])
            state["deletes"].append((m.group(1), int(m.group(3))))
            runners[:] = [r for r in runners if r["id"] != int(m.group(3))]
            self.reply(204)


def make_stub_docker(directory, state_dir, github):
    """A docker stub that 'starts' a runner by registering it on the fake GitHub."""
    stub = directory / "docker"
    stub.write_text("#!/bin/sh\necho \"$2 $3\" >> " + str(directory / "docker.log") + "\n"
                    "if [ \"$1\" = rm ]; then\n"
                    "  if [ -f \"$0.running.$3\" ]; then echo \"$3\"; exit 0; fi\n"
                    "  echo \"Error: No such container: $3\" >&2; exit 1\nfi\nexit 0\n")
    stub.chmod(0o755)


def run(state, tasks, *, instance, repositories, state_dir, bindir, vault_token=GITHUB_TOKEN, port):
    with tempfile.TemporaryDirectory() as temp:
        playbook = Path(temp) / "play.yml"
        playbook.write_text(yaml.safe_dump([{
            "name": "GitHub runner test", "hosts": "localhost", "connection": "local",
            "gather_facts": False,
            "vars": {
                "instance": instance,
                "homelabinfra_no_log": True,
                "github_runner_state_dir": str(state_dir),
                "github_runner_uid": str(os.getuid()),
                "app_config": {"app": {
                    "api_url": f"http://127.0.0.1:{port}",
                    "repositories": repositories,
                }},
                "homelabinfra_vault": {"apps": {instance: {"github_token": vault_token} if vault_token else {}}},
            },
            "tasks": tasks,
        }]))
        result = subprocess.run(
            [str(ansible), "-i", "localhost,", "-c", "local", str(playbook)],
            cwd=repo / "ansible", text=True, capture_output=True, check=False,
            env=os.environ | {"ANSIBLE_NOCOLOR": "1", "ANSIBLE_CONFIG": str(repo / "ansible/ansible.cfg"),
                              "PATH": f"{bindir}:{os.environ['PATH']}"},
        )
    output = result.stdout + result.stderr
    assert GITHUB_TOKEN not in output, "GitHub token appeared in output"
    assert REG_PREFIX not in output, "registration token appeared in output"
    return result, output


DEPLOY = [{"ansible.builtin.include_tasks": str(role / "tasks" / name)} for name in
          ("desired.yml", "prune.yml", "registrations.yml")]
REMOVE = [{"ansible.builtin.include_tasks": str(role / "tasks/remove-unwire.yml")}]


def check():
    state = {"runners": {}, "denied": set(), "tokens": [], "deletes": []}
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Github)
    server.state = state
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    port = server.server_port
    try:
        with tempfile.TemporaryDirectory() as temp:
            temp = Path(temp)
            state_dir = temp / "runners"
            bindir = temp / "bin"
            bindir.mkdir()
            make_stub_docker(bindir, state_dir, None)
            kw = dict(instance="gh", state_dir=state_dir, bindir=bindir, port=port)

            def start_runners():
                """What each container does on start: register when it holds a token."""
                for d in sorted(state_dir.iterdir()):
                    token = d / ".registration-token"
                    if token.exists():
                        repo_name = (d / "repository").read_text().strip()
                        runners = state["runners"].setdefault(repo_name, [])
                        runners[:] = [r for r in runners if r["name"] != d.name]
                        runners.append({"id": 1000 + len(runners) + len(state["tokens"]) * 100,
                                        "name": d.name, "status": "online"})
                        (d / ".runner").write_text("{}")
                        token.unlink()

            # Runners other hosts own, on the same repository, must survive everything.
            foreign = [{"id": 1, "name": "prod-1", "status": "online"},
                       {"id": 2, "name": "gh2-app-1", "status": "online"},
                       {"id": 3, "name": "gh-other-1", "status": "online"}]
            state["runners"]["o/app"] = [dict(r) for r in foreign]
            state["runners"]["o/old"] = [dict(r) for r in foreign]

            repos = [{"repository": "o/app", "runners": 2, "labels": ["docker", "gpu"]},
                     {"repository": "o/old"}]
            result, out = run(state, DEPLOY, repositories=repos, **kw)
            assert result.returncode == 0, out
            start_runners()
            names = lambda r: sorted(x["name"] for x in state["runners"][r] if x["name"].startswith("gh-app")
                                     or x["name"] == "gh-old-1")
            assert names("o/app") == ["gh-app-1", "gh-app-2"], state["runners"]
            assert names("o/old") == ["gh-old-1"], state["runners"]
            assert state["tokens"] == ["o/app", "o/app", "o/old"], state["tokens"]
            ids = {r["name"]: r["id"] for r in state["runners"]["o/app"]}

            # A second Deploy with unchanged config registers nothing and changes nothing.
            result, out = run(state, DEPLOY, repositories=repos, **kw)
            assert result.returncode == 0, out
            assert "changed=0" in out, out
            assert len(state["tokens"]) == 3 and state["deletes"] == [], (state["tokens"], state["deletes"])
            assert {r["name"]: r["id"] for r in state["runners"]["o/app"]} == ids

            one = [{"repository": "o/app", "labels": ["docker", "gpu"]}]
            # Lower the count and drop a repository: surplus and unlisted runners go.
            result, out = run(state, DEPLOY, repositories=one, **kw)
            assert result.returncode == 0, out
            assert sorted(d for d in os.listdir(state_dir)) == ["gh-app-1"], os.listdir(state_dir)
            for r in ("o/app", "o/old"):
                assert [x for x in state["runners"][r] if x["name"].startswith("gh-") and x["name"] != "gh-app-1"
                        and x["name"] not in ("gh-other-1",)] == [], state["runners"][r]
            assert {x["name"] for x in state["runners"]["o/app"]} == {"prod-1", "gh2-app-1", "gh-other-1", "gh-app-1"}
            assert {x["name"] for x in state["runners"]["o/old"]} == {"prod-1", "gh2-app-1", "gh-other-1"}
            assert len(state["tokens"]) == 3

            # A runner GitHub lost is registered again; one it still holds is not.
            state["runners"]["o/app"][:] = [r for r in state["runners"]["o/app"] if r["name"] != "gh-app-1"]
            result, out = run(state, DEPLOY, repositories=one, **kw)
            assert result.returncode == 0, out
            assert state["tokens"][3:] == ["o/app"], state["tokens"]

            # Changing a runner's labels registers it again under the same name.
            before = len(state["tokens"])
            relabeled = [{"repository": "o/app", "labels": ["gpu"]}]
            result, out = run(state, DEPLOY, repositories=relabeled, **kw)
            assert result.returncode == 0, out
            assert state["tokens"][before:] == ["o/app"], state["tokens"]
            assert (state_dir / "gh-app-1/labels").read_text().strip() == "gh,gpu"
            start_runners()
            result, out = run(state, DEPLOY, repositories=relabeled, **kw)
            assert len(state["tokens"]) == before + 1 and "changed=0" in out, out

            # Labels: the instance name plus the repository's, nothing else, and no default labels.
            compose = (role / "templates/docker-compose.yml.j2").read_text()
            assert "RUNNER_LABELS" in compose
            entry = (role / "files/register-and-run.sh").read_text()
            assert "--no-default-labels" in entry and '--labels "$RUNNER_LABELS"' in entry
            labels = subprocess.run(
                [str(ansible), "-i", "localhost,", "-c", "local", "/dev/stdin"], input=yaml.safe_dump([{
                    "hosts": "localhost", "connection": "local", "gather_facts": False,
                    "vars": {"instance": "gh", "app_config": {"app": {"repositories": repos}},
                             "homelabinfra_vault": {"apps": {"gh": {"github_token": GITHUB_TOKEN}}}},
                    "tasks": [{"ansible.builtin.include_tasks": str(role / "tasks/desired.yml")},
                              {"ansible.builtin.debug": {"var": "github_runner_desired"}}],
                }]), text=True, capture_output=True, cwd=repo / "ansible",
                env=os.environ | {"ANSIBLE_NOCOLOR": "1", "ANSIBLE_CONFIG": str(repo / "ansible/ansible.cfg")},
            )
            desired_out = labels.stdout + labels.stderr
            assert desired_out.count('labels: gh,docker,gpu') == 2 and 'labels: gh\n' in desired_out, desired_out

            # A token GitHub refuses for a listed repository fails Deploy and names it.
            state["denied"].add("o/old")
            result, out = run(state, DEPLOY, repositories=repos, **kw)
            assert result.returncode != 0 and "o/old" in out, out
            state["denied"].clear()

            # No token in Vaultwarden fails before any GitHub call.
            calls = len(state["tokens"])
            result, out = run(state, DEPLOY, repositories=repos, vault_token="", **kw)
            assert result.returncode != 0 and "github_token" in out and len(state["tokens"]) == calls, out

            # Remove App deletes every runner of the instance, and only those.
            state["runners"]["o/app"].append({"id": 77, "name": "gh-app-2", "status": "online"})
            result, out = run(state, REMOVE, repositories=repos, **kw)
            assert result.returncode == 0, out
            for r in ("o/app", "o/old"):
                left = {x["name"] for x in state["runners"][r]}
                assert left == {"prod-1", "gh2-app-1", "gh-other-1"} | ({"o/old": set()}.get(r, set())), (r, left)
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


if __name__ == "__main__":
    check()
    print("github-runner: ok")
