#!/usr/bin/env python3
"""Run tasks/stack/grow-host.yml against fake Proxmox tools (pvesh, qm, pct, docker ...).

Checks: grow, never-shrink, no-op rerun, per-guest-type restart decision, node-capacity
and storage fallback, untagged refusal, plus the grow default per guest type and the
`grow: false` gate in find-or-create-host.yml.

Guards against: the stack host grow task resizing wrongly or not converging on a repeat run.
"""
import json, os, stat, subprocess, tempfile
from pathlib import Path
import yaml

R = Path(__file__).resolve().parent.parent
TASK = R / "ansible/tasks/stack/grow-host.yml"
GIB = 1024 ** 3
FAKE = r"""#!/bin/bash
echo "$(basename "$0") $*" >> "$FAKE_DIR/calls.log"
case "$(basename "$0")" in
  pvesh) f="$FAKE_DIR/$(echo "$2" | tr / _).json"; cat "$f" ;;
  docker) if [ -n "$FAKE_PARTIAL" ] && grep -q "qm start" "$FAKE_DIR/calls.log"; then echo web-1; else printf 'web-1\\nweb-2\\n'; fi
          [ -z "$FAKE_DOCKER_FAIL" ] || exit 1 ;;
  findmnt) [ "$2" = FSTYPE ] && echo ext4 || echo /dev/sda1 ;;
  lsblk) echo sda ;;
  growpart) exit ${FAKE_GROWPART_RC:-0} ;;
esac
exit 0
"""


def run(case, kind, cfg, node=None, storage=None, tags=("_+lab",), have=None, want=None, growpart_rc=0, extra_env=None):
    have = have or {}
    want = want or {"cores": 4, "memory": 8192, "disk_size": 32}
    with tempfile.TemporaryDirectory() as t:
        t = Path(t)
        bindir = t / "bin"
        bindir.mkdir()
        for n in ("pvesh", "qm", "pct", "docker", "growpart", "resize2fs", "xfs_growfs", "findmnt", "lsblk"):
            (bindir / n).write_text(FAKE)
            (bindir / n).chmod(stat.S_IRWXU)
        (t / "calls.log").write_text("")
        (t / "_nodes_pve1_status.json").write_text(json.dumps(
            node or {"memory": {"available": 64 * GIB}, "cpuinfo": {"cpus": 16}}))
        (t / "_nodes_pve1_storage_pool_status.json").write_text(json.dumps(storage or {"avail": 500 * GIB}))
        vmtype = "qemu" if kind == "vm" else "lxc"
        (t / f"_nodes_pve1_{vmtype}_100_config.json").write_text(json.dumps(cfg))
        facts = dict(proxmox_vmid=100, proxmox_node="pve1", proxmox_vmtype=vmtype,
                     proxmox_tags_parsed=list(tags), ansible_connection="local", ansible_become=False)
        play = [{
            "hosts": "localhost", "gather_facts": False,
            "vars": dict(grow_guest_host="stack-x", grow_cores=want["cores"], grow_memory=want["memory"],
                         grow_disk_size=want["disk_size"], homelabinfra_infra={},
                         ansible_python_interpreter="auto_silent"),
            "tasks": [
                {"ansible.builtin.add_host": dict(name="pve1", groups="proxmox_delegates", ansible_connection="local")},
                {"ansible.builtin.add_host": dict(name="stack-x", **facts)},
                {"ansible.builtin.include_tasks": str(TASK)},
                {"ansible.builtin.debug": {"var": "stack_grow_result"}},
            ],
        }]
        path = t / "play.yml"
        path.write_text(yaml.safe_dump(play))
        env = dict(os.environ, PATH=f"{bindir}:{os.environ['PATH']}", FAKE_DIR=str(t), FAKE_GROWPART_RC=str(growpart_rc), **(extra_env or {}))
        p = subprocess.run(["ansible-playbook", "-i", "localhost,", "-c", "local", str(path)],
                           capture_output=True, text=True, cwd=R / "ansible", env=env)
        return p, (t / "calls.log").read_text()


def result(p):
    for line in p.stdout.splitlines():
        if line.strip().startswith("stack_grow_result:"):
            return line.split(":", 1)[1].strip().strip('"')
    return ""


