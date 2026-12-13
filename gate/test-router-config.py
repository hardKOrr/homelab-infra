#!/usr/bin/env python3
"""The lab's router config.xml is rendered from config, and the Config Doctor guards it.

Guards against: a router config.xml that misassigns a served network (wrong interface,
tag, address or DHCP range) or loses an account; a VM app render that changes with the
router branch; a Config Doctor that accepts a router or dhcp.range the router cannot serve;
and Deploy OPNsense taking over the lab's router instance.

Checks:
  - playbooks/network/router-config.yml, run by its header's documented command from a
    scratch checkout's ansible/ with no runner and no Vaultwarden, writes
    config/seed/router/conf/config.xml mode 0600 with an untagged
    network, two tagged ones, DHCP on two and none on the third, the WAN by DHCP, Unbound,
    the three API accounts and the root password from the seed file, and prints no secret;
    without seed logins it stops and names prepare.yml.
  - The VM app's render equals gate/fixtures/opnsense/vm-config.xml, captured before the
    router branch existed.
  - Each Config Doctor report for firewall.router and networks.<name>.dhcp.range.
  - Deploy OPNsense refuses firewall.router.instance in its first task.
  - Reconcile Firewall Base Rules, against a fake router API, reports the served network
    with no interface at its gateway, fails, and sends nothing but one GET.
"""
import http.server
import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import xml.etree.ElementTree as ET
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
os.environ["ANSIBLE_CONFIG"] = str(ROOT / "ansible/ansible.cfg")
ANSIBLE = os.environ.get("GATE_ANSIBLE_PLAYBOOK") or shutil.which("ansible-playbook")
FIXTURE = ROOT / "gate/fixtures/config-loading/valid"
failures = []


def check(condition, message):
    if not condition:
        failures.append(message)


NETWORKS = {
    "default": {"cidr": "198.51.100.0/24", "gateway": "198.51.100.1",
                "dns_servers": ["198.51.100.1"], "bridge": "vmbr0", "vlan": 0,
                "ip_offset": 10, "max_hosts": 200, "reserved": ["198.51.100.2-198.51.100.5"],
                "dhcp": {"range": "198.51.100.220-198.51.100.250"}},
    # Inherits default's cidr but never its dhcp, so the doctor must not see a range here.
    "shared": {"ip_offset": 200, "max_hosts": 10},
    "management": {"cidr": "192.0.2.0/24", "gateway": "192.0.2.1",
                   "dns_servers": ["192.0.2.1"], "vlan": 99},
    "iot": {"cidr": "203.0.113.0/24", "gateway": "203.0.113.1",
            "dns_servers": ["203.0.113.1", "198.51.100.1"], "vlan": 70,
            "pools": {"things": {"range": "203.0.113.10-203.0.113.50"}},
            "dhcp": {"range": "203.0.113.100-203.0.113.199"}},
}
FIREWALL = {
    "provider": "opnsense", "host": "198.51.100.1",
    "interfaces": [{"cidr": "198.51.100.0/24", "interface": "lan"},
                   {"cidr": "192.0.2.0/24", "interface": "opt1"},
                   {"cidr": "203.0.113.0/24", "interface": "opt2"}],
    "router": {"instance": "edge", "networks": ["default", "management", "iot"],
               "wan": {"interface": "igb0"}, "lan": {"interface": "igb1"}},
}


def copy(data):
    return json.loads(json.dumps(data))


def doctor(networks, firewall, facts=None):
    with tempfile.TemporaryDirectory(prefix="hli-router-doctor-") as directory:
        target = Path(directory)
        shutil.copytree(FIXTURE, target, dirs_exist_ok=True)
        proxmox = yaml.safe_load((target / "proxmox.yml").read_text())
        proxmox["networks"] = networks
        (target / "proxmox.yml").write_text(yaml.safe_dump(proxmox))
        infra = yaml.safe_load((target / "infrastructure.yml").read_text())
        infra["firewall"] = firewall
        (target / "infrastructure.yml").write_text(yaml.safe_dump(infra))
        if facts is not None:
            (target / ".generated").mkdir()
            (target / ".generated/facts.yml").write_text(yaml.safe_dump(facts))
        env = {k: v for k, v in os.environ.items() if k != "PROXMOX_API_TOKEN"}
        proc = subprocess.run(["bash", str(ROOT / "ansible/scripts/config-doctor.sh"), str(target)],
                              capture_output=True, text=True, env=env)
        return proc.returncode, proc.stdout + proc.stderr


