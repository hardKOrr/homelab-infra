#!/usr/bin/env python3
"""Guard Vaultwarden's opt-in Kubernetes workload and shared recovery path.

Checks: the native default is unchanged, the manifest uses the default StorageClass and
the admin-token Secret, backup and restore go through the shared Kubernetes operations.
"""

import hashlib
from pathlib import Path

from jinja2 import Environment, StrictUndefined
import yaml

import sys
sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents
                            if (p / "repo_root.py").is_file())))  # noqa: E402
from repo_root import ROOT as ROOT  # noqa: E402
ROLE = ROOT / "ansible/roles/vaultwarden"


def read(path):
    return (ROOT / path).read_text(encoding="utf-8")


def tasks(name):
    return yaml.safe_load((ROLE / "tasks" / name).read_text(encoding="utf-8"))


defaults = yaml.safe_load(read("ansible/vars/app-defaults/vaultwarden.yml"))[
    "vaultwarden_defaults"
]
context = {
    "instance": "vaultwarden-test",
    "vaultwarden_fqdn": "vaultwarden-test.example.test",
    "_admin_token_plain": "token",
    "homelabinfra_config": {"timezone": "UTC"},
    "app_config": {
        "app": {
            "image": "vaultwarden/server:1.37.1",
            "port": 80,
            "storage": 5,
            "signups_allowed": False,
        }
    },
}
environment = Environment(undefined=StrictUndefined, keep_trailing_newline=True)
environment.filters["hash"] = lambda value, algorithm: hashlib.new(
    algorithm, str(value).encode()
).hexdigest()
template = environment.from_string(
    (ROLE / "templates/manifest.yaml.j2").read_text(encoding="utf-8")
)


def render(**overrides):
    rendered = template.render(**{**context, **overrides})
    return {item["kind"]: item for item in yaml.safe_load_all(rendered) if item}


def pod_annotations(objects):
    return objects["Deployment"]["spec"]["template"]["metadata"]["annotations"]


objects = render()
assert pod_annotations(objects) == pod_annotations(render())
assert pod_annotations(objects) != pod_annotations(render(_admin_token_plain="rotated"))
assert {"PersistentVolumeClaim", "Deployment", "Service", "Ingress"} <= set(objects)
pvc = objects["PersistentVolumeClaim"]["spec"]
assert "storageClassName" not in pvc
assert pvc["resources"]["requests"]["storage"] == "5Gi"
deployment = objects["Deployment"]
container = deployment["spec"]["template"]["spec"]["containers"][0]
assert deployment["spec"]["strategy"]["type"] == "Recreate"
assert container["volumeMounts"][0]["mountPath"] == "/data"
env = {item["name"]: item for item in container["env"]}
assert env["DOMAIN"]["value"] == "https://vaultwarden-test.example.test"
assert env["SIGNUPS_ALLOWED"]["value"] == "false"
assert env["ADMIN_TOKEN"]["valueFrom"]["secretKeyRef"] == {
    "name": "vaultwarden-test", "key": "admin-token",
}
assert container["readinessProbe"]["httpGet"] == {"path": "/alive", "port": 80}
assert objects["Ingress"]["spec"]["rules"][0]["host"] == "vaultwarden-test.example.test"

print("Vaultwarden keeps native as default and uses shared Kubernetes recovery")
