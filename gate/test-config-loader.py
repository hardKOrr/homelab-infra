#!/usr/bin/env python3
"""Every deploy playbook's merged app config equals the documented merge.

For each `ansible/playbooks/apps/<app>.yml` that loads an app config, the suite takes the
config-loading tasks of its first play (for a shim, those of the playbook it imports), runs
them with Ansible against fixture inputs, and compares the result with the merge in
`ansible/vars/contract/app-layering.md`: the shared base defaults, the app's defaults,
the platform layer (the `infrastructure.yml` keys the defaults name in `platform_layers`,
then the loader's `load_config_layer`), the instance file, then the instance's Vaultwarden item under `app`
(only for the hosting methods the playbook or the defaults' `vault.methods` name). Each app
runs twice: on its default hosting method, and on Kubernetes too where the Vaultwarden
overlay depends on the method.

For each catalog app, it also runs the loader calls from Backup, Remove, and Restore
against the same Deploy fixture and compares the resulting facts.

`--dump FILE` writes every app's merged config as JSON instead of comparing, so a change
to the loader can be checked by dumping before and after it and diffing the two files.

Guards against: an app playbook whose merged config differs from the documented merge.
"""

from __future__ import annotations

import copy
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import yaml
from ansible.parsing.dataloader import DataLoader
from ansible.template import Templar

REPO = Path(__file__).resolve().parents[1]
APPS = REPO / "ansible/playbooks/apps"
MAINTENANCE = REPO / "ansible/playbooks/maintenance"
TASKS = REPO / "ansible/tasks"
CATALOG = yaml.safe_load((REPO / "catalog/applications.yml").read_text())["applications"]
NOT_DEPLOY = {"deploy", "remove", "remove-k3s-cluster", "migrate-servarr"}
LOADER = "tasks/apps/load-config.yml"
BASE = yaml.safe_load((REPO / "ansible/vars/app-defaults/_base.yml").read_text())["_base_defaults"]
INFRA = {"media_storage": {"library": "/gate/library"},
         "frigate_storage": {"path": "/gate/recordings"}}


def is_load_step(task: dict) -> bool:
    return str(task.get("ansible.builtin.include_tasks", "")).endswith(LOADER) or (
        task.get("ansible.builtin.include_tasks") == "../apps/load-config.yml"
    )


def result_fact(steps: list[dict]) -> str:
    for task in steps:
        if task.get("ansible.builtin.set_fact", {}).keys() == {"app"}:
            continue
        inputs = task.get("vars") or {}
        if is_load_step(task):
            return inputs.get("load_config_fact", "app_config")
        facts = task.get("ansible.builtin.set_fact") or {}
        if isinstance(facts, dict) and facts:
            return next(iter(facts))
    raise AssertionError("no merged config fact")


def loading_steps(path: Path) -> list[dict] | None:
    """The first play's config-loading steps; a shim's are those of the playbook it imports,
    run with the shim's vars (`app`) set first."""
    plays = yaml.safe_load(path.read_text())
    first = plays[0]
    target = first.get("ansible.builtin.import_playbook") or first.get("import_playbook")
    if target:
        steps = loading_steps(path.parent / target) or []
        return [{"ansible.builtin.set_fact": first.get("vars") or {}}, *steps] if steps else None
    steps = [t for t in first.get("pre_tasks") or [] if is_load_step(t)]
    return steps or None