def doctor_reports():
    code, output = doctor(NETWORKS, FIREWALL, {"apps": {"sonarr": {"host": "http://198.51.100.30:8989"}}})
    check(code == 0, "doctor rejected a valid router and dhcp.range config:\n" + output)

    def expect(label, networks, firewall, wants, facts=None):
        code, output = doctor(networks, firewall, facts)
        check(code != 0, f"doctor accepted {label}:\n{output}")
        for want in wants:
            check(want in output, f"doctor report for {label} lacks {want!r}:\n{output}")

    firewall = copy(FIREWALL)
    firewall["provider"] = "none"
    expect("a router without provider opnsense", NETWORKS, firewall,
           ["firewall.router: requires a firewall.provider whose provider.yml declares router: true"])

    firewall = copy(FIREWALL)
    firewall["interfaces"] = firewall["interfaces"][:1] + firewall["interfaces"][2:]
    expect("a served network without an interface", NETWORKS, firewall,
           ["network management (192.0.2.0/24) has no entry"])

    networks = copy(NETWORKS)
    networks["management"]["vlan"] = 0
    expect("two untagged served networks", networks, FIREWALL,
           ["networks default, management are all untagged"])

    networks = copy(NETWORKS)
    networks["iot"]["dhcp"]["range"] = "198.51.100.100-198.51.100.120"
    expect("a range outside its cidr", networks, FIREWALL,
           ["network iot: 198.51.100.100-198.51.100.120 lies outside its cidr 203.0.113.0/24"])

    networks = copy(NETWORKS)
    networks["default"]["dhcp"]["range"] = "198.51.100.1-198.51.100.3"
    networks["iot"]["dhcp"]["range"] = "203.0.113.40-203.0.113.60"
    expect("a range over the gateway, a reserved span and a pool", networks, FIREWALL,
           ["network default: the range includes gateway 198.51.100.1",
            "network default: the range includes reserved 198.51.100.2-198.51.100.5",
            "network iot: the range includes pool things 203.0.113.10-203.0.113.50"])

    expect("a range over a guest's address", NETWORKS, FIREWALL,
           ["network default: the range includes 198.51.100.230, the address of guest apps.sonarr"],
           facts={"apps": {"sonarr": {"host": "http://198.51.100.230:8989"}}})

    networks = copy(NETWORKS)
    networks["shared"]["dhcp"] = {"range": "198.51.100.210-198.51.100.215"}
    expect("a range on a network the router does not serve", networks, FIREWALL,
           ["network shared declares a DHCP range but firewall.router.networks does not list it"])


def verify_hash(secret, encoded):
    salt = encoded.split("$")[2]
    out = subprocess.run(["openssl", "passwd", "-6", "-salt", salt, "-stdin"], input=secret,
                         text=True, capture_output=True, check=True).stdout.strip()
    return out == encoded


