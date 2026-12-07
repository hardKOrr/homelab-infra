#!/usr/bin/env python3
"""Caddy's Kubernetes method renders its Service and workload, and routes backup, restore
and the playbook through the shared Kubernetes operations.

Guards against: a Caddy Kubernetes workload that bypasses the shared Kubernetes backup, restore or playbook operations.
"""
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
import re
import subprocess
import sys
import tempfile
from threading import Thread
from pathlib import Path

import yaml

import task_parts
from ansible.parsing.dataloader import DataLoader
from ansible.plugins.loader import init_plugin_loader
from ansible.template import Templar

ROOT = Path(__file__).resolve().parents[1]
os.environ["ANSIBLE_CONFIG"] = str(ROOT / "ansible/ansible.cfg")
init_plugin_loader()
ROLE = "ansible/roles/caddy"


def read(path):
    return (ROOT / path).read_text(encoding="utf-8")


def render(name, **extra):
    variables = {"instance": "caddy", "app_config": defaults,
                 "caddy_admin_listener": "127.0.0.1:2019",
                 "caddy_admin_client_image": "python:3.12-alpine",
                 "_caddy_modules_wanted": [], "_caddy_image_tag": "abc123", **extra}
    text = read(f"{ROLE}/templates/{name}")
    variables["ansible_search_path"] = [str(ROOT / ROLE)]
    return list(yaml.safe_load_all(Templar(loader=DataLoader(), variables=variables).template(text)))


defaults = yaml.safe_load(read("ansible/vars/app-defaults/caddy.yml"))["caddy_defaults"]
tls = yaml.safe_load(read(f"{ROLE}/tasks/main/tls.yml"))
dns_facts = next(t for t in tls if "ansible.builtin.setup" in t)
assert dns_facts["when"] == "caddy_kubernetes | bool"
assert "dns" in dns_facts["ansible.builtin.setup"]["gather_subset"]
assert tls.index(dns_facts) < next(i for i, t in enumerate(tls) if t.get("name") == "Collect DNS-challenge resolver defaults")
certificates = yaml.safe_load(read(f"{ROLE}/tasks/certificate-files.yml"))
pod_certificates = next(t for t in certificates if "ansible.builtin.command" in t)
assert pod_certificates["when"] == "caddy_kubernetes | bool"
assert pod_certificates["delegate_to"] == "{{ k8s_api_host }}"
assert "/data/caddy/certificates" in pod_certificates["ansible.builtin.command"]["argv"]
assert "stdout | length > 0" in pod_certificates["until"]
routes = read(f"{ROLE}/tasks/main/routes.yml")
assert routes.count("ansible.builtin.include_tasks: ../certificate-files.yml") == 2
assert defaults["hosting"]["method"] == "native"
assert defaults["app"]["storage"] > 0 and defaults["backup"]["enabled"] is True

# Only the edge listeners are published, with the client IP kept.
service = render("service.yaml.j2")[0]
assert service["spec"]["type"] == "LoadBalancer" and service["spec"]["externalTrafficPolicy"] == "Local"
assert [p["port"] for p in service["spec"]["ports"]] == [80, 443]
assert "annotations" not in service["metadata"]
pinned = render("service.yaml.j2", app_config={**defaults, "app": {**defaults["app"], "address": "192.0.2.50"}})[0]
assert pinned["metadata"]["annotations"]["metallb.io/loadBalancerIPs"] == "192.0.2.50"


def workload(modules, **variables):
    docs = {}
    for doc in render("manifest.yaml.j2", _caddy_modules_wanted=modules, **variables):
        docs.setdefault(doc["kind"], []).append(doc)
    return docs


plain = workload([])
assert {p["metadata"]["name"] for p in plain["PersistentVolumeClaim"]} == {"caddy-data", "caddy-config"}
for pvc in plain["PersistentVolumeClaim"]:
    assert "storageClassName" not in pvc["spec"]  # the cluster's default StorageClass
