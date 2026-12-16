# Proxmox automation boundary

This directory contains shared Proxmox provisioning and guest-record tasks. Callers
include a seam's entry file; a long entry imports runs of its tasks from a same-named
directory: `vm-clone/`, `vm-create/`, `lxc-create/`, `ensure-cloud-template/`,
`resolve-guest-placement/`, `reconcile-host-firewall-baseline/`, `attach-host-mounts-vm/`,
`attach-host-mounts-lxc/`, `ensure-pbs-datastore-disk/`, `attach-pci-passthrough/`. Each
part's header names its steps and it reaches the entry's siblings as `../<file>.yml`.

## Execution model

Provisioning plays run on `localhost` and use Proxmox API modules. A task that requires
`pct`, `qm`, or another node-local command delegates only that task to the selected
Proxmox node. Do not target all `proxmox_nodes` and use `run_once` to choose a node; facts
set by that pattern belong to the selected inventory host rather than to `localhost`.

## Node networking

`playbooks/network/node-network.yml` runs `reconcile-node-network.yml` while
`proxmox.node_network.enabled` is true (keys in `vars/contract/proxmox.md`). It reads
every selected node with `pvesh get /nodes/<node>/network` and plans each one with
`scripts/proxmox-node-network-plan.py` before changing any (`node-network-read.yml`). The
plan creates or updates only the bridges a node's entry lists, through the Proxmox network
API, so the rest of `/etc/network/interfaces` is left to Proxmox's own writer. It refuses,
naming each case, when an entry lists its own VLANs, a port is missing, carries an address
or belongs to another bridge or bond, the bridge carrying the node's management address
(or the parent bridge of the VLAN interface carrying it, such as `vmbr0` for `vmbr0.10`)
would change ports or drop that VLAN, `interfaces.new` holds pending changes, or
`homelab-infra-net-rollback.timer` is still armed. The management bridge's VLAN-aware
setting, VLAN list and MTU change like any other.

Apply takes one node at a time (`node-network-apply.yml`, then `node-network-verify.yml`).
It copies `/etc/network/interfaces` to
`/var/lib/homelab-infra/node-network/interfaces.saved`, arms
`homelab-infra-net-rollback.timer` to restore that copy and run `ifreload -a` after
`rollback_seconds`, then applies and reloads. The timer is stopped only once the node
reads back exactly as planned with no other interface changed, answers SSH and the API on
its address, and the cluster is quorate; the next node starts after that. A failed check
leaves the timer armed. `withhold_confirmation` (one node only) skips the stop, for a
rollback drill.

## Datacenter and host firewall baseline

`playbooks/maintenance/reconcile-proxmox-host-firewall.yml` manages the opt-in baseline
from `proxmox.firewall`. With `enabled` absent or false it is a no-op, so ordinary Deploy
continues to add only the per-app host rules it already owns. When enabled, the playbook
allows configured management CIDRs to SSH and the API, allows each configured node address
to reach every other peer address, and opens NFS TCP 111 and 2049 from `storage_clients`
on `proxmox.storage_nodes` (or `node_roles.storage`, falling back to `proxmox.node`).
Datacenter and host rules carry `homelab-infra: base <name>` comments. A configured joining
node is opened as a datacenter peer before it joins; run the playbook again after it joins
to add any host-specific rules.

The playbook adds the managed rules before removing stale baseline rules, and removes only
its comment namespace plus exact legacy rule shapes emitted by `host-firewall.py`. Other
unowned rules and per-app rules (see the PDM role) are preserved. Legacy NFS/peer rules are
recognized only when `storage_clients` names their exact source hosts (`/32` or `/128`),
so a broad client subnet cannot cause an unrelated hand-written rule to be removed.
Before a change it arms `homelab-infra-fw-rollback` on `proxmox.node`; it cancels that
timer only after API and SSH access to every current node, cluster quorum, and NFS mounts
on compute nodes pass. A failed verification leaves the timer armed to disable the
datacenter firewall after ten minutes. Before arming that cluster timer, every member
also gets `homelab-infra-fw-local-rollback`, which runs `pve-firewall stop` locally after
11 minutes, even without quorum. Existing timers are checked and refreshed; an arm
failure stops only newly attempted timers and preserves earlier timers. Successful
verification cancels both local units on every member and checks they are inactive.
A later reconcile detects stopped firewall daemons and starts them under fresh rollback
protection before applying the baseline. A converged run arms no timers.

