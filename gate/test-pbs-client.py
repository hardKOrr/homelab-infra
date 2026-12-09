#!/usr/bin/env python3
"""Exercise the shared PBS client task files against a fake client.

The production files under ansible/tasks/backup/ run unchanged, except that the PBS target
lookup is replaced by fixed facts. Fake `docker`, `unshare`, `mount` and
`proxmox-backup-client` executables on PATH record every call, so the test proves:
- both runtimes put /tmp on a bounded tmpfs and run every client call with its cache there;
- the Docker runtime uses a prebuilt client without installing packages;
- an extra mount puts a host directory inside an archive in both runtimes;
- a backup names its point by the chosen UTC time, verifies the archives, keeps two
  points and proves the previous point survived pruning;
- preview with a point runs the client (archive check, index download, catalog read)
  and extracts nothing; overwrite extracts every archive into its staging path;
- a lab without PBS, a point outside the source group and keep_last below 2 fail before
  the client runs; a pre-restore point without the archives fails before any extract;
- every role restore that stops its application before extracting first runs the shared
  preview on every restore, so those failures happen while the application still serves.

Guards against: a backup or restore client call running without its bounded tmpfs, cache or required guards.
"""

import json
import time
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path
from types import SimpleNamespace

from ansible.modules.apt_repository import SourcesList
from jinja2 import Template

import yaml

repo = Path(__file__).resolve().parents[1]
ansible = Path.home() / ".venvs/homelab-ansible/bin/ansible-playbook"
pins = yaml.safe_load((repo / "ansible/vars/pbs-client.yml").read_text())["pbs_client_defaults"]
# Ansible's apt_repository writer terminates each entry with a newline. Match it so adding
# another repository (for a native database client) leaves PBS Deploy converged.
install_tasks = yaml.safe_load((repo / "ansible/tasks/backup/pbs-client-install.yml").read_text())
source_task = next(t for t in install_tasks if t["name"].endswith("Configure the signed client repository"))
with tempfile.TemporaryDirectory() as source_dir:
    source_file = Path(source_dir) / "pbs.list"
    content = Template(source_task["ansible.builtin.copy"]["content"], keep_trailing_newline=True).render(
        _pbs_client_install_pin={"keyring": "/usr/share/keyrings/pbs.gpg"},
        _pbs_client_install={"repository": "https://download.proxmox.com/debian/pbs-client", "component": "main"},
        _pbs_client_install_suite="trixie")
    source_file.write_text(content)
    sources = SourcesList.__new__(SourcesList)
    sources.module = SimpleNamespace(atomic_move=os.replace)
    sources.files, sources.files_mapping, sources.new_repos = {}, {}, set()
    sources.load(str(source_file))
    sources.save()
    assert source_file.read_text() == content, "apt_repository rewrites the PBS repository entry"

