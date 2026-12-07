"""Inputs for test-web-ai-workloads.py: one case per web or AI app, plus the render helpers."""

import importlib.util
import json
import re
import sys
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location("media_workloads", HERE / "test-media-workloads.py")
media = importlib.util.module_from_spec(_spec)
sys.modules["media_workloads"] = media
_spec.loader.exec_module(media)
ROOT = media.ROOT
sys.path.insert(0, str(ROOT / "gate"))
from k8s_workload import render_workload_text  # noqa: E402

SERVER_YML = "base-url: https://ntfy.lab.example\n"


def app(**kw):
    return {"image": "example/demo:1", "port": 8080, **kw}


# role -> (task file, variables the role's tasks read, app_config.app, former template)
CASES = {
    "bookstack": ("kubernetes.yml", {"bookstack_fqdn": "wiki.lab.example"},
                  app(port=80, container_port=80, storage=2), "manifest.yaml.j2"),
    "homepage": ("kubernetes.yml", {"homepage_fqdn": "home.lab.example",
                                    "homepage_service_groups": [{"Apps": [{"Wiki": {"href": "https://wiki.lab.example"}}]}],
                                    "homepage_settings": {"title": "Lab"}},
                 app(port=3000), "manifest.yaml.j2"),
    "litellm": ("kubernetes.yml", {"litellm_fqdn": "llm.lab.example", "_litellm_config": "model_list: []\n"},
                app(port=4000), "manifest.yaml.j2"),
    "n8n": ("kubernetes.yml", {"n8n_fqdn": "n8n.lab.example"}, app(port=5678, storage="5"), "manifest.yaml.j2"),
    "ntfy": ("kubernetes.yml", {"ntfy_fqdn": "ntfy.lab.example"},
             app(port=8080, storage=1, data_path="/var/lib/ntfy", cache_path="/var/cache/ntfy"), "manifest.yaml.j2"),
    "ollama": ("kubernetes.yml", {"ollama_fqdn": "ollama.lab.example"}, app(storage=20), "manifest.yaml.j2"),
    "open-webui": ("kubernetes.yml", {"open_webui_fqdn": "chat.lab.example"},
                   app(port=8080, container_port=8081, storage=5, data_mount_path="/app/backend/data"),
                   "kubernetes-manifest.yaml.j2"),
    "uptime-kuma": ("kubernetes.yml", {"uptime_kuma_fqdn": "up.lab.example"},
                    {"image_tag": "2", "port": 3001, "storage": 1}, "manifest.yaml.j2"),
    "vaultwarden": ("kubernetes.yml", {"vaultwarden_fqdn": "vault.lab.example", "_admin_token_plain": "tok"},
                    app(port=80, storage=1, signups_allowed=True), "manifest.yaml.j2"),
    "vaultwarden-no-token": ("kubernetes.yml", {"vaultwarden_fqdn": "vault.lab.example", "_admin_token_plain": ""},
                             app(port=8000, storage=1), "manifest.yaml.j2"),
}


def role_of(case):
    return case.replace("-no-token", "")


def extra(text):
    """What media.normalize leaves out: envFrom, container securityContext, ConfigMaps."""
    out = {}
    for doc in (d for d in yaml.safe_load_all(text) if d):
        if doc["kind"] == "ConfigMap":
            out[f"configmap/{doc['metadata']['name']}"] = {"labels": doc["metadata"].get("labels"), "data": doc["data"]}
        elif doc["kind"] == "Deployment":
            spec = doc["spec"]["template"]["spec"]
            c = spec["containers"][0]
            out["pod"] = {"envFrom": c.get("envFrom"), "csc": c.get("securityContext"),
                          "args": c.get("args"), "automount": spec.get("automountServiceAccountToken")}
    return json.loads(json.dumps(out))


def variables(case):
    task_file, context, app_config, _ = CASES[case]
    return {"instance": "demo", "homelabinfra_config": {"timezone": "UTC"}, "_server_yml": SERVER_YML,
            **context, "app_config": {"app": app_config}}


def stub_server_yml(text):
    """ntfy's ConfigMap embeds server.yml.j2 through a lookup; the proof supplies its text."""
    return re.sub(r"\{\{ lookup\('ansible\.builtin\.template', role_path ~ '/templates/server\.yml\.j2'\) ", "{{ _server_yml ", text)


def render_text(text, case):
    return media.templar({**variables(case), "_server_yml": SERVER_YML}).template(stub_server_yml(text))


def render_new(case):
    return render_workload_text(role_of(case), variables(case), CASES[case][0], rewrite=stub_server_yml)