The shared creation seams are `lxc-create.yml`, `vm-create.yml`, and `vm-clone.yml`.
Kubernetes node provisioning uses `vm-clone.yml`; it does not maintain a second VM
creation path. The clone task finds an existing VM's live Proxmox node before selecting
the node for its updates, so a k3s VM moved by HA is reused in place on the next Deploy.
It starts only a new or stopped VM; an already-running guest is left unchanged.

`disk-appliance-create.yml` validates or creates an owned empty VM for a preinstalled
disk; `disk-appliance-resize.yml` grows its imported boot disk without shrinking it.
The caller prepares and imports the disk, then uses `ensure-guest-running.yml` to start
it. API-only appliances set `ensure_guest_wait_for_exec: false` and prove readiness
through their API instead of the guest agent.

Shared LXC/VM create seams, the [OPNsense role](../../roles/opnsense/README.md) and new-target PBS restores
refresh the managed PBS vzdump job's VMID list from current `_+lab` guests after the guest
is ready. The shared owned-guest destroy seams refresh it after Proxmox confirms the guest
is gone. PBS configuration uses the same task and creates the job when needed, so Deploy
and Remove cannot leave stale VMIDs behind.

VM Deploy paths call `reconcile-vm-ha.yml` for the optional per-VM `proxmox.vm.ha` setting,
including reused guests. HA requires every configured VM disk to use storage marked `shared`
in Proxmox. The HA resource comment is the ownership marker: Deploy only removes a matching
resource, and VM destruction refuses an unmarked HA resource before the guest can be purged.

`resolve-guest-placement.yml` is the placement source for those creation seams. It honors
an explicit `proxmox.vm.node`, `proxmox.lxc.node`, or `stacks.<name>.node`, then
node-local storage or a single-node passthrough device.
Otherwise it considers online nodes in `node_roles.compute` that expose the requested
storage and active guest bridge/VLAN and have at least the VM's vCPUs, and selects the one
with the most available memory. `check-node-cpus.yml` refuses a VM bigger than its node.
Per-guest node and storage overrides are read from that guest's app configuration and the
authored Proxmox config; placement does not reuse a prior guest's runtime facts. The list
order breaks a memory tie. The `database_vm` class keeps its `node_roles.storage` pin
and `storage_ids.database_vm`; floating VMs use `storage_ids.floating_vm`, and floating
LXCs use `storage_ids.floating_lxc`. `gpu_vm` uses the iSCSI VM store and the common
migratable CPU model, and stays on its dedicated device's declared node and PCI mapping.
The memory preflight runs on the selected node and never retries creation elsewhere.
Deploy reconciles existing guest placement through `migrate-pinned-guest.yml`. Without an
explicit guest or stack node pin it preserves the current node, including after removing
a pin. A changed pin retains VMID, disks and data: shared-storage VMs migrate online,
LXCs use restart migration, and owned HA resources move through HA. The destination must
expose every attached volume's shared storage as active. Preflight refuses with
`Refusing pinned guest migration:` and the reason when node-local or unknown storage,
a device, a bind mount or virtiofs pins the guest; locked guests and unowned guests or
HA resources are also refused. Dedicated-GPU VMs keep their separate device placement
path: changing a general node pin does not move them.

Creation paths check cluster resources before choosing placement. A new clone stays on a node that can reach both its local template and the
target VM storage because Proxmox cannot clone a local template across nodes. Placement
facts carry the selected storage to the one guest being created, so another guest in the
same play keeps its own storage configuration.
The configured `proxmox.node` is used for cluster reads before selection; node-local
operations then use the selected guest node.

`attach-host-mounts.yml` routes stack directories by Proxmox guest type. LXC guests keep
their existing mountpoint/idmap path. Stack VMs use one cluster directory mapping per
host path and eligible node set and a `virtiofs` device mounted at each requested guest path. Before
creating a mapping it checks the path on every node that can run the VM; an existing
mapping is read-only and must already match those nodes and paths. It persists the guest
mount in `/etc/fstab`. A VM with virtiofs cannot live-migrate; moving it requires an
offline migration or an HA restart.

The pinned VM module omits NIC changes on safe updates. `vm-clone.yml` enables NIC
configuration only after that invocation successfully creates a clone, before its first
boot, so the declared guest network reaches the VM alongside cloud-init addressing. Existing
guests and clone no-ops retain their NIC/MAC; this update supplies no disk attachments.
Before configuration or start, a reused non-running VM must already have the declared NIC
model, bridge and VLAN tag. A mismatch fails without mutation, including a clone left
unconfigured by an interrupted earlier run. The comparison preserves MACs and other NIC
options; stopped state alone does not establish that a VM has never booted. SSH timeout
remains fatal and names the guest and expected NIC/cloud-init configuration. A mismatched
existing clone requires a supported recovery or recreation path.