FAKE_CLIENT = r'''#!/usr/bin/env python3
import json, os, sys, time
root = os.environ["PBS_TEST_ROOT"]
state_file = os.path.join(root, "pbs.json")
state = json.load(open(state_file)) if os.path.exists(state_file) else {}
args = sys.argv[1:]
home = os.environ.get("HOME", "")
with open(os.path.join(root, "client.log"), "a") as log:
    log.write(json.dumps({"args": args, "home": home,
                          "cache": os.environ.get("XDG_CACHE_HOME", ""),
                          "password": bool(os.environ.get("PBS_PASSWORD"))}) + "\n")
assert os.environ.get("PBS_PASSWORD") and os.environ.get("PBS_REPOSITORY"), "credentials missing"
assert home.startswith(os.path.join(root, "tmp") + "/"), f"HOME {home} is not on the tmpfs"

def point(group, t):
    return group + "/" + time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))

def find(p):
    group = p.rsplit("/", 1)[0]
    for snap in state.get(group, []):
        if point(group, snap["time"]) == p:
            return snap
    print(f"snapshot {p} does not exist", file=sys.stderr)
    sys.exit(2)

def save():
    json.dump(state, open(state_file, "w"))

if args[:2] == ["snapshot", "list"]:
    snaps = state.get(args[2], [])
    if "json" in args:
        print(json.dumps([{"backup-time": s["time"], "backup-id": args[2]} for s in snaps]))
    else:
        for s in snaps:
            print(point(args[2], s["time"]))
elif args[:2] == ["snapshot", "files"]:
    snap = find(args[2])
    print(json.dumps([{"filename": f} for f in snap["files"]]))
elif args[0] == "backup":
    backup_id = args[args.index("--backup-id") + 1]
    t = int(args[args.index("--backup-time") + 1])
    files = ["index.json.blob", "catalog.pcat1.didx"]
    for spec in args[1:]:
        if spec.startswith("--"):
            break
        name, path = spec.split(":", 1)
        assert os.path.isdir(path), f"{path} missing"
        files.append(name + ".didx")
    group = "host/" + backup_id
    state.setdefault(group, []).append({"time": t, "files": files, "args": args})
    save()
elif args[0] == "prune":
    keep = int(args[args.index("--keep-last") + 1])
    if os.environ.get("PBS_TEST_CASE") == "prune-everything-old":
        keep = 1
    state[args[1]] = sorted(state.get(args[1], []), key=lambda s: s["time"])[-keep:]
    save()
elif args[0] == "restore":
    snap = find(args[1])
    name, dest = args[2], args[3]
    if name == "index.json":
        open(dest, "w").write(json.dumps({"files": snap["files"]}))
    else:
        assert name + ".didx" in snap["files"], f"{name} not in point"
        assert os.path.isdir(dest), f"staging {dest} missing"
        open(os.path.join(dest, "restored-" + name), "w").write(" ".join(args[4:]))
elif args[:2] == ["catalog", "dump"]:
    find(args[2])
    print("d ./")
else:
    print("unexpected client call " + " ".join(args), file=sys.stderr)
    sys.exit(9)
'''

# Both fakes run the shared script's client stage on this machine: /tmp inside it becomes
# the test's tmp directory, and the Docker stage's apt install block (which needs root) is
# checked, then dropped.
FAKE_RUNTIME = r'''#!/usr/bin/env python3
import json, os, re, subprocess, sys
root = os.environ["PBS_TEST_ROOT"]
runtime = os.path.basename(sys.argv[0])
args = sys.argv[1:]
open(os.path.join(root, runtime + ".log"), "a").write(json.dumps(args) + "\n")
if runtime == "docker" and args[:2] == ["image", "inspect"]:
    sys.exit(1 if os.environ.get("PBS_TEST_CASE") == "missing-image" else 0)
if runtime == "docker":
    tmpfs = [args[i + 1] for i, a in enumerate(args) if a == "--tmpfs"]
    assert any(t.startswith("/tmp:") and "size=" in t for t in tmpfs), f"no bounded /tmp tmpfs: {tmpfs}"
else:
    assert args[:5] == ["--mount", "--propagation", "private", "--", "/bin/bash"], args
shell = args.index("/bin/bash")
script, request = args[shell + 1], args[shell + 2:]
if runtime == "docker":
    assert f"--volume={script}:{script}:ro" in args, "the script is not mounted into the container"
body = open(script).read()
if runtime == "docker":
    assert "apt-get" not in body and "curl -fsSL" not in body
    assert "--pull=never" in args
body = re.sub(r"(?<![\w/.])/tmp(?=[/\s])", os.path.join(root, "tmp"), body)
stage = os.path.join(root, runtime + "-stage.sh")
open(stage, "w").write(body)
sys.exit(subprocess.run(["/bin/bash", stage] + request).returncode)
'''

FAKE_MOUNT = r'''#!/bin/sh
printf '%s\n' "$*" >> "$PBS_TEST_ROOT/mount.log"
'''

