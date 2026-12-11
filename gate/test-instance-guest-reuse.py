#!/usr/bin/env python3
"""Every app with its own guest finds it again after Remove withdrew its instance tag.

Runs tasks/proxmox/resolve-instance-guest.yml against inventory fixtures, then checks that
each playbook that deploys onto the instance's own guest selects it through that file
instead of an inline tag-group lookup, which cannot see a guest Remove kept.

Checks: `resolve-instance-guest.yml` reuses the one unclaimed same-name guest Remove kept,
refuses ambiguous, wrong-type or claimed guests, and every own-guest playbook selects its
guest through it. Every own-guest provisioning step passes `resolve_guest_own_only`, so a
stack host that still carries the instance tag is never selected as the app's own guest.

Guards against: Deploy not finding the own guest again after Remove withdrew its instance tag;
a switch from a shared Docker stack to the app's own guest (Caddy or PBS native, Ollama,
ComfyUI or Home Assistant on their own VM) reusing the stack host as that guest.
"""

import os
import copy
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

import yaml


ROOT = Path(__file__).resolve().parent.parent
RESOLVER = ROOT / "ansible/tasks/proxmox/resolve-instance-guest.yml"
# Steps that provision the instance's own guest. Each selects it with resolve_guest_own_only.
OWN_GUEST_CALLERS = [
    ROOT / "ansible/roles/_template-native/tasks/provision.yml",
    ROOT / "ansible/roles/pbs/tasks/provision-native.yml",
    ROOT / "ansible/tasks/proxmox/provision-app-vm.yml",
]
APP_PLAYBOOKS = ROOT / "ansible/playbooks/apps"
ANSIBLE_PLAYBOOK = os.environ.get("GATE_ANSIBLE_PLAYBOOK") or shutil.which("ansible-playbook")
# An inline own-guest lookup: `_<something>existing_hosts` straight from the tag group.
INLINE_LOOKUP = re.compile(r"existing_hosts\W+\{\{\s*groups\[tag_group_name\]")


def guest(name="ntfy", vmtype="lxc", tags=None):
    return {
        "proxmox_name": name,
        "proxmox_vmtype": vmtype,
        "proxmox_vmid": 402,
        "proxmox_node": "pve-a",
        "proxmox_tags_parsed": tags if tags is not None else ["_+lab", "_-debian"],
    }


def resolver_includes(path):
    """Every task in a task file or playbook that includes resolve-instance-guest.yml."""
    found = []

    def walk(tasks):
        for task in tasks or []:
            if not isinstance(task, dict):
                continue
            for key in ("block", "rescue", "always", "pre_tasks", "tasks", "post_tasks"):
                walk(task.get(key))
            target = task.get("ansible.builtin.include_tasks", "")
            if isinstance(target, str) and target.endswith("resolve-instance-guest.yml"):
                found.append(task)

    walk(yaml.safe_load(path.read_text(encoding="utf-8")))
    return found