PBS's separate existing-tag branch calls `validate-vm-network.yml` before adding its
guest to the deploy group or starting it. It reads current and pending NIC fields for
running and stopped guests, verifies current ownership, and compares model/bridge/VLAN
against the scope-resolved effective declaration. It performs no guest writes. Matching
reuse retains NIC/MAC, disks and data. The [PBS guide](../../roles/pbs/README.md) owns its
independent recovery prerequisites and supported-path limits; a NIC refusal is not
authority to recreate the guest.

## LXC creation and existing guests

`lxc-create.yml` is a creation seam. Application and stack callers select existing
owned guests through the inventory reuse path before calling it. It requires complete
inventory and refuses a VMID or hostname collision, including an owned existing guest;
use the supported reuse path instead of re-entering creation. Its module arguments fix
`state: present` and `update: false` after the allowlist. If a resource appears after
inventory selection, the module returns without mutation and the seam refuses all
subsequent node-local configuration.

The LXC path of [`create-docker-host.yml`](../../playbooks/docker/create-docker-host.yml)
has no inventory reuse branch and is create-only. Re-running it against an existing
pinned address/VMID refuses creation instead of updating that guest in place. Use the
application or stack deployment path for existing-guest reuse.

Pinned `community.proxmox` 2.0.0 defaults to `update: true` and `cmode: default`. Creation
strips that sentinel, while existing updates can forward it to PVE. Disabling updates at
this creation boundary preserves existing console, network and storage settings without
choosing a replacement enum. `cmode` remains outside the repository allowlist.

## Instance guest reuse

[`resolve-instance-guest.yml`](resolve-instance-guest.yml) selects the guest with the
instance tag. Remove withdraws the tag but keeps the guest, so Deploy then adopts and retags
the one `_+lab` guest named exactly as the instance; several, or a claimed one, stop Deploy.

## Asynchronous task completion

`wait-for-task.yml` is the common completion boundary for asynchronous PVE and PBS
operations. Callers pass a delegated Proxmox node and the returned `UPID`; the helper
polls the task until it is stopped, rejects timeout, cancellation, or failure, and never
interprets task submission as successful backup or restore completion.

## Ownership and tag grammar

homelab-infra manages only resources carrying the exact `_+lab` ownership tag. A leading
underscore alone identifies the platform tag namespace; it does not grant ownership.

| Tag | Meaning | Inventory group |
| --- | --- | --- |
| `_+lab` | Resource created and managed by homelab-infra | `lab_managed` |
| `_-<fact>` | Durable machine fact such as `debian`, `docker`, or `k3s` | `lab_fact_<fact>` |
| `_.stack+<name>` | Docker stack host | `lab_stack_<name>` |
| `_.cluster+<name>` | Cluster member | `lab_cluster_<name>` |
| `_.template` | Managed cloud template | `lab_template` |
| `_.shared` | Hosting substrate deliberately shared across estates | `lab_shared` |
| `_.dev+<slug>` | Device-passthrough binding this platform created (see *Device passthrough* below) | none — scoped to the guest's own tags, not translated into an inventory group |
| `_<instance>` | Logical hosting unit for an application instance | `lab_app_<instance>` |

`ansible/inventory/proxmox.yml` owns the translation from tags to group names.
`tag-group.yml` translates one tag for dynamic lookups. Keep those expressions equivalent;
do not open-code another translation.

Proxmox templates are filtered out before inventory groups are built, including managed
templates. Template tasks locate them through the Proxmox node instead of dynamic guest
inventory.

## Inventory availability and trust

The supported inventory source uses the local `homelab_proxmox` plugin, extending the
pinned `community.proxmox` parser. It binds `validate_certs` explicitly on each inventory
request. Requests otherwise lets `REQUESTS_CA_BUNDLE` or `CURL_CA_BUNDLE` override a
session's `verify=false` when the request omits `verify`. Explicit `false` preserves the
independent Proxmox policy; `true` still consumes declared CA environment trust. This does
not change the wrapper's shared CA exports or other providers' verification settings.

Inventory parse failures are fatal, including when another inventory source parses and
when a refresh fails after a successful initial read. The completion marker is published
only after the entire parse succeeds and every node's guests can be enumerated. Offline or unknown
nodes remain in a successfully parsed diagnostic inventory, with the completion marker
false and `homelabinfra_proxmox_inventory_offline_nodes` identifying the missing coverage.
Status reports that incomplete view; ascent verification reports it and fails its final
health check. Malformed responses remain fatal. Neither case proves guest absence.
A healthy inventory with no guests does establish absence and may allocate.
`assert-inventory.yml` guards address allocation and the shared tag lookup even when an
unsupported static inventory would otherwise supply an empty group. Tag lookup requires
each matching guest's exact ownership tag, node, VMID and type; instance and stack tags
must select at most one guest. Cluster tags may select multiple owned guests.