STUB_TARGET = """\
- name: Stub PBS target
  ansible.builtin.set_fact:
    k8s_pbs_available: "{{ gate_pbs_available | default(true) }}"
    k8s_pbs_repository: gate@pbs.example.invalid:store
    k8s_pbs_fingerprint: "00:11"
    k8s_pbs_password: gate-only-secret
"""


def build_tree(root):
    """Copy the production task files beside a stubbed PBS target lookup."""
    tasks = root / "ansible/tasks"
    (tasks / "backup").mkdir(parents=True)
    (root / "ansible/vars").mkdir(parents=True)
    for source in (repo / "ansible/tasks/backup").glob("pbs-client*.yml"):
        shutil.copy(source, tasks / "backup" / source.name)
    (tasks / "backup/scripts").mkdir()
    shutil.copy(repo / "ansible/tasks/backup/scripts/pbs-client.sh", tasks / "backup/scripts")
    (tasks / "register-secret.yml").write_text("---\n- ansible.builtin.meta: noop\n")  # masking is the callback's job
    shutil.copy(repo / "ansible/vars/pbs-client.yml", root / "ansible/vars")
    (tasks / "backup/resolve-pbs-target.yml").write_text(STUB_TARGET)
    bin_dir = root / "bin"
    bin_dir.mkdir()
    for name, body in [("proxmox-backup-client", FAKE_CLIENT), ("docker", FAKE_RUNTIME),
                       ("unshare", FAKE_RUNTIME), ("mount", FAKE_MOUNT)]:
        (bin_dir / name).write_text(body)
        (bin_dir / name).chmod(0o755)
    for directory in ["tmp", "data/app", "data/cache", "stage/data", "stage/cache"]:
        (root / directory).mkdir(parents=True, exist_ok=True)


def run(root, task_file, variables, case=""):
    playbook = root / "play.yml"
    playbook.write_text(yaml.safe_dump([{
        "hosts": "localhost",
        "gather_facts": False,
        "vars": {"homelabinfra_no_log": False, "instance": "gate-app", "app_config": {"backup": {"retention_days": 7}}},
        "tasks": [{"ansible.builtin.include_tasks": str(root / "ansible/tasks/backup" / task_file),
                   "vars": variables}],
    }]))
    env = os.environ | {
        "PATH": f"{root / 'bin'}{os.pathsep}{os.environ['PATH']}",
        "PBS_TEST_ROOT": str(root),
        "PBS_TEST_CASE": case,
        "ANSIBLE_NOCOLOR": "1",
        "ANSIBLE_STDOUT_CALLBACK": "default",
        "ANSIBLE_DISPLAY_OK_HOSTS": "1",
    }
    return subprocess.run([str(ansible), "-i", "localhost,", "-c", "local", str(playbook)],
                          cwd=root, env=env, capture_output=True, text=True)


def calls(root):
    log = root / "client.log"
    return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


def reset_logs(root):
    for name in ["client.log", "docker.log", "unshare.log", "mount.log"]:
        (root / name).unlink(missing_ok=True)