def parity_checks(app: str, deploy_fact: str) -> list[dict]:
    """Exercise the production loader inputs at the point before each job acts."""
    def calls(path: Path) -> list[dict]:
        data = yaml.safe_load(path.read_text())
        tasks = data[0]["pre_tasks"] if "pre_tasks" in data[0] else data
        result = [task for task in tasks if is_load_step(task)]
        for task in result:
            task["ansible.builtin.include_tasks"] = "../../" + LOADER
        assert result, f"{path}: missing shared config load"
        return result

    checks = [{"ansible.builtin.set_fact": {
        "_gate_deploy_config": "{{ " + deploy_fact + " }}",
        "app": app, "_ba_app": app, "_ra_app": app,
        "_ra_target": "{{ instance }}-target", "_pdm_target": "{{ instance }}-target",
    }}]
    if app == "proxmox-datacenter-manager":
        backup = calls(MAINTENANCE / "backup-pdm.yml")
        remove = calls(MAINTENANCE / "remove-pdm.yml")
        source, target = calls(MAINTENANCE / "restore-pdm.yml")
    else:
        backup = calls(MAINTENANCE / "backup-app.yml")
        remove = calls(APPS / "remove-k3s-cluster.yml") if app == "k3s-cluster" else calls(
            TASKS / "removal/resolve-instance.yml")
        source, target, _ = calls(TASKS / "recovery/restore-app-load.yml")
    for name, steps in (("Backup", backup), ("Remove", remove), ("Restore source", [source])):
        checks.extend(steps)
        checks.append({"name": f"{name} matches Deploy for {app}", "ansible.builtin.assert": {
            "that": [result_fact(steps) + " == _gate_deploy_config"],
        }})
    checks.extend([target, {"name": f"Restore loads the named target for {app}",
                           "ansible.builtin.assert": {
        "that": [
            result_fact([target]) + ".app.gate_instance_name == instance ~ '-target'",
            result_fact([target]) + ".routing.subdomain == 'gate-target'",
        ],
    }}])
    return checks


def instance_file(app: str, kubernetes: bool) -> dict:
    example = REPO / f"config.example/apps/{app}.example.yml"
    doc = yaml.safe_load(example.read_text()) if example.exists() else None
    doc = doc or {}
    doc = copy.deepcopy(doc)
    for key in ("app", "routing", "hosting"):
        if not isinstance(doc.get(key), dict):
            doc[key] = {}
    doc["app"]["gate_instance_key"] = app
    doc["app"]["gate_instance_name"] = "{{ instance }}"
    doc["routing"]["subdomain"] = f"gate-{app}"
    if app == "immich":
        doc["stack"] = "immich-lxc"
        doc["app"].update(gpu_device="", devices=["/dev/dri/renderD128"])
    if kubernetes:
        doc["hosting"]["method"] = "kubernetes"
    return doc


def vault_methods(app: str, steps: list[dict]):
    """The hosting methods that take the Vaultwarden item; None for every method."""
    loader = next((t for t in steps if LOADER in json.dumps(t)), None)
    methods = ((loader or {}).get("vars") or {}).get("load_config_vault_methods")
    return methods if methods is not None else (defaults_of(app).get("vault") or {}).get("methods")


def defaults_of(app: str) -> dict:
    path = REPO / f"ansible/vars/app-defaults/{app}.yml"
    return yaml.safe_load(path.read_text())[app.replace("-", "_") + "_defaults"]


def variants(app: str, steps: list[dict], dump: str | None) -> tuple[bool, ...]:
    """Kubernetes as well as the default method, when the vault overlay depends on it."""
    return (False, True) if dump or vault_methods(app, steps) else (False,)


def merge(base, over):
    if isinstance(base, dict) and isinstance(over, dict):
        out = dict(base)
        for key, value in over.items():
            out[key] = merge(base[key], value) if key in base else value
        return out
    return over


def self_references() -> list[str]:
    """Defaults render once, while the config loads: a template there that reads app_config
    sees no merged config and no database connection. Name the value instead (`backend:`,
    `source_port_from:` in tasks/firewall/open-app-access.yml)."""
    def strings(value, where):
        if isinstance(value, dict):
            for key, item in value.items():
                yield from strings(item, f"{where}.{key}")
        elif isinstance(value, list):
            for index, item in enumerate(value):
                yield from strings(item, f"{where}[{index}]")
        elif isinstance(value, str):
            yield where, value

    return [f"{path.name}: {where} templates app_config in its defaults"
            for path in sorted((REPO / "ansible/vars/app-defaults").glob("*.yml"))
            for where, text in strings(yaml.safe_load(path.read_text()), "")
            if "{{" in text and "app_config" in text]