pod = plain["Deployment"][0]["spec"]["template"]["spec"]
assert pod["containers"][0]["image"] == defaults["app"]["image"]
caddy = pod["containers"][0]
assert caddy["command"] == ["caddy", "run", "--config", "/etc/caddy/caddy.json", "--resume"]
assert [port["containerPort"] for port in caddy["ports"]] == [80, 443]
assert all(caddy[probe]["tcpSocket"]["port"] == "http"
           for probe in ("startupProbe", "readinessProbe", "livenessProbe"))
assert "ports" not in pod["containers"][1]
assert "hostNetwork" not in pod
assert pod["automountServiceAccountToken"] is False

# The same migration used on guests runs before Kubernetes resumes an old backup.
nondefault = workload([], app_config={**defaults, "app": {**defaults["app"], "http_port": 8080}})
nondefault_pod = nondefault["Deployment"][0]["spec"]["template"]["spec"]
assert nondefault_pod["containers"][0]["ports"][0] == {"name": "http", "containerPort": 8080}
normalize = nondefault_pod["initContainers"][0]
script, path, listener, option, base_path = normalize["args"]
assert path == "/config/caddy/autosave.json"
assert listener == "127.0.0.1:2019"
assert option == "--edge-config" and base_path == "/etc/caddy/caddy.json"
assert {"name": "caddy-json", "mountPath": "/etc/caddy", "readOnly": True} in normalize["volumeMounts"]
with tempfile.TemporaryDirectory() as directory:
    autosave = Path(directory) / "autosave.json"
    base = Path(directory) / "base.json"
    base_srv0 = {"listen": [":443", ":8080"], "routes": []}
    base_tls = {"automation": {"policies": [{"issuers": [{"module": "internal"}]}]}}
    base.write_text(json.dumps({"apps": {"http": {"servers": {"srv0": base_srv0}}, "tls": base_tls}}))
    srv0 = {"listen": [":443", ":80"], "routes": [{"@id": "keep"}]}
    apps = {"http": {"servers": {"srv0": srv0}},
            "tls": {"certificates": {"automate": ["*.example.test"]}}}
    autosave.write_text(json.dumps({"admin": {"listen": ":2019", "origins": ["old"]},
                                    "apps": apps}))
    command = [sys.executable, "-c", script, str(autosave), listener]
    resume = [*command, option, str(base)]
    assert subprocess.check_output([*resume, "--check"], text=True).strip() == "changed"
    assert json.loads(autosave.read_text())["admin"]["listen"] == ":2019"
    assert json.loads(autosave.read_text())["apps"]["http"]["servers"]["srv0"]["listen"] == [":443", ":80"]
    assert subprocess.check_output(resume, text=True).strip() == "changed"
    srv0["listen"] = [":443", ":8080"]
    assert json.loads(autosave.read_text()) == {"admin": {"listen": listener}, "apps": apps}
    assert subprocess.check_output(resume, text=True).strip() == "unchanged"

    # A partial autosave must still start on the desired edge ports before rollout.
    saved_tls = {"automation": {"policies": []}, "certificates": {"automate": ["app.example.test"]}}
    other = {"listen": [":8081"], "routes": [{"@id": "keep_other"}]}
    for saved_apps, expected_apps in (
        ({}, {"http": {"servers": {"srv0": base_srv0}}, "tls": base_tls}),
        ({"tls": saved_tls}, {"http": {"servers": {"srv0": base_srv0}}, "tls": saved_tls}),
        ({"http": {"servers": {"other": other}}, "tls": saved_tls},
         {"http": {"servers": {"other": other, "srv0": base_srv0}}, "tls": saved_tls}),
    ):
        saved = {"admin": {"listen": listener}, "apps": saved_apps}
        autosave.write_text(json.dumps(saved))
        assert subprocess.check_output([*resume, "--check"], text=True).strip() == "changed"
        assert json.loads(autosave.read_text()) == saved
        assert subprocess.check_output(resume, text=True).strip() == "changed"
        assert json.loads(autosave.read_text()) == {**saved, "apps": expected_apps}
        assert subprocess.check_output(resume, text=True).strip() == "unchanged"

    # The base seed is already present after an interrupted first native Deploy.
    seed = Path(directory) / "caddy.json"
    desired = {"admin": {"listen": listener},
               "apps": {"http": {"servers": {"srv0": {"listen": [":443", ":80"], "routes": []}}}}}
    seed.write_text(json.dumps(desired))
    stock = {"apps": {"http": {"servers": {"srv0": {"listen": [":80"], "routes": [{
        "handle": [{"handler": "vars", "root": "/usr/share/caddy"},
                   {"handler": "file_server", "hide": ["/etc/caddy/Caddyfile"]}],
    }]}}}}}
    autosave.write_text(json.dumps(stock))
    native = [*command, "--seed", str(seed)]
    assert subprocess.check_output([*native, "--check"], text=True).strip() == "changed"
    assert json.loads(autosave.read_text()) == stock
    assert subprocess.check_output(native, text=True).strip() == "changed"
    assert json.loads(autosave.read_text()) == desired
    assert subprocess.check_output(native, text=True).strip() == "unchanged"

    # Even a config derived from the package can contain real routes without an admin key.
    stock["apps"]["http"]["servers"]["srv0"]["routes"].append({"@id": "keep"})
    autosave.write_text(json.dumps(stock))
    assert subprocess.check_output(native, text=True).strip() == "changed"
    assert json.loads(autosave.read_text()) == {**stock, "admin": {"listen": listener}}

