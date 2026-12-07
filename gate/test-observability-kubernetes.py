#!/usr/bin/env python3
"""Render Observability's credential reset Job for distinct source and target instances: it mounts the target PVC and reads the target Secret.

The static assertions are in gate/proofs/observability/test-observability-kubernetes-config.py.

Guards against: the credential reset Job reading or mounting the source instance's PVC or Secret.
"""

import hashlib
import json
from pathlib import Path

from jinja2 import Environment, StrictUndefined
import yaml

import sys
sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents
                            if (p / "repo_root.py").is_file())))  # noqa: E402
from repo_root import ROOT as ROOT  # noqa: E402
ROLE = ROOT / "ansible/roles/observability"


def read(path):
    return (ROOT / path).read_text(encoding="utf-8")


def load(path):
    return yaml.safe_load((ROLE / path).read_text(encoding="utf-8"))


environment = Environment(undefined=StrictUndefined, keep_trailing_newline=True)
environment.filters["to_json"] = json.dumps
environment.filters["hash"] = lambda value, algo: hashlib.new(algo, value.encode()).hexdigest()

# Restoring between instances with different credentials: the reset Job runs against the
# TARGET's volume and reads the TARGET's Secret, never the source's.
job = yaml.safe_load(environment.from_string((ROLE / "templates/reset-admin-job.yaml.j2").read_text(
    encoding="utf-8")).render(
    restore_target="obs-target",
    restore_target_config={"app": {
        "grafana_image": "docker.io/grafana/grafana:latest",
        "sqlite_image": "docker.io/keinos/sqlite3:latest",
        "admin_user": "targetadmin",
    }},
    source_admin="sourceadmin",
    instance="obs-source",
))
pod = job["spec"]["template"]["spec"]
assert job["metadata"]["name"] == "obs-target-reset-admin"
assert pod["volumes"][0]["persistentVolumeClaim"]["claimName"] == "obs-target-grafana"
assert pod["containers"][0]["envFrom"][0]["secretRef"]["name"] == "obs-target"
assert "obs-source" not in json.dumps(job) and "sourceadmin" not in json.dumps(job)
rename = pod["initContainers"][0]
assert rename["command"][0] == "sqlite3"
assert "login = 'targetadmin' WHERE id = 1" in rename["command"][2]
assert rename["volumeMounts"] == pod["containers"][0]["volumeMounts"]
assert "reset-admin-password" in pod["containers"][0]["command"][-1]

print('observability-kubernetes behavior checks passed')
