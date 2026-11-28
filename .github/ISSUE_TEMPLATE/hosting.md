---
name: Hosting methods
about: An app runs on each hosting method it lacks, one method at a time, and passes its recovery drill on each
title: "<App> runs on its remaining hosting methods"
---

<!--
Fill in <app> (catalog ID), <App> (display name) and <default method> (the method the app's
defaults use today). Public text uses the placeholders in docs/lab-placeholders.md. After
creating the issue, add a blocked-by link to each issue it must wait for. A new issue in
Todo is ready for the watcher; move it to Backlog to hold it.

One issue covers every method the app still lacks. Sets run top to bottom, so a method's
code set and its drill sets finish before the next method starts. To change the order, move
the rows and their sections together.

Delete each set row and its section for a method or guest type that doesn't apply: one the
app's defaults already list in `hosting.supported`, or one that is out of scope. Leave ao
Operation and ao Review blank for the project default, and leave Task blank: the watcher
creates one Task sub-issue per row when it admits the issue, fills the column in, and keeps
this table as the plan. Each `###` heading must match its row's Summary exactly.

Kubernetes: keep the media-share requirement only for an app that mounts NFS media or
download shares, and the device requirement only for an app that needs a GPU or another
device (Frigate, Jellyfin, Plex, Emby, Immich, Ollama, ComfyUI), with <device> naming it.
Native: fill in <install> (the upstream project's documented install for a Linux host
without containers: its package repository, or its release binary or archive, with a link)
and <version> (the version the current image uses).
An app-specific check becomes one extra requirement in the drill set it concerns.
-->

**Outcome:** <App> runs on each hosting method it lacks and passes its recovery drill on each. Its default stays <default method>.

**Lab work:** yes. Read `$HOMELAB_LAB_DIR/README.md` for access. Follow `ansible/README.md` → Live operations: Running directly, Fixing and testing a change, and Application recovery drill.

**Target:** instance `<app>`, switched to the method under test for each drill. Leave every other application in place.

**Inputs (every method):** the hosting contract in `ansible/vars/contract/hosting.md`. Shared operations are listed in `ansible/README.md` → Shared operations. **Login:** the credential Deploy provisions, or the `homelab-infra/apps/<app>-drill-owner` item if its last drill made one. Canaries: those from <App>'s last passing drill issue (search closed issues for <App>).