def router_render():
    tmp = tempfile.TemporaryDirectory(prefix="hli-router-config-")
    root = Path(tmp.name)
    (root / "ansible/playbooks/network").mkdir(parents=True)
    for name in ("vars", "tasks", "roles"):
        (root / "ansible" / name).symlink_to(ROOT / "ansible" / name)
    shutil.copy(ROOT / "ansible/playbooks/network/router-config.yml", root / "ansible/playbooks/network")
    config = root / "config"
    (config / "seed").mkdir(parents=True, mode=0o700)
    (config / "proxmox.yml").write_text(yaml.safe_dump({"networks": NETWORKS}))
    (config / "infrastructure.yml").write_text(yaml.safe_dump({"firewall": FIREWALL}))
    vault = {name: {"api_key": secrets.token_hex(40), "api_secret": secrets.token_hex(40)}
             for name in ("firewall-admin", "firewall", "dns")}
    vault["apps"] = {"edge": {"admin_password": secrets.token_urlsafe(30)}}
    seed = config / "seed/secrets.json"
    seed.write_text(json.dumps(vault))
    seed.chmod(0o600)

    def run(vault_file):
        env = {**os.environ, "HOMELABINFRA_VAULT_FILE": str(vault_file)}
        proc = subprocess.run([ANSIBLE, "-i", "localhost,", "-c", "local",
                               "playbooks/network/router-config.yml"],
                              cwd=root / "ansible", capture_output=True, text=True, env=env,
                              stdin=subprocess.DEVNULL, timeout=600)
        return proc.returncode, proc.stdout + proc.stderr

    empty = root / "empty.json"
    empty.write_text("{}")
    code, output = run(empty)
    check(code != 0 and "playbooks/network/prepare.yml" in output,
          "router-config without seed logins did not stop naming prepare.yml:\n" + output[-2000:])

    # The header's documented workstation command, run as written from ansible/, so a seed
    # path that only resolves from another directory fails here.
    header = (ROOT / "ansible/playbooks/network/router-config.yml").read_text().split("# Usage", 1)[1]
    usage = []
    for line in header.splitlines()[1:]:
        if not line.startswith("#   "):
            break
        usage.append(line[4:].rstrip().rstrip("\\").strip())
    command = " ".join(usage)
    check("HOMELABINFRA_VAULT_FILE=" in command and "router-config.yml" in command,
          f"router-config.yml's header gives no workstation command: {command!r}")
    env = {k: v for k, v in os.environ.items() if k not in ("HOMELABINFRA_VAULT_FILE", "PWD")}
    env["PATH"] = str(Path(ANSIBLE).parent) + os.pathsep + env.get("PATH", "")
    proc = subprocess.run(["bash", "-c", command], cwd=root / "ansible",
                          capture_output=True, text=True, env=env, stdin=subprocess.DEVNULL,
                          timeout=600)
    code, output = proc.returncode, proc.stdout + proc.stderr
    check(code == 0, "router-config failed:\n" + output[-3000:])
    rendered = config / "seed/router/conf/config.xml"
    if not rendered.is_file():
        check(False, "router-config wrote no config.xml")
        return
    check(rendered.stat().st_mode & 0o777 == 0o600, "router config.xml is not mode 0600")
    for directory in (config / "seed/router", config / "seed/router/conf"):
        check(directory.stat().st_mode & 0o777 == 0o700, f"{directory} is not mode 0700")
    leaked = [v for item in vault.values() for v in item.values() if isinstance(v, str) and v in output]
    leaked += [vault["apps"]["edge"]["admin_password"]] if vault["apps"]["edge"]["admin_password"] in output else []
    check(not leaked, "router-config printed a seed value")
    xml = rendered.read_text()
    tree = ET.fromstring(xml)
    check(tree.findtext("system/hostname") == "edge", "hostname is not the router instance")
    wan = tree.find("interfaces/wan")
    check(wan.findtext("if") == "igb0" and wan.findtext("ipaddr") == "dhcp", "WAN is not igb0 by DHCP")
    for name, device, address in (("lan", "igb1", "198.51.100.1"), ("opt1", "vlan0.99", "192.0.2.1"),
                                  ("opt2", "vlan0.70", "203.0.113.1")):
        node = tree.find(f"interfaces/{name}")
        check(node is not None and node.findtext("if") == device and node.findtext("ipaddr") == address
              and node.findtext("subnet") == "24",
              f"interface {name} is not {device} at {address}/24: {ET.tostring(node) if node is not None else None}")
    vlans = {(v.findtext("if"), v.findtext("tag"), v.findtext("vlanif")) for v in tree.findall("vlans/vlan")}
    check(vlans == {("igb1", "99", "vlan0.99"), ("igb1", "70", "vlan0.70")}, f"VLAN devices are {vlans}")
    kea = tree.find("OPNsense/Kea/dhcp4")
    check(kea is not None and kea.findtext("general/enabled") == "1"
          and kea.findtext("general/interfaces") == "lan,opt2", "Kea does not serve lan and opt2")
    subnets = {s.findtext("subnet"): s for s in tree.findall("OPNsense/Kea/dhcp4/subnets/subnet4")}
    check(set(subnets) == {"198.51.100.0/24", "203.0.113.0/24"}, f"Kea subnets are {set(subnets)}")
    for cidr, pool, router, dns in (
            ("198.51.100.0/24", "198.51.100.220-198.51.100.250", "198.51.100.1", "198.51.100.1"),
            ("203.0.113.0/24", "203.0.113.100-203.0.113.199", "203.0.113.1", "203.0.113.1,198.51.100.1")):
        subnet = subnets.get(cidr)
        check(subnet is not None and subnet.findtext("pools") == pool
              and subnet.findtext("option_data/routers") == router
              and subnet.findtext("option_data/domain_name_servers") == dns
              and subnet.findtext("option_data_autocollect") == "0",
              f"Kea subnet {cidr} does not serve {pool} with router {router} and DNS {dns}")
    check(tree.findtext("unbound/enable") == "1", "Unbound is not the router's DNS service")
    root_user = tree.find("system/user[name='root']")
    check(verify_hash(vault["apps"]["edge"]["admin_password"], root_user.findtext("password")),
          "root password hash does not match the seed")
    for service, name in (("firewall-admin", "homelab-infra-admin"), ("firewall", "homelab-infra-firewall"),
                          ("dns", "homelab-infra-dns")):
        user = tree.find(f"system/user[name='{name}']")
        check(user.findtext("apikeys/item/key") == vault[service]["api_key"], f"{name} key differs")
        check(verify_hash(vault[service]["api_secret"], user.findtext("apikeys/item/secret")),
              f"{name} secret hash does not match the seed")
        check(vault[service]["api_secret"] not in xml, f"{name} secret is in the XML in clear")
    reconcile_reports_missing_interfaces(root, config, seed, run)
    tmp.cleanup()


