#!/usr/bin/env python3
"""MariaDB, MySQL and PostgreSQL render their Kubernetes workload through the shared
single-container template and keep what their own manifest.yaml.j2 rendered: the ConfigMap,
the data PVC, the Service (LoadBalancer, MetalLB annotations, port name, selector), the
Deployment selector and pod labels (no component for MariaDB/MySQL, `server` for PostgreSQL),
Recreate, args, env, mounts (subPath included), volumes, annotations and the readiness command.

`database-legacy-render.json` is each former template rendered from db_cases.CASES. The shared
template adds to every app what DIFFERENCES lists; see the PR description.
"""

import copy
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(next(p for p in HERE.parents if (p / "repo_root.py").is_file())))
sys.path.insert(0, str(next(p for p in HERE.parents if (p / "repo_root.py").is_file()) / "gate"))
from db_cases import CASES, CONTEXT  # noqa: E402
from k8s_workload import render_workload  # noqa: E402
from repo_root import ROOT  # noqa: E402

DEFAULT_RESOURCES = {"requests": {"cpu": "100m", "memory": "256Mi"}}


def by_kind(documents):
    return {d["kind"]: d for d in documents}


def main():
    legacy = json.loads((HERE / "database-legacy-render.json").read_text())
    for role, case in CASES.items():
        assert not (ROOT / f"ansible/roles/{role}/templates/manifest.yaml.j2").exists(), role
        new = by_kind(render_workload(role, {**CONTEXT, **case}))
        old = by_kind(copy.deepcopy(legacy[role]))
        assert set(new) == set(old) == {"ConfigMap", "PersistentVolumeClaim", "Deployment", "Service"}, role
        for kind in ("ConfigMap", "PersistentVolumeClaim", "Service"):
            assert new[kind] == old[kind], f"{role} {kind}:\n{json.dumps(new[kind], indent=1)}\n!=\n{json.dumps(old[kind], indent=1)}"
        # DIFFERENCES: the shared Deployment adds startup and liveness probes on the readiness
        # command, no service-account token, the default resource request and the readiness
        # thresholds of every app (the startup probe carries the long first initialization).
        pod, was = new["Deployment"]["spec"]["template"]["spec"], old["Deployment"]["spec"]["template"]["spec"]
        container, was_container = pod["containers"][0], was["containers"][0]
        ready = container.pop("readinessProbe")["exec"]
        assert ready == was_container.pop("readinessProbe")["exec"], role
        assert container.pop("startupProbe")["exec"] == ready and container.pop("livenessProbe")["exec"] == ready
        assert container.pop("startupProbe", None) is None
        assert container.pop("resources") == DEFAULT_RESOURCES
        assert pod.pop("automountServiceAccountToken") is False
        assert new["Deployment"]["spec"]["strategy"] == {"type": "Recreate"}
        assert new["Deployment"] == old["Deployment"], f"{role}:\n{json.dumps(new['Deployment'], indent=1)}\n!=\n{json.dumps(old['Deployment'], indent=1)}"
    print("database backends keep their ConfigMap, PVC, Service, selector, env, mounts and probe command on the shared template")


if __name__ == "__main__":
    main()
