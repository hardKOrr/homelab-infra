# TP-Link Omada switches

The `omada` kind of [`network_devices`](../../vars/contract/network-devices.md), for a
switch such as the SG2210XMP-M2 that runs standalone. The shared
[network device job](../../playbooks/network/devices.yml) reaches this kind through
`tasks/access.yml` (the SSH port), `tasks/reconcile.yml` (check or apply) and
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

## Confirmed on the switch

Run against the lab's SG2210XMP-M2 (firmware 1.0.16): `interface <type> 1/0/N` for one port,
`switchport general allowed vlan <id> tagged|untagged`, `switchport pvid`, `power inline
supply`, `no switchport general allowed vlan <id>` (the running configuration then shows the
port without VLAN 1), `copy running-config startup-config`, `show startup-config` and
`terminal length 0`. The legacy `ssh-rsa` and group14 options in `files/omada.py` are
needed. The CLI ends a command on a carriage return only. The running configuration reads
`hostname "<name>"`, `system-time ntp <UTC±HH:MM> <server> <server> <hours>` (more servers
may follow the hours), `interface vlan <id>` with `ip address <a> <m>`, and
`ip route 0.0.0.0 0.0.0.0 <gateway>`. Their set forms were checked with the CLI's `?`
help, not run, because they move the management path.

## Access points (`type: ap`)

A standalone EAP such as the EAP615-Wall. `tasks/reconcile.yml` routes by `type`: `switch`
(default) to `reconcile-switch.yml`, `ap` to `reconcile-ap.yml`; any other value stops in
`tasks/access.yml`. `tasks/login.yml` keeps the switch's shared SSH key login and gives an AP its
`username` and `password` instead.

**Interface.** The role drives the AP's standalone web interface (JSON POSTs: a login to `/`
that returns a session token, then `/stok=<token>/ds`) and not its SSH CLI. The CLI is limited
and has no per-SSID VLAN control, and the web interface is what the AP's own pages use.
`access.yml` therefore opens only `http_port` (default 80). The request and field names in
`files/omada_ap.py` follow that interface as community clients document it and are confirmed
against the lab EAP's firmware in the lab proof set; nothing is vendored.

**Check** logs in, reads the device name, bands, WPA3 support and SSIDs, and lists each
difference (name, an SSID to add, change or remove, a passphrase that differs or is to be
generated); it changes nothing. **Apply** removes, then adds and changes SSIDs, reads the AP
back and fails if it still differs. Passphrases live in the Vaultwarden item (see
[secrets](../../vars/contract/secrets.md)); a check generates none.

**Guard.** The script has no request that sets the management VLAN or address, so a run
cannot cut the runner off; an AP that reports a controller is refused unchanged (forget it
there or reset it). `bootstrap.yml` for an AP sets a factory `admin` login to the seed
file's and refuses any other login. The gate covers this against `gate/fake_omada_ap.py`.