class FakeRouter(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.server.requests.append(("GET", self.path))
        body = json.dumps({"rows": [{"identifier": name, "ipv4": [{"ipaddr": address}]}
                                    for name, address in self.server.addresses],
                           "total": len(self.server.addresses)}).encode()
        self.send_response(200 if self.path == "/api/interfaces/overview/interfaces_info" else 404)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        self.server.requests.append(("POST", self.path))
        self.send_response(500)
        self.end_headers()

    def log_message(self, *_args):
        pass


def reconcile_reports_missing_interfaces(root, config, seed, _run):
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeRouter)
    server.requests = []
    threading.Thread(target=server.serve_forever, daemon=True).start()
    (root / "ansible/playbooks/maintenance").mkdir(parents=True, exist_ok=True)
    shutil.copy(ROOT / "ansible/playbooks/maintenance/reconcile-firewall-base.yml",
                root / "ansible/playbooks/maintenance")
    firewall = copy(FIREWALL)
    firewall["host"] = f"http://127.0.0.1:{server.server_port}"
    (config / "infrastructure.yml").write_text(yaml.safe_dump({"firewall": firewall}))
    try:
        for addresses, missing in (
                ([("lan", "198.51.100.1/24"), ("opt1", "192.0.2.1/24"), ("opt9", "203.0.113.1/25")],
                 "iot"),
                ([("lan", "198.51.100.1/24"), ("opt1", "192.0.2.1/24"), ("opt2", "203.0.113.1/24")],
                 None)):
            server.addresses, server.requests[:] = addresses, []
            proc = subprocess.run([ANSIBLE, "-i", "localhost,", "-c", "local",
                                   "playbooks/maintenance/reconcile-firewall-base.yml"],
                                  cwd=root / "ansible", capture_output=True, text=True,
                                  env={**os.environ, "HOMELABINFRA_VAULT_FILE": str(seed)},
                                  stdin=subprocess.DEVNULL, timeout=600)
            output = proc.stdout + proc.stderr
            check(server.requests == [("GET", "/api/interfaces/overview/interfaces_info")],
                  f"reconcile sent {server.requests}, not one interface read")
            if missing:
                check(proc.returncode != 0 and f"firewall.router network {missing}" in output
                      and "No interface was changed" in output
                      and "firewall.router network management" not in output
                      and "firewall.router network default" not in output,
                      f"reconcile did not report only network {missing}:\n" + output[-3000:])
            else:
                check(proc.returncode == 0, "reconcile failed with every interface present:\n"
                      + output[-3000:])
    finally:
        server.shutdown()


