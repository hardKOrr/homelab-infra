#!/usr/bin/env python3
"""Bazarr, Deemix, FlareSolverr, Navidrome, Servarr, slskd and Unpackerr render their
Kubernetes workload through the shared single-container template and keep what their own
templates rendered: PVC names and sizes, mount paths, Service port and NodePort, Ingress
host, environment, Secret references, volumes and the Deployment selector.

`media-legacy-render.json` is each app's former `manifest.yaml.j2`, rendered from the same
inputs and normalised (named ports resolved, probes left out). The shared template applies
the same differences to every app and they are listed in DIFFERENCES: probe timings are not
compared; a `fsGroupChangePolicy` and an explicit default resource request are added; a
Deployment with no PVC no longer gets Recreate.
"""

import copy
import json
import os
import sys
from pathlib import Path

import yaml
from ansible.parsing.dataloader import DataLoader
from ansible.plugins.loader import init_plugin_loader
from ansible.template import Templar

sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents
                            if (p / "repo_root.py").is_file())))  # noqa: E402
from repo_root import ROOT  # noqa: E402

os.environ["ANSIBLE_CONFIG"] = str(ROOT / "ansible/ansible.cfg")
init_plugin_loader()
HERE = Path(__file__).resolve().parent
TEMPLATE = (ROOT / "ansible/templates/kubernetes/single-container.yaml.j2").read_text()

MEDIA = {
    "k8s_media_volumes": [
        {"name": "media-0", "nfs": {"server": "192.0.2.50", "path": "/export/media", "readOnly": False}},
        {"name": "media-1", "nfs": {"server": "192.0.2.50", "path": "/export/dl", "readOnly": False}}],
    "k8s_media_volume_mounts": [
        {"name": "media-0", "mountPath": "/media", "readOnly": False},
        {"name": "media-1", "mountPath": "/downloads", "readOnly": False}],
}


def app(**kw):
    return {"image": "example/demo:1", "port": 8080, **kw}


CASES = {
    "bazarr": ("kubernetes.yml", {"bazarr_fqdn": "bazarr.lab.example", **MEDIA},
               app(port=6767, puid=1313, pgid=1313, storage=2)),
    "deemix": ("kubernetes.yml", {"deemix_fqdn": "deemix.lab.example", **MEDIA},
               app(port=6595, container_port=6595, puid=1313, pgid=1313, storage=1, extra_env={"EXTRA": "1"})),
    "flaresolverr": ("kubernetes.yml", {}, app(port=8191, node_port=30191, log_level="debug")),
    "navidrome": ("kubernetes.yml", {
        "navidrome_fqdn": "nav.lab.example", "_navidrome_uid": 1313, "_navidrome_gid": 1313,
        "k8s_media_volumes": [{"name": "music", "nfs": {"server": "192.0.2.50", "path": "/export/music", "readOnly": True}}],
        "k8s_media_volume_mounts": [{"name": "music", "mountPath": "/music", "readOnly": True}]},
        app(port=4533, storage=5, extra_env={"ND_X": "y"})),
    "servarr": ("kubernetes-workload.yml", {
        "servarr_fqdn": "sonarr.lab.example", "_servarr_kind": "sonarr", "_servarr_prefix": "SONARR", **MEDIA},
        app(port=8989, puid=1000, pgid=1000, storage=2, extra_env={"A": "b"})),
    "slskd": ("kubernetes-workload.yml", {
        "slskd_fqdn": "slskd.lab.example", "_slskd_api_key": "k" * 32, "_slskd_web_password": "w",
        "_slskd_soulseek_username": "u", "_slskd_soulseek_password": "p", **MEDIA},
        app(port=5030, container_port=5030, listen_port=50300, puid=1313, pgid=1313, storage=2,
            shared_dirs=["/a", "/b"], extra_env={"Z": "1"})),
    "unpackerr": ("kubernetes.yml", {"_unpackerr_k8s_conns": [
        {"prefix": "UN_SONARR_0", "key": "UN_SONARR_0_API_KEY", "url": "http://s.example", "api_key": "a"},
        {"prefix": "UN_RADARR_0", "key": "UN_RADARR_0_API_KEY", "url": "http://r.example", "api_key": "b"}], **MEDIA},
        app(puid=1313, pgid=1313, parallel=1, download_path="/downloads", protocols="usenet,torrent")),
}

