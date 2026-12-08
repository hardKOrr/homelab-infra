# TP-Link Omada switches

The `omada` kind of [`network_devices`](../../vars/contract/network-devices.md), for a
switch such as the SG2210XMP-M2 that runs standalone. The shared
[network device job](../../playbooks/network/devices.yml) calls the hooks here:
`tasks/access.yml` (SSH on `ssh_port`), `tasks/reconcile.yml` (check or apply) and
`tasks/bootstrap.yml` (installs nothing). `files/omada.py` drives the switch's CLI and
`files/omada_model.py` turns the entry into commands, differences and the guard below.

The switch holds one SSH key file and its CLI runs no command given on the `ssh` command
line, so the runner logs in with the key already on the switch (store it, with `username`,
in the device's Vaultwarden item) and drives one interactive `ssh -tt` session by prompt.
Host key pinning and the management-path refusal work as for MikroTik. `mode: controller`
leaves the switch alone: the standalone tasks read and change nothing.

**Check** reads `show running-config` and `show startup-config` and lists each difference
for the declared sections: identity, NTP client, management interface and gateway, and per
port VLAN membership, PVID and PoE. It changes nothing. When the running configuration
matches but the startup configuration does not, it reports the unsaved changes.

**Management-path guard.** The runner's own port is unknown, so a change that moves the
management address, VLAN or gateway, or removes, retags or makes untagged the management
VLAN on any port that carries it, refuses the whole apply.

**Apply** changes the running configuration, logs in again from the runner (retrying until
`confirm_seconds`), reads the running configuration again and only then runs
`copy running-config startup-config`. If the runner cannot log in again or the switch still
differs, the job fails and the startup configuration stays as it was. **A power cycle
restores the last saved configuration**, so an unconfirmed change is undone by power cycling
the switch. `withhold_confirmation=true` stops after the change, for that drill.

## Not yet confirmed on the switch

The CLI manual and firmware 1.0.16 notes settle `interface range`,
`switchport general allowed vlan`, `switchport pvid` and `power inline supply`. These are
from the manual only, and the lab run confirms or replaces them:

- `no switchport general allowed vlan <id>` to remove a VLAN (the form `... <id> remove` is
  rejected), and that the running configuration then shows the port without VLAN 1.
- The running-configuration layout read here: `hostname "<name>"`,
  `system-time ntp <UTC±HH:MM> <server> [<server>] <hours>`, `interface vlan <id>` with
  `ip address-alloc static ip-addr <a> mask <m>`, `ip route 0.0.0.0 0.0.0.0 <gateway>`,
  `interface <type> 1/0/N`, and VLAN 1 untagged as an implicit default.
- `interface <type> 1/0/N` for a single port, `vlan <id>`, `copy running-config
  startup-config` and `show startup-config`, `terminal length 0`, and that `ssh` needs
  `ssh-rsa` and `diffie-hellman-group14-sha1` enabled (as set in `files/omada.py`).