LXC = {"cores": 2, "memory": 2048, "rootfs": "pool:subvol-100-disk-0,size=16G"}
VM = {"cores": 2, "memory": 2048, "scsi0": "pool:vm-100-disk-0,size=16G"}

# LXC grows all three, live, no restart.
p, calls = run("lxc", "lxc", LXC)
assert p.returncode == 0 and result(p) == "grown", p.stdout + p.stderr
assert "pct set 100 --cores 4 --memory 8192" in calls and "pct resize 100 rootfs 32G" in calls, calls
assert "shutdown" not in calls and "qm start" not in calls, calls

# Never shrink: a larger host is untouched, and a mixed host raises only what is short.
big = {"cores": 8, "memory": 16384, "rootfs": "pool:subvol-100-disk-0,size=64G"}
p, calls = run("big", "lxc", big)
assert p.returncode == 0 and result(p) == "unchanged" and "pct set" not in calls and "resize" not in calls, calls
p, calls = run("mixed", "lxc", dict(big, cores=2))
assert "pct set 100 --cores 4 --memory 16384" in calls and "resize" not in calls, calls

# VM: disk-only growth does not restart; cores/memory restart once and check Compose projects.
p, calls = run("vm-disk", "vm", dict(VM, cores=4, memory=8192))
assert result(p) == "grown" and "qm resize 100 scsi0 32G" in calls and "qm set" not in calls, calls
assert "qm shutdown" not in calls and "growpart /dev/sda 1" in calls and "resize2fs /dev/sda1" in calls, calls
p, calls = run("vm", "vm", VM)
assert result(p) == "grown", p.stdout + p.stderr
assert calls.count("qm shutdown 100") == 1 and calls.count("qm start 100") == 1, calls
assert "qm set 100 --cores 4 --memory 8192" in calls and "docker ps" in calls, calls

# Only part of a project returning is a failure; so is a failed pre-restart snapshot,
# which must stop the run before the restart.
p, calls = run("partial", "vm", VM, extra_env={"FAKE_PARTIAL": "1"})
assert p.returncode != 0, p.stdout
p, calls = run("snapshot-fails", "vm", VM, extra_env={"FAKE_DOCKER_FAIL": "1"})
assert p.returncode != 0 and "qm shutdown" not in calls and "qm start" not in calls, calls

# Resize succeeded earlier but the guest step failed: the rerun sees the disk at size and
# still finishes the filesystem. Once converged (growpart exit 1) it reports no change.
done = dict(VM, cores=4, memory=8192, scsi0="pool:vm-100-disk-0,size=32G")
p, calls = run("fs-retry", "vm", done)
assert result(p) == "grown" and "qm resize" not in calls and "resize2fs /dev/sda1" in calls, calls
p, calls = run("fs-converged", "vm", done, growpart_rc=1)
assert result(p) == "unchanged" and "qm shutdown" not in calls, calls

# Node capacity / storage shortfall leaves the guest untouched and says why.
for name, kw, text in (
    ("memory", dict(node={"memory": {"available": 1 * GIB}, "cpuinfo": {"cpus": 16}}), "free memory"),
    ("cpus", dict(node={"memory": {"available": 64 * GIB}, "cpuinfo": {"cpus": 2}}), "CPUs"),
    ("storage", dict(storage={"avail": 1 * GIB}), "storage pool"),
):
    p, calls = run(name, "lxc", LXC, **kw)
    assert p.returncode == 0 and result(p) == "blocked" and text in p.stdout, name + p.stdout + p.stderr
    assert "pct set" not in calls and "pct resize" not in calls, calls

# An untagged host is refused with its VMID.
p, calls = run("untagged", "lxc", LXC, tags=())
assert p.returncode != 0 and "VMID 100" in p.stdout + p.stderr and "pct" not in calls, p.stdout

# Defaults and wiring in the shared stack-host task.
d = yaml.safe_load((R / "ansible/vars/stack-defaults.yml").read_text())
assert d["stack_grow_defaults"] == {"lxc": True, "vm": False}
src = (R / "ansible/tasks/stack/find-or-create-host.yml").read_text()
assert "_stack_sizing.grow | default(_stack_defaults_file.stack_grow_defaults[_stack_sizing.guest_type])" in src
print("stack host grow: ok")
