# MikroTik RouterOS 7 switches

The `mikrotik` kind of [`network_devices`](../../vars/contract/network-devices.md). The
shared [network device job](../../playbooks/network/devices.yml) calls three hooks here:
`tasks/access.yml` (SSH on `ssh_port`), `tasks/reconcile.yml` (check or apply) and
`tasks/bootstrap.yml` (install the runner's login). The work is done by
`files/routeros.py`, which drives the switch's CLI over plain SSH (the lab's switches serve
no API on a port the runner can pin), and `files/routeros_model.py`, which turns the entry
into RouterOS menus, differences and the guard below.

**Check** reads every declared menu with `:serialize to=json [... print as-value]` in one
login and lists each difference: an item to add, a property to set (with its current
value), or an undeclared static item to remove. Dynamic items (bridge VLANs a PVID creates,
connected routes) are never compared. It changes nothing.

**Management-path guard.** Before any change, the plan is held against what the runner's
traffic uses: the interface and entry holding `address`, its VLAN and bridge, every static
route covering the runner's address, and the bridge port the next hop's MAC is learned on
(every port, when that cannot be read). A change that removes or alters one of those, or
the SSH service, refuses the whole apply and names each such change.

**Apply**, when something differs and nothing is refused:

1. Refuse if a scheduler entry `hli-rollback` from an earlier run is still on the switch.
2. Save `/export show-sensitive` to `$LAB_STATE_DIR/network-devices/<name>/exports/`
   (mode 0600, never printed) for the operator.
3. `/system backup save` with the backup password from the device's Vaultwarden item, then
   add scheduler entry `hli-rollback` that removes itself and loads that backup after
   `rollback_seconds`. The backup comes first, so the restored configuration has no entry.
4. Send every change in one command line, so the entry cannot fire half way through.
5. Log in again from the runner, retrying until `confirm_seconds`. Only then remove the
   entry and the backup file, and read the switch again: any remaining difference fails.

If the new login never succeeds, the entry stays and the switch loads its backup and
reboots by itself: a rollback costs one reboot. A backup loads only on the switch and
RouterOS version that made it. `withhold_confirmation=true` stops after step 4, for a
rollback drill.

**Bootstrap** (`playbooks/network/bootstrap-device.yml`) logs in with the caller's admin
key and adds user `homelab-infra` (group `full`, a random password nobody keeps) with the
public key the job printed, or the seed file's when none is given, named
`homelab-infra@<name>`. It runs once per device. A key already named so stops it with nothing
changed unless RouterOS shows its key material or fingerprint and that matches; replacing
the key means removing that key on the switch first.
