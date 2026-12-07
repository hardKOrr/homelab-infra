"""Render a role's single-container Kubernetes workload the way its deploy task does.

    from k8s_workload import render_workload
    documents = render_workload("ntfy", variables)        # list of parsed YAML objects

`variables` are what the role's tasks read (instance, app_config, an fqdn, ...). The role's
`tasks/<task_file>` names the include of tasks/kubernetes/single-container.yml; its `k8s_app`
is templated from `variables`, rendered through the shared template, and followed by the
role's `templates/configmap.yaml.j2` when the include passes `k8s_app_extra_manifest`.
`rewrite` edits a template's text first (a test stubbing out a nested lookup).
"""

import os
import warnings

import yaml
from ansible.parsing.dataloader import DataLoader
from ansible.plugins.loader import init_plugin_loader
from ansible.template import Templar

from repo_root import ROOT

os.environ.setdefault("ANSIBLE_CONFIG", str(ROOT / "ansible/ansible.cfg"))
with warnings.catch_warnings():
    warnings.simplefilter("ignore")  # a suite that also initialises the loader
    init_plugin_loader()
SHARED = "tasks/kubernetes/single-container.yml"


def templar(variables):
    return Templar(loader=DataLoader(), variables=variables)


def workload_include(role, task_file="kubernetes.yml"):
    tasks = yaml.safe_load((ROOT / f"ansible/roles/{role}/tasks/{task_file}").read_text(encoding="utf-8"))
    return next(t for t in tasks if SHARED in str(t.get("ansible.builtin.include_tasks", "")))


def render_workload_text(role, variables, task_file="kubernetes.yml", rewrite=lambda text: text):
    variables = {"role_path": str(ROOT / "ansible/roles" / role), **variables}
    include = workload_include(role, task_file)
    k8s_app = templar(variables).template(include["vars"]["k8s_app"])
    shared = (ROOT / "ansible/templates/kubernetes/single-container.yaml.j2").read_text(encoding="utf-8")
    text = templar({**variables, "k8s_app": k8s_app}).template(shared)
    if "k8s_app_extra_manifest" in include["vars"]:
        configmap = (ROOT / f"ansible/roles/{role}/templates/configmap.yaml.j2").read_text(encoding="utf-8")
        text += "\n---\n" + templar(variables).template(rewrite(configmap))
    return text


def render_workload(role, variables, task_file="kubernetes.yml", rewrite=lambda text: text):
    return [d for d in yaml.safe_load_all(render_workload_text(role, variables, task_file, rewrite)) if d]