## Device passthrough

`attach-shared-device.yml` binds a host device node into one or more LXC guests; several
guests may hold it at once. `attach-guest-network.yml` adds a fixed-address second interface for Home Assistant's Thread link. `attach-usb-passthrough-lxc.yml` resolves an operator-owned USB
resource mapping to the current `/dev/bus/usb` node and then uses the shared LXC seam with
a conflict check. `attach-pci-passthrough.yml` and `attach-usb-passthrough.yml` assign a
PCI resource mapping or USB resource mapping to exactly one VM guest, exclusively. All
seams assert `_+lab` ownership before writing, and platform-created assignments carry a
`_.dev+<slug>` provenance tag. GPU-capable catalog apps use dedicated GPU VMs; shared
`/dev/dri` binds are only for LXC callers.

Before inspecting the node or a guest, an attachment request must match exactly one named
entry in `homelabinfra_config.proxmox.devices`, whose explicit `mode` must agree with the
seam. A declaration's optional `node` scopes it to one `proxmox.nodes` entry. Without it,
placement resolves PCI/USB mapping nodes or checks shared host paths on online nodes. GPU VM
declarations use kind `igpu` or `gpu`, mode `dedicated`, one exact PCI identifier, and an existing
`pci_mapping` (defaulting to the declaration key). `kind` defaults to `igpu` for shared
declarations and `gpu` for a bare dedicated declaration; a dedicated iGPU must say
`kind: igpu`, while USB or other entries use `kind: usb` or `kind: other`.

A dedicated GPU declaration may set `rombar: false` when its option ROM blocks headless
guest boot. Omitting it preserves existing assignments and uses Proxmox's default on a
new one. An explicit change restarts the guest and updates its existing PCI slot only
when that assignment already carries this platform's provenance tag.

Each attach seam has a matching detach seam — `detach-shared-device.yml`,
`detach-pci-passthrough.yml`, `detach-usb-passthrough.yml` — that also asserts `_+lab`
first, then removes a binding only when its content matches the caller's input AND its
`_.dev+<slug>` tag is present. A content match with no tag is an operator's own entry, left
in place and reported, never deleted. Every other `devN`/`hostpciN`/`usbN` entry, every
other tag, and the guest itself are always untouched. A failed PCI detach restarts a VM
that was running; untagged assignments are never adopted and need operator recovery.

## Guest firewall

`reconcile-guest-firewall.yml` reconciles one guest's own Proxmox firewall to an exact
policy: `firewall=1` on `net0`, the guest options, the `ipfilter-net0` set holding only the
assigned address, and an ordered rule list. The caller supplies the guest, its address and
the rules; `files/proxmox/guest-firewall.py` does the work on the guest's node. It refuses,
before any change, when the cluster firewall is disabled, `pve-firewall` is not running,
the guest lacks `_+lab`, or `net0`'s address differs from the one given. `vm-clone.yml`
runs it before the first start when the caller sets `vm_clone_guest_firewall`.

## Guest application records

`record-app-on-guest.yml` records an application tag and a marker-delimited notes row. The
logical hosting unit depends on the backend:

- A native application records its own LXC.
- A Docker application records its stack host.
- A Kubernetes application records every VM in its cluster because cluster assignment is
  stable while pod placement can change.

The helper at `ansible/files/proxmox/guest-app-record.py` performs an idempotent,
read-modify-write update so one application does not replace another application's record
or operator-owned notes. Recording is bookkeeping and is best-effort; it does not decide
whether deployment succeeded.

Stack creation starts its tag list from authored `config/proxmox.yml` tags or repository
defaults, then adds that stack's Docker, topology and sharing tags. It does not inherit
application or stack tags left in the runtime mapping by an earlier bootstrap play.

For an already affected guest, **Repair Orphan Stack Tag** plans a narrowly scoped repair
through [`repair-orphan-stack-tag.yml`](../../playbooks/maintenance/repair-orphan-stack-tag.yml).
Supply exact reviewed stack LXC VMIDs and the instance; execution requires the literal
confirmation shown by the job. A matching application row in the managed notes refuses
repair. The playbook saves original configs privately on the delegation node, uses PVE's
config digest to reject concurrent changes and verifies every other config field and tag
is preserved. It removes no guest, application record or application data.

