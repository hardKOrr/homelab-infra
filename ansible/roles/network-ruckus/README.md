# Ruckus Unleashed access points

The `ruckus` kind of [`network_devices`](../../vars/contract/network-devices.md#kind-ruckus),
for an AP such as the R650 running Unleashed as its own master. The shared
[network device job](../../playbooks/network/devices.yml) reaches this kind through
`tasks/access.yml` (HTTPS, `https_port`), `tasks/login.yml` (the AP's admin account) and
`tasks/reconcile.yml` (check or apply, each run of the script through `tasks/run.yml`).
`files/ruckus_model.py` turns the entry into differences and the ownership refusal;
`files/ruckus_ap.py` drives the AP.

**Interface.** Ruckus publishes no Ansible module for Unleashed. The script uses
[`aioruckus`](https://github.com/ms264556/aioruckus), pinned in
`gate/requirements-dev.txt` and in the runner's venv (`rundeck/bootstrap-rundeck.sh`). It
drives the AJAX interface the AP's own pages use: `get_wlans`, `do_clone_wlan` (an add that
carries every attribute in one request), `do_edit_wlan` (patches the WLAN's `wlansvc` record:
`vlan-id` is the UI's Advanced → Access VLAN, `close-system` hides the name, `encryption` is
`wpa2`, `wpa23-mixed` or `wpa3`), `do_delete_wlan` and `get_system_info` (`version-num`). WLAN
groups are not managed. The AP's self-signed certificate is pinned by `tls_fingerprint`, else on
first contact in `$LAB_STATE_DIR/network-devices/ruckus-tls`, and every connection the library
opens is held to it.

**Ownership.** A WLAN whose description carries `Owned by homelab-infra` is the job's. The job
writes that description on each WLAN it adds, changes or removes only such WLANs, and leaves
every other WLAN as it is. An entry that declares a name an unowned WLAN already uses is refused
before any change, naming it. To hand an existing WLAN to the job, write the marker into its
description in the Unleashed UI.

**Firmware.** `defaults/main.yml` lists the Unleashed versions (`version-num`) the role has been
run against. Every run reports the AP's version; an apply on any other version is refused before
any change, and a check lists the differences with a note.

**Check** reads the WLANs and lists each SSID to add, change (VLAN, hidden, encryption,
passphrase) or remove; it changes nothing. Every run checks first with the passphrases already
stored, so a refusal stops it before a passphrase is generated or stored. **Apply** then
generates and stores each missing passphrase, and first saves the AP's WLAN list, once, to
`$LAB_STATE_DIR/network-devices/ruckus-wlans/<name>.xml` (mode 0600, every `x-` secret attribute
and its plain twin removed), then removes, adds and changes WLANs, reads them back and fails if
the AP still differs. That file is the list before homelab-infra first changed the AP; a later
run keeps it. Passphrases live in the Vaultwarden item (see
[secrets](../../vars/contract/secrets.md)); a check generates none.

**Guard.** The script builds no request that writes the management VLAN or address, so a run
cannot cut the runner off from the AP; it writes WLANs only.

**Login.** The runner logs in with the AP's own Unleashed admin account, which the operator
stores as `username` and `password` in `homelab-infra/network-devices/<name>` (in a bring-up
run, under `network-devices.<name>` in the seed file); `prepare.yml` generates none.

## Confirmed on the AP

Run against an R650 on Unleashed `200.19.7.11` (build 283) with `aioruckus` 0.49, through
`playbooks/network/devices.yml`: check listed the SSIDs to add; apply added two hidden SSIDs with
the marker, each on its network's Access VLAN and with its passphrase (read back through
`aioruckus`); a second apply and a check reported no difference and the firmware; an entry that
named the AP's own SSID was refused with nothing changed; dropping one SSID removed only it; an
empty `ssids` removed the rest, and the WLAN list then matched the saved one. The gate covers the
same against `gate/fake_ruckus.py`.