def run_case(guests, expected=None, failure=None, guest_type="", native_guard=False, maintenance=False,
             caller=None, app_defaults=None, app_config=None):
    assert ANSIBLE_PLAYBOOK, "ansible-playbook executable is not configured"
    provision = yaml.safe_load(
        (ROOT / "ansible/roles/_template-native/tasks/provision.yml").read_text()
    )
    keep_node = next(task for task in provision if task["name"] ==
                     "Native guest | Keep the existing host's node for downstream operations")
    reuse = next(task for task in provision if task["name"] ==
                 "Native guest | Reuse the existing host")
    guard = next(task for task in provision if task["name"] ==
                 "Native guest | Refuse a shared or template guest")
    with tempfile.TemporaryDirectory(prefix="homelab-instance-guest.") as directory:
        root = Path(directory)
        tagged = {
            host: None for host, values in guests.items()
            if "_ntfy" in values["proxmox_tags_parsed"]
        }
        inventory = {
            "all": {
                "vars": {"homelabinfra_proxmox_inventory_complete": True},
                "hosts": {"localhost": {"ansible_connection": "local"}},
                "children": {
                    "lab_managed": {"hosts": guests},
                    # tag-group.yml's group name for `_ntfy`
                    "lab_app_ntfy": {"hosts": tagged},
                },
            }
        }
        (root / "inventory.yml").write_text(yaml.safe_dump(inventory), encoding="utf-8")
        variables = {
            "resolve_guest_instance": "ntfy",
            "instance": "ntfy",
            "_native_guest_guest_type": guest_type or "lxc",
            "app_config": app_config or {},
            "_app_defaults": {"ntfy_defaults": app_defaults or {}},
            "homelabinfra_config": {"ansible": {"ssh_user": "root"},
                                    "proxmox": {"node": "pve-b", "storage": "keep-storage"}},
        }
        if guest_type:
            variables["resolve_guest_type"] = guest_type
        resolve_task = {"ansible.builtin.include_tasks": str(RESOLVER)}
        if maintenance:
            targets = yaml.safe_load((ROOT / "ansible/tasks/maintenance/resolve-app-target.yml").read_text())
            resolve_task = copy.deepcopy(next(t for t in targets if t["name"] ==
                                             "Resolve app target | Resolve the native instance's owned guest"))
            resolve_task["ansible.builtin.include_tasks"] = str(RESOLVER)
            variables.update(_rat_kind="native", _rat_instance="ntfy",
                             app_config={"proxmox": {"guest_type": guest_type}})
        if caller is not None:
            resolve_task = copy.deepcopy(caller)
            resolve_task["ansible.builtin.include_tasks"] = str(RESOLVER)
            variables.update(instance="ntfy", _native_guest_guest_type=guest_type or "vm")
        (root / "resolve.yml").write_text(yaml.safe_dump([{
            "hosts": "localhost",
            "gather_facts": False,
            "vars": variables,
            "tasks": [
                resolve_task,
                {"ansible.builtin.assert": {"that": [f"resolve_guest_hosts == {expected!r}"]}},
                {"ansible.builtin.set_fact": {"_existing_hosts": "{{ resolve_guest_hosts }}"}},
                *([guard] if native_guard else []),
                keep_node,
                reuse,
                {"ansible.builtin.assert": {"that": [
                    "groups.get('deploy_ntfy', []) == resolve_guest_hosts",
                ]}},
                {"ansible.builtin.assert": {"that": [
                    "homelabinfra_config.proxmox.node == "
                    "('pve-a' if resolve_guest_hosts | length > 0 else 'pve-b')",
                    "homelabinfra_config.proxmox.storage == 'keep-storage'",
                ]}},
            ],
        }]), encoding="utf-8")
        result = subprocess.run(
            [ANSIBLE_PLAYBOOK, "-i", str(root / "inventory.yml"), str(root / "resolve.yml")],
            env=os.environ | {"ANSIBLE_STDOUT_CALLBACK": "default", "ANSIBLE_NOCOLOR": "1"},
            text=True, capture_output=True, check=False,
        )
        # The repository's callback wraps long messages; compare whitespace-normalized text.
        output = " ".join((result.stdout + result.stderr).split())
        if failure is not None:
            assert result.returncode != 0 and failure in output, output
        else:
            assert result.returncode == 0, output


def check_resolver():
    # Day-2 actions must select the same dedicated guest as Deploy after a method
    # switch, even while the old Docker stack and Kubernetes nodes retain app tags.
    for guest_type, vmtype in [("lxc", "lxc"), ("vm", "qemu")]:
        run_case({
            "ntfy": guest(vmtype=vmtype, tags=["_+lab", "_ntfy"]),
            "stack-media": guest("stack-media", tags=["_+lab", "_ntfy", "_.stack+media"]),
            "k3s-1": guest("k3s-1", vmtype="qemu", tags=["_+lab", "_ntfy", "_.cluster+k3s"]),
        }, ["ntfy"], guest_type=guest_type, maintenance=True)
    run_case({"ntfy": guest(tags=["_+lab", "_ntfy"])}, ["ntfy"])
    run_case({"ntfy": guest()}, ["ntfy"])
    run_case({"ntfy": guest()}, ["ntfy"], guest_type="lxc")
    # A Kubernetes app record tags every cluster VM with _<instance>. Switching back to
    # the native LXC must ignore those tagged VMs and still reuse its exact-name LXC.
    run_case({
        "k3s-1": guest("k3s-1", vmtype="qemu", tags=["_+lab", "_ntfy"]),
        "ntfy": guest(),
    }, ["ntfy"], guest_type="lxc")
    run_case({
        "k3s-1": guest("k3s-1", vmtype="qemu", tags=["_+lab", "_ntfy"]),
        "ntfy": guest(tags=["_+lab", "_ntfy"]),
    }, ["ntfy"], guest_type="lxc")
    run_case({
        "k3s-1": guest("k3s-1", vmtype="qemu", tags=["_+lab", "_ntfy"]),
        "ntfy": guest(tags=["_+lab", "_ntfy"]),
    }, ["k3s-1"], guest_type="vm")
    run_case({
        "k3s-1": guest("k3s-1", vmtype="qemu", tags=["_+lab", "_ntfy"]),
        "ntfy": guest(tags=["_+lab", "_ntfy"]),
    }, failure="Multiple guests match the instance or stack tag")
    run_case({
        "k3s-1": guest("k3s-1", vmtype="qemu", tags=["_+lab", "_ntfy"]),
    }, [], guest_type="lxc")
    run_case({"other": guest("ntfy-other")}, [])
    run_case({"ntfy-a": guest(), "ntfy-b": guest()}, failure="Multiple _+lab guests are named ntfy")
    run_case({"ntfy": guest(vmtype="qemu")}, failure="Refusing to adopt it", guest_type="lxc")
    run_case({"ntfy": guest(tags=["_+lab", "_another-app"])}, failure="Refusing to adopt it")
    run_case({"ntfy": guest(tags=["_+lab", "_.stack+media"])}, failure="Refusing to adopt it")
    # Device provenance is compatible with a dedicated native guest. It must not
    # hide a topology tag, including one a future platform feature introduces.
    device_tags = ["_+lab", "_ntfy", "_.dev+dev-dri-renderd128"]
    run_case({"ntfy": guest(tags=device_tags)}, ["ntfy"], native_guard=True)
    retained_tags = ["_+lab", "_.dev+dev-dri-renderd128"]
    run_case({"ntfy": guest(tags=retained_tags)}, ["ntfy"], native_guard=True)
    for claim in ("_another-app", "_.shared", "_.template", "_.stack+media", "_.cluster+k3s", "_.future"):
        run_case({"ntfy": guest(tags=retained_tags + [claim])},
                 failure="Refusing to adopt it", native_guard=True)
    for topology in ("_.shared", "_.template", "_.stack+media", "_.cluster+k3s", "_.future"):
        run_case({"ntfy": guest(tags=device_tags + [topology])}, ["ntfy"],
                 failure="Native applications require a dedicated owned guest", native_guard=True)


    declared = {"proxmox": {"tags": ["_+lab", "_-debian", "_.shared"]}}
    run_case({"ntfy": guest(tags=device_tags + ["_.shared"])}, ["ntfy"],
             native_guard=True, app_defaults=declared)
    # Instance overrides cannot turn an undeclared marker into an app capability.
    run_case({"ntfy": guest(tags=device_tags + ["_.shared"])}, ["ntfy"],
             failure="Native applications require a dedicated owned guest", native_guard=True,
             app_config=declared)
    run_case({"ntfy": guest(tags=device_tags + ["_.shared", "_another-app"])}, ["ntfy"],
             failure="Native applications require a dedicated owned guest", native_guard=True,
             app_defaults=declared)
    for forbidden in ("_.stack+media", "_.cluster+k3s", "_.template", "_.template+debian"):
        run_case({"ntfy": guest(tags=device_tags + [forbidden])}, ["ntfy"],
                 failure="Native applications require a dedicated owned guest", native_guard=True,
                 app_defaults={"proxmox": {"tags": [forbidden]}})
    run_case({"ntfy": guest(tags=device_tags + ["_.shared", "_.future"])}, ["ntfy"],
             failure="Native applications require a dedicated owned guest", native_guard=True,
             app_defaults=declared)