compose = render("docker-compose.yml.j2", caddy_config_file="/opt/caddy/caddy.json",
                 caddy_data_dir="/opt/caddy/data", caddy_config_dir="/opt/caddy/config")[0]
assert "ports" not in compose["services"]["caddy"]
mounts = {m["mountPath"] for m in pod["containers"][0]["volumeMounts"]}
assert mounts == {"/etc/caddy", "/data", "/config"}

custom = workload(["github.com/caddy-dns/cloudflare"])
assert {p["metadata"]["name"] for p in custom["PersistentVolumeClaim"]} == {"caddy-data", "caddy-config", "caddy-bin"}
pod = custom["Deployment"][0]["spec"]["template"]["spec"]
build = pod["initContainers"][1]
assert build["image"] == defaults["app"]["image"] + "-builder"
assert "--with github.com/caddy-dns/cloudflare" in build["args"][0]
assert pod["containers"][0]["command"][:2] == ["/bin-cache/caddy-abc123", "run"]

# The role drives the shared operations with its own inputs and keeps no copy of them.
tasks = yaml.safe_load(read(f"{ROLE}/tasks/main/kubernetes.yml"))
backup = next(t for t in tasks if "recovery-backup.yml" in t.get("ansible.builtin.include_tasks", ""))
assert backup["vars"]["k8s_recovery"]["archives"] == [
    {"name": "data", "claim": "{{ instance }}-data"}, {"name": "config", "claim": "{{ instance }}-config"}]
assert any("apply-manifest.yml" in t.get("ansible.builtin.include_tasks", "") for t in tasks)
config = read(f"{ROLE}/tasks/main/config.yml")
assert "apply-manifest.yml" in config and "sync-secret.yml" in config and "caddy_kubernetes" in config
restore = yaml.safe_load(read(f"{ROLE}/tasks/restore-kubernetes.yml"))
shared = next(t for t in restore if "recovery-restore.yml" in t.get("ansible.builtin.include_tasks", ""))
assert [a["claim"] for a in shared["vars"]["k8s_recovery"]["archives"]] == [
    "{{ restore_target }}-data", "{{ restore_target }}-config"]
assert shared["vars"]["k8s_recovery"]["stop"] == ["{{ restore_target }}"]
assert shared["vars"]["k8s_recovery"]["preflight_tasks"].endswith("/restore-preflight.yml")
restore_tasks = task_parts.load(ROOT / "ansible/tasks/kubernetes/recovery-restore.yml")
restore_names = [task.get("name", "") for task in restore_tasks]
restore_preflight_name = "k8s restore | Check app-specific restore prerequisites"
restore_preflight = restore_tasks[restore_names.index(restore_preflight_name)]
assert (restore_names.index("k8s restore | Require a deployed target")
        < restore_names.index(restore_preflight_name)
        < restore_names.index("k8s restore | Resolve the lab's PBS target"))