**Inputs (Kubernetes):** the shared Kubernetes operations in `ansible/README.md` → Shared operations (`tasks/kubernetes/apply-manifest.yml` for the workload; `tasks/kubernetes/recovery-backup.yml` and `recovery-restore.yml` for the backup CronJob and restore Job, driven by the role's `k8s_recovery`; `tasks/database/kubernetes-recovery-step.yml` for a database), as `roles/hi-events` uses them; firewall access through the cluster-node alias (`ansible/tasks/kubernetes/README.md` → Firewall access).

<!-- k8s-lessons -->
**From the finished Kubernetes drills** (#550 n8n, #551 BookStack, #552 Karakeep, #553 Actual Budget, #554 ntfy, #555 Uptime Kuma, #556 Open WebUI, #558 WordPress):
- Copy the shape of the closest finished role: `roles/karakeep` or `roles/actual-budget` (app volumes only), `roles/wordpress` (database and a one-shot CLI Job), `roles/ntfy` (native default), `roles/uptime-kuma` (settings through the app's API). Each adds `tasks/kubernetes.yml` with `templates/manifest.yaml.j2`, a `restore-kubernetes.yml` that `restore.yml` dispatches to, its `k8s_recovery` inputs, and `gate/test-<app>-kubernetes.py`.
- Recovery points: take this drill's own source backup and check it holds both canaries before Remove; an earlier drill's point may have expired. Back up the fresh instance too and pass it as `pre_restore_point`. Keep-last is 2 per day, so a third same-day backup prunes the oldest: write each point down as you make it.
- Take a read-only Status baseline before the first change and compare it at the end. When another app's row is missing, find the run that removed it, this one or a concurrent drill, and name it. This issue fails only for what its own runs changed.
- Repeat Deploy must report `changed=0` on the first try. A corrective run that still changes something (#554's Secret, #558's data directory) is a convergence defect: fix it in this PR.
- A collision with a second-estate instance (database name or role, host port, hostname; #551) is a defect: fix it in the repository in this PR.
- When Config Doctor fails only on another app, run the target's later steps with `LAB_DOCTOR=0` and say so in the result (#553).

**Inputs (native):** the shared native guest from `ansible/tasks/proxmox/provision-native-guest.yml`, as `roles/_template-native` uses it.

**Inputs (Docker):** stack hosts from `ansible/tasks/stack/find-or-create-host.yml`; follow an existing Docker role such as `roles/n8n`.

The green lab is disposable: when the lab gets in the way, fix or replace it and continue.

**Result:** for each method and guest type: passed, failed, or impossible with the reason; the tested SHA, the Ansible results, the recovery-point reference (placeholders for private parts) and the PR.

## Requirement sets

| Summary | ao Operation | ao Review | Task |
| --- | --- | --- | --- |
| Add Kubernetes hosting for <App> |  |  |  |
| Drill <App> on Kubernetes |  |  |  |
| Add native hosting for <App> on an LXC and a VM |  |  |  |
| Drill <App> natively on an LXC |  |  |  |
| Drill <App> natively on a VM |  |  |  |
| Add Docker hosting for <App> on an LXC and a VM |  |  |  |
| Drill <App> on Docker on an LXC |  |  |  |
| Drill <App> on Docker on a VM |  |  |  |

---

### Add Kubernetes hosting for <App>

- [ ] Where the config selects `hosting.method: kubernetes`, Deploy shall run <App> on Kubernetes.
- [ ] Where the config does not select a method this issue adds, Deploy shall keep <App> on <default method>, unchanged.
- [ ] The Kubernetes method shall give <App>'s volumes the cluster's default StorageClass, as `roles/hi-events` does.
- [ ] The Kubernetes method shall mount <App>'s media and download shares in the pod from the NFS shares it uses today, at the same container paths as its Docker stack, through the shared media-share seam `tasks/kubernetes/prepare-media-volumes.yml` and no role-local copy.
- [ ] The Kubernetes method shall give <App>'s pod access to <device> on the node that runs it.
- [ ] The Kubernetes method shall do backup, restore and database dump/drop through the shared operations files, with <App>'s own behavior in their inputs and hooks and no role-local copy (`gate/test-shared-standards.py` fails on one).
- [ ] The repository shall include `gate/test-<app>-kubernetes.py` and pass `bash gate/lint.sh` and `bash gate/test.sh` at the candidate SHA.
- [ ] When the code set is ready, the app's defaults shall list `kubernetes` in `hosting.supported`, as `gate/test-hosting-contract.py` requires.

---

### Drill <App> on Kubernetes

- [ ] When the instance config selects Kubernetes, `lab-start drill-<app> -- tools/lab-drill --ref <branch> <app>` (waited on with `lab-wait drill-<app>`) shall print `RESULT <app> PASS` at the candidate SHA: both canaries restored exactly from the recorded recovery point into a fresh instance, and the repeat and final Deploy unchanged.
- [ ] While <App> runs on Kubernetes, Deploy shall keep the same application wiring <App>'s `routing` declares on the default method: exactly one DNS record, one Caddy route and one Kuma monitor (SSO as declared) when `routing.proxy` is not `none`, and zero application DNS records, Caddy routes, Authentik apps and Kuma monitors when it is `none`. Verification proves nothing was created or duplicated beyond that.
- [ ] When the drill passes, the app's defaults shall keep `kubernetes` in `hosting.supported`. If the drill fails or the method is technically impossible, the worker shall remove `kubernetes` together with the Kubernetes method's path.
- [ ] If running <App> on Kubernetes is technically impossible, because upstream documents that the app cannot run this way or a device or kernel feature it needs cannot reach the cluster, then the worker shall post blocked on the issue with the reason and a link to the upstream source or the exact failing step. The worker shall also remove the method's `hosting.supported` entry together with its playbook path, so the gate stays consistent. Difficulty or effort doesn't count as impossible.

---

### Add native hosting for <App> on an LXC and a VM

- [ ] The <app> role shall install <App> natively from <install>, pinned to <version>.
- [ ] Where the config selects `hosting.method: native` with `proxmox.guest_type: lxc`, Deploy shall run <App> natively on an LXC.
- [ ] Where the config selects `hosting.method: native` with `proxmox.guest_type: vm`, Deploy shall run <App> natively on a VM.
- [ ] Where the config does not select a method this issue adds, Deploy shall keep <App> on <default method>, unchanged.
- [ ] The native method shall do backup, restore and database dump/drop through the shared operations files, with <App>'s own behavior in their inputs and hooks and no role-local copy (`gate/test-shared-standards.py` fails on one).
- [ ] The repository shall pass `bash gate/lint.sh` and `bash gate/test.sh` at the candidate SHA.
- [ ] When the code set is ready, the app's defaults shall list `native-lxc` and `native-vm` in `hosting.supported`, as `gate/test-hosting-contract.py` requires.

---

### Drill <App> natively on an LXC

- [ ] When the instance config selects native on an LXC, `lab-start drill-<app> -- tools/lab-drill --ref <branch> <app>` (waited on with `lab-wait drill-<app>`) shall print `RESULT <app> PASS` at the candidate SHA: both canaries restored exactly from the recorded recovery point into a fresh instance, and the repeat and final Deploy unchanged.
- [ ] While <App> runs natively on an LXC, Deploy shall keep the same application wiring <App>'s `routing` declares on the default method: exactly one DNS record, one Caddy route and one Kuma monitor (SSO as declared) when `routing.proxy` is not `none`, and zero application DNS records, Caddy routes, Authentik apps and Kuma monitors when it is `none`. Verification proves nothing was created or duplicated beyond that.
- [ ] When the drill passes, the app's defaults shall keep `native-lxc` in `hosting.supported`. If the drill fails or the guest type is technically impossible, the worker shall remove `native-lxc` together with the native method's LXC path.
- [ ] If running <App> natively on an LXC is technically impossible, because upstream documents that the app cannot run this way or a device or kernel feature it needs cannot reach that guest, then the worker shall post blocked on the issue with the reason and a link to the upstream source or the exact failing step. The worker shall also remove the guest type's `hosting.supported` entry together with its playbook path, so the gate stays consistent. Difficulty or effort doesn't count as impossible.

---

### Drill <App> natively on a VM

- [ ] When the instance config selects native on a VM, `lab-start drill-<app> -- tools/lab-drill --ref <branch> <app>` (waited on with `lab-wait drill-<app>`) shall print `RESULT <app> PASS` at the candidate SHA: both canaries restored exactly from the recorded recovery point into a fresh instance, and the repeat and final Deploy unchanged.
- [ ] While <App> runs natively on a VM, Deploy shall keep the same application wiring <App>'s `routing` declares on the default method: exactly one DNS record, one Caddy route and one Kuma monitor (SSO as declared) when `routing.proxy` is not `none`, and zero application DNS records, Caddy routes, Authentik apps and Kuma monitors when it is `none`. Verification proves nothing was created or duplicated beyond that.
- [ ] When the drill passes, the app's defaults shall keep `native-vm` in `hosting.supported`. If the drill fails or the guest type is technically impossible, the worker shall remove `native-vm` together with the native method's VM path.
- [ ] If running <App> natively on a VM is technically impossible, because upstream documents that the app cannot run this way or a device or kernel feature it needs cannot reach that guest, then the worker shall post blocked on the issue with the reason and a link to the upstream source or the exact failing step. The worker shall also remove the guest type's `hosting.supported` entry together with its playbook path, so the gate stays consistent. Difficulty or effort doesn't count as impossible.

---

### Add Docker hosting for <App> on an LXC and a VM

- [ ] Where the config selects `hosting.method: docker` on a stack with `guest_type: lxc`, Deploy shall run <App> on Docker on an LXC.
- [ ] Where the config selects `hosting.method: docker` on a stack with `guest_type: vm`, Deploy shall run <App> on Docker on a VM.
- [ ] The LXC drill config shall use a stack named after the app's current stack with `-lxc` appended (`<app>-lxc` for an app with no `stack:`), created with `guest_type: lxc`; the VM drill shall use the app's current stack (`<app>` for an app with no `stack:`) with `guest_type: vm`.
- [ ] Where the config does not select a method this issue adds, Deploy shall keep <App> on <default method>, unchanged.
- [ ] The Docker method shall do backup, restore and database dump/drop through the shared operations files, with <App>'s own behavior in their inputs and hooks and no role-local copy (`gate/test-shared-standards.py` fails on one).
- [ ] The repository shall pass `bash gate/lint.sh` and `bash gate/test.sh` at the candidate SHA.
- [ ] When the code set is ready, the app's defaults shall list `docker-lxc` and `docker-vm` in `hosting.supported`, as `gate/test-hosting-contract.py` requires.

---

### Drill <App> on Docker on an LXC

- [ ] When the instance config selects Docker on an LXC, `lab-start drill-<app> -- tools/lab-drill --ref <branch> <app>` (waited on with `lab-wait drill-<app>`) shall print `RESULT <app> PASS` at the candidate SHA: both canaries restored exactly from the recorded recovery point into a fresh instance, and the repeat and final Deploy unchanged.
- [ ] While <App> runs on Docker on an LXC, Deploy shall keep the same application wiring <App>'s `routing` declares on the default method: exactly one DNS record, one Caddy route and one Kuma monitor (SSO as declared) when `routing.proxy` is not `none`, and zero application DNS records, Caddy routes, Authentik apps and Kuma monitors when it is `none`. Verification proves nothing was created or duplicated beyond that.
- [ ] When the drill passes, the app's defaults shall keep `docker-lxc` in `hosting.supported`. If the drill fails or the guest type is technically impossible, the worker shall remove `docker-lxc` together with the Docker method's LXC path.
- [ ] If running <App> on Docker on an LXC is technically impossible, because upstream documents that the app cannot run this way or a device or kernel feature it needs cannot reach that guest, then the worker shall post blocked on the issue with the reason and a link to the upstream source or the exact failing step. The worker shall also remove the guest type's `hosting.supported` entry together with its playbook path, so the gate stays consistent. Difficulty or effort doesn't count as impossible.

---

### Drill <App> on Docker on a VM

- [ ] When the instance config selects Docker on a VM, `lab-start drill-<app> -- tools/lab-drill --ref <branch> <app>` (waited on with `lab-wait drill-<app>`) shall print `RESULT <app> PASS` at the candidate SHA: both canaries restored exactly from the recorded recovery point into a fresh instance, and the repeat and final Deploy unchanged.
- [ ] While <App> runs on Docker on a VM, Deploy shall keep the same application wiring <App>'s `routing` declares on the default method: exactly one DNS record, one Caddy route and one Kuma monitor (SSO as declared) when `routing.proxy` is not `none`, and zero application DNS records, Caddy routes, Authentik apps and Kuma monitors when it is `none`. Verification proves nothing was created or duplicated beyond that.
- [ ] When the drill passes, the app's defaults shall keep `docker-vm` in `hosting.supported`. If the drill fails or the guest type is technically impossible, the worker shall remove `docker-vm` together with the Docker method's VM path.
- [ ] If running <App> on Docker on a VM is technically impossible, because upstream documents that the app cannot run this way or a device or kernel feature it needs cannot reach that guest, then the worker shall post blocked on the issue with the reason and a link to the upstream source or the exact failing step. The worker shall also remove the guest type's `hosting.supported` entry together with its playbook path, so the gate stays consistent. Difficulty or effort doesn't count as impossible.