def check_roles_verify_before_stop():
    """A restore that stops its application before extracting must first verify the point.

    Every role restore extracts through the shared restore swap, which extracts while the
    application still serves and stops it only afterwards. A role that extracts on its own
    and stops first must preview the point before the stop.
    """
    def walk(tasks):
        for task in tasks or []:
            yield task
            # Only the block runs in order; rescue and always are failure paths.
            yield from walk(task.get("block"))

    def stops(task):
        for module in ["community.docker.docker_compose_v2", "ansible.builtin.systemd_service",
                       "ansible.builtin.systemd"]:
            if (task.get(module) or {}).get("state") == "stopped":
                return True
        return False

    def shared_restore(task):
        return str(task.get("ansible.builtin.include_tasks", "")).endswith("pbs-client-restore.yml")

    swap = repo / "ansible/tasks/recovery/restore-swap.yml"
    checked = []
    for path in [swap, *sorted((repo / "ansible/roles").glob("*/tasks/*.yml"))]:
        if "pbs-client-restore.yml" not in path.read_text():
            continue
        tasks = list(walk(yaml.safe_load(path.read_text())))
        # An extract names a staging path for its archives; a preview names only archives.
        extract = next((i for i, t in enumerate(tasks) if shared_restore(t)
                        and "'path'" in str(t["vars"]["pbs_client_archives"])
                        .replace('"path"', "'path'")), None)
        stop = next((i for i, t in enumerate(tasks) if stops(t)), None)
        if path == swap:
            assert extract is not None and stop is not None and extract < stop, \
                "the restore swap extracts the point before it stops the application"
            checked.append(path)
            continue
        if extract is None or stop is None or stop > extract:
            continue
        checked.append(path)
        assert any(shared_restore(t) and t["vars"].get("pbs_client_overwrite") is False
                   and "when" not in t for t in tasks[:stop]), (
            f"{path.relative_to(repo)} stops its application before the shared PBS restore "
            "checks the point; run the preview (pbs_client_overwrite: false) on every restore first")
    assert swap in checked, "the check must reach the restore swap's extract and stop"


def check_backup_service_restart():
    """Compose backups preserve stopped services; native restart keeps its existing filter."""
    tasks = yaml.safe_load((repo / "ansible/tasks/backup/pbs-client-backup.yml").read_text())
    probe = next(t for t in tasks if t["name"].endswith("Read which Compose services are running"))
    block = next(t for t in tasks if "always" in t)
    assert tasks.index(probe) < tasks.index(block)
    assert "failed_when" not in probe and not probe.get("ignore_errors", False)
    assert probe["changed_when"] is False
    assert "'--status', 'running'" in probe["ansible.builtin.command"]["argv"]
    restart = block["always"][0]
    module = restart["community.docker.docker_compose_v2"]
    assert module["services"] == "{{ _pbs_backup_compose_state.stdout_lines | default([]) | intersect(_pbs_backup_services) }}"
    assert module["dependencies"] is False
    assert "_pbs_backup_compose_state.stdout_lines | default([]) | intersect(_pbs_backup_services) | length > 0" in restart["when"]
    native = block["always"][1]
    assert native["ansible.builtin.systemd_service"] == {"name": "{{ item.item }}", "state": "started"}
    assert native["loop"] == "{{ _pbs_backup_service_state.results | default([]) }}"
    assert native["when"] == "item.rc | default(1) == 0"


def expect(result, ok, label):
    if (result.returncode == 0) != ok:
        sys.stderr.write(result.stdout + result.stderr)
        raise AssertionError(f"{label}: expected {'success' if ok else 'failure'}")