assert "restore-kubernetes.yml" in read(f"{ROLE}/tasks/restore.yml")

# The playbook keeps native and Docker on their guests and sends Kubernetes through the role.
play = yaml.safe_load(read("ansible/playbooks/apps/caddy.yml"))
kube = next(t for t in play[0]["tasks"] if t.get("name") == "Deploy Caddy on Kubernetes")
assert kube["ansible.builtin.include_role"]["name"] == "caddy"
assert "kubernetes" in kube["when"]
guest_deploy = next(t for t in play[1]["tasks"] if t.get("name") == "Deploy Caddy")
assert "'native', 'docker'" in guest_deploy["when"]
access = next(t for t in tasks if "open-app-access.yml" in t.get("ansible.builtin.include_tasks", ""))
assert access["vars"]["k8s_firewall_upstream_host"] == "{{ _caddy_edge_ip }}"
assert [t["name"] for t in tasks].index(access["name"]) > next(
    i for i, t in enumerate(tasks) if t["name"].startswith("Record the edge address"))
# Exercise the actual Ansible request and JSON transport with a kubectl stand-in.
class AdminHandler(BaseHTTPRequestHandler):
    def do_PATCH(self):
        payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        status = 201 if self.path == "/id/route_fixture" and payload == {"@id": "route_fixture"} else 400
        self.send_response(status)
        self.end_headers()
        self.wfile.write(json.dumps(payload).encode())

    def log_message(self, *args):
        pass