def check_own_guest_callers():
    # A shared stack VM still tagged _ntfy after a switch to the app's own guest: the
    # own-guest step finds no guest and creates one, and finds the own guest beside it.
    stack = guest("stack-media", vmtype="qemu", tags=["_+lab", "_-docker", "_ntfy", "_.stack+media"])
    for path in OWN_GUEST_CALLERS:
        includes = resolver_includes(path)
        assert includes, f"{path.relative_to(ROOT)} no longer selects its guest with the resolver"
        for task in includes:
            assert (task.get("vars") or {}).get("resolve_guest_own_only") is True, (
                f"{path.relative_to(ROOT)}: {task.get('name')} must pass resolve_guest_own_only: true"
            )
            run_case({"stack-media": stack}, [], caller=task)
            run_case({"stack-media": stack, "ntfy": guest(vmtype="qemu", tags=["_+lab", "_ntfy"])},
                     ["ntfy"], caller=task)


def check_playbooks_use_it():
    users = []
    for playbook in sorted(APP_PLAYBOOKS.glob("*.yml")):
        text = playbook.read_text(encoding="utf-8")
        if "import_playbook: deploy.yml" in text:  # a shim: deploy.yml provisions
            text += (APP_PLAYBOOKS / "deploy.yml").read_text(encoding="utf-8")
        assert not INLINE_LOOKUP.search(text), (
            f"{playbook.relative_to(ROOT)}: select the instance's own guest with "
            "tasks/proxmox/resolve-instance-guest.yml, which also finds a guest Remove kept"
        )
        if "tasks_from: provision-vm" in text:
            role = playbook.stem
            text += (ROOT / f"ansible/roles/{role}/tasks/provision-vm.yml").read_text()
        native_file = ROOT / f"ansible/roles/{playbook.stem}/tasks/provision-native.yml"
        if f"roles/{playbook.stem}/tasks/provision-native.yml" in text:
            text += native_file.read_text()
        if "name: _template-native" in text:
            text += (ROOT / "ansible/roles/_template-native/tasks/provision.yml").read_text()
        if "tasks/proxmox/resolve-instance-guest.yml" in text:
            users.append(playbook.stem)
    assert {"caddy", "ntfy", "vaultwarden", "ollama", "comfyui", "postgresql", "mariadb"} <= set(users), users


def main():
    check_resolver()
    check_own_guest_callers()
    check_playbooks_use_it()
    print("Instance guest reuse: shared resolver cases, own-guest steps skip stack hosts, "
          "and every own-guest playbook uses it")


if __name__ == "__main__":
    main()