def file_error_checks(root: Path) -> list[dict]:
    defaults_dir = root / "error-vars/app-defaults"
    defaults_dir.mkdir(parents=True)
    (defaults_dir / "_base.yml").write_text(yaml.safe_dump({"_base_defaults": BASE}))
    (defaults_dir / "bad-defaults.yml").write_text("app: [\n")
    (root / "config/apps/bad-instance.yml").write_text("app: [fixture-content-not-for-logs\n")
    loader = {"ansible.builtin.include_tasks": "../../" + LOADER, "vars": {
        "load_config_defaults_dir": str(defaults_dir.parent),
        "load_config_app": "missing-app",
        "load_config_instance": "missing-instance",
        "load_config_defaults_required": False,
    }}
    tasks = [loader, {"name": "Optional files contribute no previous values",
                      "ansible.builtin.assert": {"that": [
                          "_app_defaults == {}", "_instance_config == {}",
                          "not _load_config_instance_exists",
                          "app_config.routing.monitor_path == '/'",
                      ]}}]
    for overrides, file, reason in (
        ({"load_config_app": "bad-defaults"}, "bad-defaults.yml", "YAML parse error"),
        ({"load_config_instance": "bad-instance"}, "bad-instance.yml", "YAML parse error"),
        ({"load_config_defaults_required": True}, "missing-app.yml", "is missing"),
        ({"load_config_instance_required": True}, "missing-instance.yml", "is missing"),
    ):
        tasks.append({
            "name": f"Stop immediately for {file}",
            "block": [
                {**loader, "vars": loader["vars"] | overrides},
                {"ansible.builtin.fail": {"msg": "Invalid config passed the loader."}},
            ],
            "rescue": [{"ansible.builtin.assert": {"that": [
                repr(file) + " in ansible_failed_result.msg",
                repr(reason) + " in ansible_failed_result.msg",
            ]}}],
        })
    return tasks