def check_kubectl_request():
    with tempfile.TemporaryDirectory() as directory, HTTPServer(("127.0.0.1", 0), AdminHandler) as server:
        work = Path(directory)
        k3s = work / "k3s"
        k3s.write_text("""#!/usr/bin/env python3
import os
import sys
if sys.argv[4:7] == ["get", "deployment", "fixture"]:
    with open(os.environ["FIXTURE_DEPLOYMENT"]) as deployment:
        print(deployment.read())
    sys.exit(0)
expected = ["kubectl", "--namespace", "app-fixture", "exec", "-i",
            "deployment/fixture", "-c", "admin-client", "--"]
assert sys.argv[1:10] == expected, sys.argv
os.execvp(sys.argv[10], sys.argv[10:])
""")
        k3s.chmod(0o700)

        play = [{
            "hosts": "localhost",
            "gather_facts": False,
            "environment": {"PATH": f"{work}:{os.environ['PATH']}",
                            "FIXTURE_DEPLOYMENT": str(work / "deployment.json")},
            "vars": {"ansible_become": False, "k8s_api_host": "localhost"},
            "tasks": [{
                "ansible.builtin.include_tasks": str(ROOT / "ansible/tasks/caddy/admin.yml"),
                "vars": {
                    "caddy_admin_target": {
                        "host": "http://192.0.2.50", "port": server.server_port, "instance": "fixture",
                        "admin": {"method": "kubectl", "namespace": "app-fixture"},
                    },
                    "caddy_admin_path": "/id/route_fixture", "caddy_admin_method": "PATCH",
                    "caddy_admin_body": {"@id": "route_fixture"}, "caddy_admin_status": [201],
                },
            }, {"ansible.builtin.assert": {"that": [
                "caddy_admin_response.status == 201",
                "caddy_admin_response.json['@id'] == 'route_fixture'",
                "caddy_admin_response.content | from_json == caddy_admin_response.json",
            ]}}],
        }]
        playbook = work / "request.yml"
        playbook.write_text(yaml.safe_dump(play))
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            ansible = os.environ.get("GATE_ANSIBLE_PLAYBOOK", str(Path(sys.executable).with_name("ansible-playbook")))
            args = [ansible, "-i", str(ROOT / "gate/fixtures/localhost.ini"), str(playbook)]
            result = subprocess.run(args, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            assert result.returncode == 0, result.stdout

            play[0]["vars"].update(
                k8s_namespace="app-fixture", restore_target="fixture",
                restore_target_config={"app": {"port": 2019}},
                k8s_recovery={"preflight_tasks": str(ROOT / ROLE / "tasks/restore-preflight.yml")},
            )
            play[0]["tasks"] = [restore_preflight]
            deployment = work / "deployment.json"
            older_pod = {"containers": [{"name": "caddy"}]}
            previous_pod = json.loads(json.dumps(pod))
            del previous_pod["initContainers"][0]["args"][-2:]
            for template, overwrite, expected in (
                (older_pod, False, 0),
                (older_pod, True, 2),
                (previous_pod, True, 2),
                (pod, True, 0),
            ):
                play[0]["vars"]["restore_overwrite"] = overwrite
                playbook.write_text(yaml.safe_dump(play))
                deployment.write_text(json.dumps({"spec": {"template": {"spec": template}}}))
                result = subprocess.run(args, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
                assert result.returncode == expected, result.stdout
                if expected:
                    assert "Deploy Caddy for fixture in app-fixture before restoring." in result.stdout
                if not overwrite:
                    assert "Inspect the target pod template" not in result.stdout
        finally:
            server.shutdown()
            thread.join()


check_kubectl_request()

# The admin endpoints and their transport belong to the shared request include.
direct_request = re.compile(
    r"/config/apps(?:/|\b)|/id/(?:route_|\{\{\s*_caddy_)|"
    r"\b(?:caddy_admin_url|_caddy_admin_url|_caddy_bind_ip)\b|"
    r"(?<!\w)(?:localhost|127\.0\.0\.1):2019\b|"
    r"reverse_proxy\.port|\bcaddy (?:reload|stop)\b"
)


# The root config and load endpoints are generic names. Require Caddy context
# or a loopback URL so another service's similarly named endpoint can still be used.
admin_root = re.compile(r"""(?:/config/|/load)(?=[\s"'?#]|$)""")
caddy_target = re.compile(r"(?i)\bcaddy\b|\b_caddy_|https?://(?:localhost|127\.0\.0\.1):")


def is_direct_admin_request(value, path):
    arguments = str(value)
    return bool(direct_request.search(arguments) or (
        admin_root.search(arguments)
        and (caddy_target.search(arguments) or path.is_relative_to(ROOT / ROLE))
    ))


def check_task_requests(tasks, path):
    for task in tasks:
        if not isinstance(task, dict):
            continue
        for key, value in task.items():
            module = key.rsplit(".", 1)[-1]
            if module in {"uri", "command", "shell", "raw", "script", "get_url"}:
                assert not is_direct_admin_request(value, path), (
                    f"{path.relative_to(ROOT)}: {task.get('name')}: call tasks/caddy/admin.yml"
                )
        for key in (*task_parts.NESTED, *task_parts.SECTIONS):
            if isinstance(task.get(key), list):
                check_task_requests(task[key], path)


for direct_call in (
    {"ansible.builtin.uri": {"url": "http://127.0.0.1:{{ app_config.app.port }}/config/"}},
    {"ansible.builtin.uri": {"url": "http://{{ _caddy_ip }}:{{ app_config.app.port }}/load", "method": "POST"}},
    {"ansible.builtin.command": {"argv": ["curl", "http://127.0.0.1:2999/load"]}},
):
    try:
        check_task_requests([direct_call], ROOT / "ansible/tasks/example.yml")
    except AssertionError as error:
        assert "call tasks/caddy/admin.yml" in str(error)
    else:
        raise AssertionError(f"direct admin call passed the gate: {direct_call}")


for section in ("tasks", "playbooks", "roles"):
    for path in (ROOT / "ansible" / section).rglob("*.yml"):
        if path == ROOT / "ansible/tasks/caddy/admin.yml":
            continue
        if section == "roles" and not {"tasks", "handlers"}.intersection(path.relative_to(ROOT).parts[3:-1]):
            continue
        check_task_requests(task_parts.load(path), path)

print("Caddy's Kubernetes method renders and dispatches as expected.")