**Repair Missing Stack Tag** at
[`repair-missing-stack-tag.yml`](../../playbooks/maintenance/repair-missing-stack-tag.yml)
handles the inverse case: an explicitly reviewed owned guest has no stack identity tag.
Supply its exact VMID, the authored stack name, and the estate when a multi-estate lab needs
one. The playbook derives the tag from repository and lab configuration, requires the guest
name to match that identity, and plans by default. Execution requires the literal
`ADD STACK TAG` confirmation, saves each original config privately, checks the PVE config
digest, and verifies every other config field and tag is preserved. It does not start or
remove a guest.

**Start Owned Guest** at
[`start-owned-guest.yml`](../../playbooks/maintenance/start-owned-guest.yml) plans or
starts one exact `_+lab`-owned stack guest. It checks the VMID, name, type, current state,
and absence of a Proxmox operation lock before delegating to the shared start-and-readiness
task. Planning is the default; execution requires the exact VMID confirmation. It does not
change guest configuration, tags, applications, or data.

## Creation provenance for decommission

New PBS registrations and dedicated bootstrap API roles/users/tokens/ACL edges are
recorded only after successful **new creation** by their owning seam. Existing resources
retain bootstrap reuse behavior and never acquire a retrospective ownership record.
[`lab.py`](../../files/decommission/lab.py) records schema 1 in the creation node's
`/var/lib/homelab-infra/decommission-ownership.json`: `node`, and an `objects` mapping
keyed by `kind:identity`, each containing `source`, `identity`, and `signature`.
The allowed sources are `bootstrap-rundeck` for credentials and `configure-pbs` for the
PBS registration. Resource identity is storage/role/user ID, `user!token`, or the exact
ACL tuple `path|type|principal|role`. Signatures hash the actual resource's non-secret
identity/security/registration fields; no token secret or storage password is recorded.
Backup jobs use their exact repository-authored comment marker; guests use exact `_+lab`
and templates also require `_.template`.

The root-owned regular 0600 node-local record is the authoritative creation linkage.
Root and the reviewed creation seam are the trust boundary: this is not a signed receipt
and cannot establish ownership against a malicious node root or distinguish an identical
replacement root has made under the same resource identity. Do not hand-author records,
copy them between nodes or use names to recover missing stamps. Record failure leaves the
new object unowned for automatic decommission; rerun must not adopt it. Mismatched node,
schema, source, identity or fingerprint refuses ownership; an existing differing stamp
cannot be overwritten. A role signature binds its role ID, excluding privileges that
bootstrap updates on reuse; the original creation stamp remains unchanged. Registration
changes invalidate their stamp. User group membership, unowned
tokens/ACLs, and roles referenced by foreign principals prevent dependent deletion.
ACL and token withdrawal still require their own provenance. Shared/adopted credentials,
unstamped PBS registrations and independent data remain explicit plan exclusions.

See the [maintenance entry point](../../playbooks/maintenance/README.md#whole-lab-decommission)
for operator handoff, volume checks and interrupted-execution recovery.

## Native application guests

Native apps include role `_template-native` with `tasks_from: provision` on localhost,
setting `native_guest_network_app` to the catalog slug. Run their installation role on
`deploy_<instance>` afterward. `proxmox.guest_type: lxc` (the default) or `vm` selects the
guest; ntfy supports both. Changing the type of an existing instance is refused: back up,
remove the owned guest, then redeploy and restore to move between types.

`resolve-native-placement.yml`, `resolve-native-memory.yml` and `provision-native-guest.yml`
normalize per-instance placement, sizing, network, identity and tags. VMs use
`ensure-cloud-template.yml` then `vm-clone.yml`; LXCs use `lxc-create.yml`. Native VMs use
floating placement. Database engines call these same tasks through the adapters under
`tasks/database/`, preserving their storage-node VM placement, legacy `proxmox.type`, memory
tuning and network scope. The selected guest memory block overrides shared memory, then 2048
MiB. An existing guest is reused and started only if needed; Deploy never converts it.

Older Intel iGPUs can require `legacy_igd: true` in their dedicated device declaration.
This assigns the GPU as the primary display at guest PCI slot 02, with VGA disabled.
It requires the standard i440fx/SeaBIOS host and an enabled ROM BAR (`rombar: true`);
q35, OVMF and PCIe declarations are refused. The shared attachment flow updates only
platform-tagged assignments, retaining their hostpci index and unrelated options.
Omitted options preserve existing settings. Turning legacy mode off leaves VGA at its
current value; configure the desired console separately.