# Applied by the shared template to every app that lacks the setting; see the PR description.
DIFFERENCES = {
    "flaresolverr": [("deployment", "resources", {"requests": {"cpu": "100m", "memory": "256Mi"}})],
    "unpackerr": [("deployment", "strategy", None), ("deployment", "sc", {"fsGroup": 1313, "runAsGroup": 1313, "runAsUser": 1313})],
}


def templar(variables):
    return Templar(loader=DataLoader(), variables=variables)


def normalize(text):
    out, ports = {}, {}
    for doc in (d for d in yaml.safe_load_all(text) if d):
        kind, name = doc["kind"], doc["metadata"]["name"]
        if kind == "PersistentVolumeClaim":
            out[f"pvc/{name}"] = doc["spec"]["resources"]["requests"]["storage"]
        elif kind == "Deployment":
            pod = doc["spec"]["template"]["spec"]
            c = pod["containers"][0]
            ports = {p.get("name"): p["containerPort"] for p in c.get("ports", [])}
            meta = doc["spec"]["template"]["metadata"]
            out["deployment"] = {
                "strategy": doc["spec"].get("strategy"), "selector": doc["spec"]["selector"]["matchLabels"],
                "podComponent": meta["labels"].get("app.kubernetes.io/component"),
                "annotations": meta.get("annotations"), "name": c["name"], "image": c["image"],
                "pull": c.get("imagePullPolicy", "IfNotPresent"), "env": c.get("env", []),
                "ports": sorted(ports.values()),
                "mounts": [{"name": m["name"], "path": m["mountPath"], "ro": m.get("readOnly", False)}
                           for m in c.get("volumeMounts", [])],
                "volumes": pod.get("volumes", []),
                "sc": {k: v for k, v in pod.get("securityContext", {}).items() if k != "fsGroupChangePolicy"},
                "resources": c.get("resources")}
        elif kind == "Service":
            sp = doc["spec"]["ports"][0]
            out["service"] = {"type": doc["spec"].get("type"), "selector": doc["spec"]["selector"],
                              "port": sp["port"], "targetPort": sp["targetPort"], "nodePort": sp.get("nodePort")}
        elif kind == "Ingress":
            rule = doc["spec"]["rules"][0]
            out["ingress"] = {"host": rule["host"],
                              "port": rule["http"]["paths"][0]["backend"]["service"]["port"]["number"]}
    if "service" in out and out["service"]["targetPort"] in ports:
        out["service"]["targetPort"] = ports[out["service"]["targetPort"]]
    return json.loads(json.dumps(out))


def render_new(role, task_file, context, app_config):
    tasks = yaml.safe_load((ROOT / f"ansible/roles/{role}/tasks/{task_file}").read_text())
    variables = {"instance": "demo", "homelabinfra_config": {"timezone": "UTC"}, **context,
                 "app_config": {"app": app_config}}
    for task in tasks:
        if task["name"].endswith("Build the container environment"):
            variables.update(templar(variables).template(task["ansible.builtin.set_fact"]))
    deploy = next(t for t in tasks if t["name"].endswith("| Deploy the workload"))
    assert "tasks/kubernetes/single-container.yml" in deploy["ansible.builtin.include_tasks"], role
    k8s_app = templar(variables).template(deploy["vars"]["k8s_app"])
    return normalize(templar({**variables, "k8s_app": k8s_app}).template(TEMPLATE))


def main():
    legacy = json.loads((HERE / "media-legacy-render.json").read_text())
    for role, (task_file, context, app_config) in CASES.items():
        assert not (ROOT / f"ansible/roles/{role}/templates/manifest.yaml.j2").exists(), role
        expected = copy.deepcopy(legacy[role])
        for section, key, value in DIFFERENCES.get(role, []):
            expected[section][key] = value
        actual = render_new(role, task_file, context, app_config)
        assert actual == expected, f"{role}:\n{json.dumps(actual, indent=1, sort_keys=True)}\n!=\n{json.dumps(expected, indent=1, sort_keys=True)}"
    # A selector cannot change in place: the apps deployed with `app` keep it.
    for role in ("bazarr", "deemix", "navidrome", "servarr", "slskd", "unpackerr"):
        assert legacy[role]["deployment"]["selector"]["app.kubernetes.io/component"] == "app", role
    assert legacy["flaresolverr"]["deployment"]["selector"]["app.kubernetes.io/component"] == "web"
    # Unpackerr has no UI: no Service, no Ingress.
    assert "service" not in legacy["unpackerr"] and "ingress" not in legacy["unpackerr"]
    print("media workloads keep their PVCs, mounts, ports, selectors and env on the shared template")


if __name__ == "__main__":
    main()