def main():
    check_roles_verify_before_stop()
    check_backup_service_restart()
    assert pins["suites"]["bookworm"]["version"] and pins["suites"]["trixie"]["version"]
    assert pins["tmpfs_size"]
    # The shared code refuses paths under /tmp, where its own tmpfs goes.
    with tempfile.TemporaryDirectory(dir="/var/tmp") as tmp:
        root = Path(tmp)
        build_tree(root)
        archives = [{"name": "data.pxar", "path": str(root / "data/app")},
                    {"name": "cache.pxar", "path": str(root / "data/cache")}]
        state = root / "pbs.json"

        for runtime in ["native", "docker"]:
            state.unlink(missing_ok=True)
            reset_logs(root)
            backup = {"pbs_client_runtime": runtime, "pbs_client_archives": archives,
                      "pbs_client_backup_args": ["--exclude", "/logs"]}
            for attempt in range(3):
                expect(run(root, "pbs-client-backup.yml", backup), True, f"{runtime} backup {attempt}")
            points = json.loads(state.read_text())["host/gate-app"]
            assert len(points) == 2, f"{runtime}: keep-last 2 should leave two points: {points}"
            backup_call = next(c for c in calls(root) if c["args"][0] == "backup")
            assert "--backup-time" in backup_call["args"] and "/logs" in backup_call["args"]
            prune = next(c for c in calls(root) if c["args"][0] == "prune")["args"]
            assert prune[prune.index("--keep-last") + 1] == "2"
            assert prune[prune.index("--keep-daily") + 1] == "7"
            assert all(c["cache"].startswith(str(root / "tmp") + "/") for c in calls(root))
            if runtime == "native":
                mounts = (root / "mount.log").read_text()
                assert "-t tmpfs" in mounts and "size=" + pins["tmpfs_size"] in mounts, mounts
                assert (root / "unshare.log").exists() and not (root / "docker.log").exists()
            else:
                assert (root / "docker.log").exists() and not (root / "unshare.log").exists()
                docker = next(json.loads(line) for line in (root / "docker.log").read_text().splitlines() if json.loads(line)[0] == "run")
                assert pins["image"].format(suite=pins["suite"], version=pins["suites"][pins["suite"]]["version"]) in docker
                assert f"--volume={root / 'data/app'}:{root / 'data/app'}:ro" in docker

            newest = sorted(points, key=lambda p: p["time"])[-1]["time"]
            snapshot = "host/gate-app/" + time.strftime(
                "%Y-%m-%dT%H:%M:%SZ", time.gmtime(newest))
            stage = [{"name": "data.pxar", "path": str(root / "stage/data")},
                     {"name": "cache.pxar", "path": str(root / "stage/cache")}]

            reset_logs(root)
            # A preview names the archives only; it has no staging paths.
            preview = {"pbs_client_runtime": runtime,
                       "pbs_client_archives": [{"name": "data.pxar"}, {"name": "cache.pxar"}],
                       "pbs_client_snapshot": snapshot, "pbs_client_overwrite": False}
            expect(run(root, "pbs-client-restore.yml", preview), True, f"{runtime} preview")
            verbs = [" ".join(c["args"][:2]) for c in calls(root)]
            assert "snapshot files" in verbs and "catalog dump" in verbs, verbs
            assert any(c["args"][:3] == ["restore", snapshot, "index.json"] for c in calls(root))
            assert not list((root / "stage/data").iterdir()), "preview extracted data"

            reset_logs(root)
            listing = {"pbs_client_runtime": runtime, "pbs_client_archives": stage,
                       "pbs_client_overwrite": False}
            result = run(root, "pbs-client-restore.yml", listing)
            expect(result, True, f"{runtime} list")
            assert snapshot in result.stdout

            reset_logs(root)
            overwrite = preview | {"pbs_client_overwrite": True, "pbs_client_archives": stage,
                                   "pbs_client_restore_args": ["--ignore-ownership", "true"]}
            expect(run(root, "pbs-client-restore.yml", overwrite), True, f"{runtime} overwrite")
            restored = (root / "stage/data/restored-data.pxar").read_text()
            assert restored == "--ignore-ownership true", restored
            assert (root / "stage/cache/restored-cache.pxar").exists()
            for path in (root / "stage").glob("*/*"):
                path.unlink()

        reset_logs(root)
        foreign = {"pbs_client_runtime": "native", "pbs_client_archives": archives,
                   "pbs_client_snapshot": "host/other-app/2026-01-01T00:00:00Z",
                   "pbs_client_overwrite": False}
        expect(run(root, "pbs-client-restore.yml", foreign), False, "foreign point")
        assert not calls(root), "a point outside the group must fail before the client runs"

        reset_logs(root)
        pbs = json.loads(state.read_text())
        pbs["host/gate-target"] = [{"time": 1767225600, "files": ["index.json.blob"]}]
        state.write_text(json.dumps(pbs))
        safety_lacks_archive = overwrite | {
            "pbs_client_runtime": "native",
            "pbs_client_pre_restore_point": "host/gate-target/2026-01-01T00:00:00Z",
            "pbs_client_pre_restore_backup_id": "gate-target"}
        result = run(root, "pbs-client-restore.yml", safety_lacks_archive)
        expect(result, False, "pre-restore point without the archives")
        assert "lacks data.pxar" in result.stdout + result.stderr
        assert not any(c["args"][0] == "restore" for c in calls(root))
        assert not list((root / "stage/data").iterdir()), "extracted despite a bad pre-restore point"

        reset_logs(root)
        for task_file in ["pbs-client-backup.yml", "pbs-client-restore.yml"]:
            result = run(root, task_file, {"pbs_client_runtime": "native", "pbs_client_archives": archives,
                                           "gate_pbs_available": False})
            expect(result, False, f"{task_file} without PBS")
            assert "No usable PBS" in result.stdout + result.stderr
        assert not calls(root), "a lab without PBS must fail before the client runs"

        reset_logs(root)
        result = run(root, "pbs-client-backup.yml", {
            "pbs_client_runtime": "docker", "pbs_client_archives": archives,
            "pbs_client_stop_services": ["app"], "pbs_client_compose_project": str(root)}, case="missing-image")
        expect(result, False, "missing image before stop")
        message = " ".join(result.stdout.split())
        assert "Missing PBS client image" in message and "Deploy App" in message, result.stdout + result.stderr
        docker_calls = [json.loads(line) for line in (root / "docker.log").read_text().splitlines()]
        assert all(call[:2] == ["image", "inspect"] for call in docker_calls), docker_calls
        assert not calls(root)

        short = {"pbs_client_runtime": "native", "pbs_client_archives": archives,
                 "pbs_client_keep_last": 1}
        expect(run(root, "pbs-client-backup.yml", short), False, "keep_last 1")
        assert not calls(root)

        # One archive can hold several host directories: each appears at its target inside
        # the archive path, bind-mounted privately (native) or as a container mount (docker).
        combined, extra = root / "data/combined", root / "data/extra"
        (combined / "inner").mkdir(parents=True)
        extra.mkdir()
        for runtime in ["native", "docker"]:
            reset_logs(root)
            nested = {"pbs_client_runtime": runtime,
                      "pbs_client_archives": [{"name": "data.pxar", "path": str(combined)}],
                      "pbs_client_backup_args": ["--all-file-systems", "true"],
                      "pbs_client_backup_mounts": [{"path": str(extra), "target": str(combined / "inner")}]}
            expect(run(root, "pbs-client-backup.yml", nested), True, f"{runtime} nested mount")
            if runtime == "native":
                mounts = (root / "mount.log").read_text()
                assert f"--bind {extra} {combined / 'inner'}" in mounts, mounts
                assert f"-o remount,bind,ro {combined / 'inner'}" in mounts, mounts
            else:
                docker = next(json.loads(line) for line in (root / "docker.log").read_text().splitlines() if json.loads(line)[0] == "run")
                assert f"--volume={extra}:{combined / 'inner'}:ro" in docker, docker
        reset_logs(root)
        outside = nested | {"pbs_client_backup_mounts": [{"path": str(extra), "target": str(root / "stage/data")}]}
        expect(run(root, "pbs-client-backup.yml", outside), False, "mount target outside the archive")
        assert not calls(root), "a mount outside every archive must fail before the client runs"

        staged_in_tmp = {"pbs_client_runtime": "native",
                         "pbs_client_archives": [{"name": "data.pxar", "path": "/tmp/stage"}]}
        expect(run(root, "pbs-client-backup.yml", staged_in_tmp), False, "path under /tmp")

        state.unlink(missing_ok=True)
        backup = {"pbs_client_runtime": "native", "pbs_client_archives": archives}
        expect(run(root, "pbs-client-backup.yml", backup), True, "first point")
        result = run(root, "pbs-client-backup.yml", backup, case="prune-everything-old")
        expect(result, False, "prune removed the previous point")
        assert "pruning removed the previous point" in result.stdout + result.stderr
        assert "gate-only-secret" not in result.stdout + result.stderr

    print("pbs client: tmpfs, prebuilt image, identity, preview and verify-before-stop checks passed")


if __name__ == "__main__":
    main()