def vm_render_unchanged():
    from ansible.parsing.dataloader import DataLoader
    from ansible.plugins.loader import init_plugin_loader
    from ansible.template import Templar
    init_plugin_loader()

    def load(path):
        return yaml.safe_load((ROOT / path).read_text())

    def template(text, variables):
        return Templar(loader=DataLoader(), variables=variables).template(text)

    defaults = load("ansible/vars/app-defaults/opnsense.yml")["opnsense_defaults"]
    example = load("config.example/apps/opnsense.example.yml")
    config = template("{{ d | combine(e, recursive=True) }}", {"d": defaults, "e": example})
    vault = {n: {"api_key": "key-" + n, "api_secret": "secret-" + n}
             for n in ("firewall-admin", "firewall", "dns")}
    hashes = {n: "$6$fixed$hash-" + n for n in ("root", "firewall-admin", "firewall", "dns")}
    variables = {"_opn_boot_hashes": hashes, "instance": "opnsense-drill", "app_config": config,
                 "homelabinfra_vault": vault, **load("ansible/vars/opnsense-firewall-account.yml")}
    xml = template((ROOT / "ansible/roles/opnsense/templates/config.xml.j2").read_text(), variables)
    check(xml == (ROOT / "gate/fixtures/opnsense/vm-config.xml").read_text(),
          "the VM app's config.xml render changed")


def deploy_refuses_router():
    main = yaml.safe_load((ROOT / "ansible/roles/opnsense/tasks/main.yml").read_text())
    check(main[0].get("ansible.builtin.import_tasks") == "validate.yml",
          "Deploy OPNsense does not validate before creating anything")
    defaults = yaml.safe_load((ROOT / "ansible/vars/app-defaults/opnsense.yml").read_text())["opnsense_defaults"]
    example = yaml.safe_load((ROOT / "config.example/apps/opnsense.example.yml").read_text())

    def merge(base, over):
        return {**base, **{k: merge(base[k], v) if isinstance(v, dict) and isinstance(base.get(k), dict)
                           else v for k, v in over.items()}}

    app_config = merge(defaults, example)
    with tempfile.TemporaryDirectory(prefix="hli-router-deploy-") as directory:
        for instance, tasks_from, refused in (("edge", "main.yml", True), ("lab-drill", "validate.yml", False)):
            play = [{"hosts": "localhost", "gather_facts": False, "vars": {
                "instance": instance, "app_config": app_config,
                "homelabinfra_config": {"infrastructure": {"firewall": {"router": {"instance": "edge"}}}},
            }, "tasks": [{"ansible.builtin.include_role": {"name": "opnsense", "tasks_from": tasks_from}}]}]
            path = Path(directory) / "play.yml"
            path.write_text(yaml.safe_dump(play))
            proc = subprocess.run([ANSIBLE, "-i", "localhost,", "-c", "local", str(path)],
                                  capture_output=True, text=True, stdin=subprocess.DEVNULL,
                                  env={**os.environ, "ANSIBLE_ROLES_PATH": str(ROOT / "ansible/roles")})
            output = proc.stdout + proc.stderr
            if refused:
                check(proc.returncode != 0 and "firewall.router.instance" in output
                      and "Refuse the lab's router instance" in output
                      and "Load the firewall privilege contract" not in output,
                      "Deploy OPNsense did not refuse the router instance first:\n" + output[-2000:])
            else:
                check(proc.returncode == 0, "validate refused a VM instance:\n" + output[-2000:])


if __name__ == "__main__":
    assert ANSIBLE, "ansible-playbook executable is not configured"
    doctor_reports()
    vm_render_unchanged()
    deploy_refuses_router()
    router_render()
    if failures:
        print("\n".join("FAIL: " + f for f in failures))
        sys.exit(1)
    print("router config: render, VM render, doctor reports, Deploy refusal and interface report passed")
