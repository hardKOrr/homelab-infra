#!/usr/bin/env python3
"""BookStack, Homepage, LiteLLM, n8n, ntfy, Ollama, Open WebUI, Uptime Kuma and Vaultwarden
render their Kubernetes workload through the shared single-container template and keep what
their own templates rendered: PVC names and sizes, mount paths, Service port and targetPort,
Ingress host, environment, Secret references, volumes, strategy, ConfigMap data and the
Deployment selector (`web`, the shared default, or the old value through `component`, so no Deployment is replaced).

`webai-legacy-render.json` is each app's former template rendered from webai_cases.CASES and
normalised like test-media-workloads.py (named ports resolved, probes left out). The shared
template applies the differences in DIFFERENCES to every app; see the PR description.
"""

import copy
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import webai_cases as w  # noqa: E402

DEFAULT_RESOURCES = {"requests": {"cpu": "100m", "memory": "256Mi"}}
# Pod volume names follow the PVC suffix (`<instance>-<name>`), which the claim names fix.
RENAMED_VOLUMES = {"n8n": {"data": "storage"}, "ollama": {"data": "storage"}, "uptime-kuma": {"data": "storage"}}
# A Deployment's selector cannot change in place: these keep the one they were deployed with.
KEEPS_SELECTOR = {"homepage": "dashboard", "ntfy": "server", "uptime-kuma": "app"}


def expected(case, legacy):
    out = copy.deepcopy(legacy)
    role = w.role_of(case)
    dep = out["deployment"]
    if dep["resources"] is None:
        dep["resources"] = DEFAULT_RESOURCES
    for old, new in RENAMED_VOLUMES.get(role, {}).items():
        for item in dep["volumes"]:
            if item["name"] == old:
                item["name"] = new
        for item in dep["mounts"]:
            if item["name"] == old:
                item["name"] = new
    out["pod"]["automount"] = False
    return out


def by_name(rendered):
    """Pod volumes are a set: the shared template lists its claims before the extra ones."""
    rendered["deployment"]["volumes"].sort(key=lambda v: v["name"])
    return rendered


def main():
    legacy = json.loads((HERE / "webai-legacy-render.json").read_text())
    for case in w.CASES:
        role = w.role_of(case)
        for tpl in ("manifest.yaml.j2", "kubernetes-manifest.yaml.j2"):
            assert not (w.ROOT / f"ansible/roles/{role}/templates/{tpl}").exists(), role
        text = w.render_new(case)
        actual = by_name({**w.media.normalize(text), **w.extra(text)})
        want = by_name(expected(case, legacy[case]))
        assert actual == want, f"{case}:\n{json.dumps(actual, indent=1, sort_keys=True)}\n!=\n{json.dumps(want, indent=1, sort_keys=True)}"
        assert actual["deployment"]["selector"]["app.kubernetes.io/component"] == KEEPS_SELECTOR.get(role, "web"), case
    # Vaultwarden's admin token still rolls the pod and still reads its Secret.
    assert legacy["vaultwarden"]["deployment"]["annotations"]["checksum/admin-token"]
    assert "ADMIN_TOKEN" not in json.dumps(legacy["vaultwarden-no-token"]["deployment"]["env"])
    print("web and AI workloads keep their PVCs, mounts, ports, selectors, env and ConfigMaps on the shared template")


if __name__ == "__main__":
    main()