def main() -> int:
    dump = sys.argv[sys.argv.index("--dump") + 1] if "--dump" in sys.argv else None
    if not dump and (bad := self_references()):
        print("FAIL", "\nFAIL ".join(bad))
        return 1
    targets = {}
    for path in sorted(APPS.glob("*.yml")):
        if path.stem in NOT_DEPLOY:
            continue
        steps = loading_steps(path)
        assert steps, f"{path.name}: no config-loading steps in its first play"
        targets[path.stem] = steps
    assert CATALOG.keys() <= targets.keys(), "every catalog app needs a Deploy fixture"

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "ansible/playbooks/apps").mkdir(parents=True)
        for name in ("vars", "tasks"):
            (root / "ansible" / name).symlink_to(REPO / "ansible" / name)
        (root / "config/apps").mkdir(parents=True)
        out = root / "out"
        out.mkdir()
        vault = {"apps": {}}
        runs = []
        for app, steps in targets.items():
            for kubernetes in variants(app, steps, dump):
                instance = f"{app}-k8s" if kubernetes else app
                fixture = instance_file(app, kubernetes)
                (root / f"config/apps/{instance}.yml").write_text(yaml.safe_dump(fixture))
                vault["apps"][instance] = {"gate_vault_key": instance}
                fixture["routing"]["subdomain"] = "gate-target"
                (root / f"config/apps/{instance}-target.yml").write_text(yaml.safe_dump(fixture))
                vault["apps"][f"{instance}-target"] = {"gate_vault_key": f"{instance}-target"}
                if app == "immich":
                    vault["apps"][instance]["gpu_device"] = "old-dedicated-igpu"
                runs.append({"app": app, "instance": instance})
            fact = result_fact(steps)
            (root / f"ansible/playbooks/apps/gate-{app}.yml").write_text(yaml.safe_dump([
                *steps,
                {"ansible.builtin.copy": {"content": "{{ " + fact + " | to_json }}",
                                          "dest": str(out) + "/{{ instance }}.json"}},
                *(parity_checks(app, fact) if app in CATALOG and not dump else []),
            ], sort_keys=False))
        playbook = root / "ansible/playbooks/apps/gate-config-loader.yml"
        playbook.write_text(yaml.safe_dump([{
            "hosts": "localhost",
            "gather_facts": False,
            "tasks": [
                {"ansible.builtin.set_fact": {
                    "homelabinfra_config": {"infrastructure": INFRA},
                    "homelabinfra_vault": vault,
                    "_luv_vars_file": str(root / "ansible/vars/homelabinfra-defaults.yml"),
                    "_luv_config_dir": str(root / "config"),
                }},
                {"ansible.builtin.include_tasks": "gate-{{ run.app }}.yml",
                 "vars": {"instance": "{{ run.instance }}"},
                 "loop": runs, "loop_control": {"loop_var": "run"}},
                *(file_error_checks(root) if not dump else []),
            ],
        }], sort_keys=False))
        env = dict(os.environ, ANSIBLE_CONFIG=str(REPO / "ansible/ansible.cfg"),
                   ANSIBLE_INVENTORY=str(REPO / "gate/fixtures/localhost.ini"))
        player = os.environ.get("GATE_ANSIBLE_PLAYBOOK",
                                str(Path.home() / ".venvs/homelab-ansible/bin/ansible-playbook"))
        run = subprocess.run([player, "-i", "localhost,", "-c", "local", str(playbook)],
                             capture_output=True, text=True, env=env, stdin=subprocess.DEVNULL)
        if run.returncode != 0:
            print(run.stdout[-6000:], run.stderr[-3000:])
            return 1
        assert "fixture-content-not-for-logs" not in run.stdout + run.stderr

        results = {}
        failures = []
        templar = Templar(loader=DataLoader(),
                          variables={"homelabinfra_config": {"infrastructure": INFRA}})
        for app, steps in targets.items():
            defaults = merge(BASE, defaults_of(app))
            loader = next((t for t in steps if LOADER in json.dumps(t)), None)
            inputs = (loader or {}).get("vars") or {}
            for kubernetes in variants(app, steps, dump):
                instance = f"{app}-k8s" if kubernetes else app
                got = json.loads((out / f"{instance}.json").read_text())
                if app == "immich":
                    assert got["app"]["gpu_device"] == "", got["app"]["gpu_device"]
                    assert got["stack"] == "immich-lxc", got["stack"]
                results[instance] = got
                if loader is None:
                    continue
                platform = {
                    (layer["name"] if isinstance(layer, dict) else layer):
                    INFRA.get(layer["from"] if isinstance(layer, dict) else layer, {})
                    for layer in defaults.get("platform_layers", [])
                }
                layer = merge(platform, templar.template(inputs.get("load_config_layer", {})))
                want = merge(merge(defaults, layer), instance_file(app, kubernetes))
                methods = vault_methods(app, steps)
                method = (want.get("hosting") or {}).get("method", "")
                if methods is None or method in methods:
                    want = merge(want, {"app": {"gate_vault_key": instance}})
                templar.available_variables = {"homelabinfra_config": {"infrastructure": INFRA},
                                               "instance": instance}
                want = templar.template(want)
                if got != want:
                    failures.append(f"{instance}: loader gave\n{json.dumps(got, sort_keys=True)}\n"
                                    f"documented merge is\n{json.dumps(want, sort_keys=True)}")
        if dump:
            Path(dump).write_text(json.dumps(results, indent=1, sort_keys=True))
            print(f"wrote {len(results)} merged configs to {dump}")
            return 0
        unconverted = [app for app, steps in targets.items()
                       if not any(LOADER in json.dumps(t) for t in steps)]
        if unconverted:
            failures.append("load their config by hand instead of " + LOADER + ": "
                            + ", ".join(unconverted))
        for failure in failures:
            print("FAIL", failure)
        if not failures:
            print(f"ok: {len(results)} merged configs match the documented merge")
            print(f"ok: Backup, Remove and Restore match Deploy for {len(CATALOG)} catalog apps")
        return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
