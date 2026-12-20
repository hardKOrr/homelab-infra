"""config_doctor.py -- validate the authored config/ tree against ansible/vars/CONTRACT.md §5.

Reports EVERY problem in one pass, each named by file and key path, then exits non-zero
if any of them is an error. Mutates nothing: it is safe to run at any time, and it runs
as the first step of every job so a missing key surfaces at the front door rather than
as a stack trace mid-provision.

Usage:
  bash ansible/scripts/config-doctor.sh [config-dir]   (finds a Python with PyYAML, then runs this)

config-dir defaults to <repo>/config. Secrets are never printed -- only whether they
resolved, and from where.

Two severities:
  ERROR   the platform cannot run: a required key is absent from both file and env.
  WARN    the platform runs, but something is incomplete or will fail later
          (e.g. vaultwarden.admin_token before bootstrap step 1 has produced it).

Secrets resolve from the environment as well as from a file, which is the recommended
shape -- see config.example/proxmox.yml:
  PROXMOX_API_TOKEN        <- proxmox.api_token_secret
  VAULTWARDEN_ADMIN_TOKEN  <- infrastructure vaultwarden.admin_token

In Seed mode the Vaultwarden admin token may resolve from the temporary slice-013
sink. In Vault mode lab-run exports the canonical vault value before this doctor runs.
"""
from pathlib import Path
import os
import re
import sys
import glob
import ipaddress

import yaml

CONFIG_DIR = sys.argv[1]
REPO_ROOT = os.path.abspath(sys.argv[2])
PROBLEMS = []          # (severity, file, key path, message)
DNS_PROVIDERS = ['none'] + sorted(
    name for name in os.listdir(os.path.join(REPO_ROOT, 'ansible/tasks/providers/dns'))
    if os.path.isdir(os.path.join(REPO_ROOT, 'ansible/tasks/providers/dns', name)))
REVERSE_PROXY_PROVIDERS = ['none'] + sorted(
    name for name in os.listdir(os.path.join(REPO_ROOT, 'ansible/tasks/providers/reverse_proxy'))
    if os.path.isdir(os.path.join(REPO_ROOT, 'ansible/tasks/providers/reverse_proxy', name)))

NOTIFICATIONS_PROVIDER_DIR = os.path.join(REPO_ROOT, 'ansible/tasks/providers/notifications')
NOTIFICATIONS_PROVIDERS = ['none'] + sorted(
    name for name in os.listdir(NOTIFICATIONS_PROVIDER_DIR)
    if os.path.isdir(os.path.join(NOTIFICATIONS_PROVIDER_DIR, name)))

MONITORING_PROVIDER_DIR = os.path.join(REPO_ROOT, 'ansible/tasks/providers/monitoring')
MONITORING_PROVIDERS = ['none'] + sorted(
    name for name in os.listdir(MONITORING_PROVIDER_DIR)
    if os.path.isdir(os.path.join(MONITORING_PROVIDER_DIR, name)))

SSO_PROVIDER_DIR = os.path.join(REPO_ROOT, 'ansible/tasks/providers/sso')
SSO_PROVIDERS = ['none'] + sorted(
    name for name in os.listdir(SSO_PROVIDER_DIR)
    if os.path.isdir(os.path.join(SSO_PROVIDER_DIR, name)))

FIREWALL_PROVIDER_DIR = os.path.join(REPO_ROOT, 'ansible/tasks/providers/firewall')
FIREWALL_PROVIDERS = ['none'] + sorted(
    name for name in os.listdir(FIREWALL_PROVIDER_DIR)
    if os.path.isdir(os.path.join(FIREWALL_PROVIDER_DIR, name)))

MAIL_PROVIDER_DIR = os.path.join(REPO_ROOT, 'ansible/tasks/providers/mail')
MAIL_PROVIDERS = ['none'] + sorted(
    name for name in os.listdir(MAIL_PROVIDER_DIR)
    if os.path.isdir(os.path.join(MAIL_PROVIDER_DIR, name)))

sys.path.insert(0, os.path.join(REPO_ROOT, "ansible", "scripts"))

from device_mode_validation import validate_device_modes
from router_validation import validate_dhcp_ranges, validate_router


def report(severity, where, key, message):
    PROBLEMS.append((severity, where, key, message))


def load(path):
    """Return (data, loaded). A missing file is not itself reported here."""
    if not os.path.isfile(path):
        return {}, False
    try:
        with open(path) as fh:
            data = yaml.safe_load(fh)
    except yaml.YAMLError as exc:
        report("ERROR", os.path.basename(path), "-", "not valid YAML: %s" % exc)
        return {}, False
    if data is None:
        return {}, True
    if not isinstance(data, dict):
        report("ERROR", os.path.basename(path), "-",
               "top level must be a mapping, found %s" % type(data).__name__)
        return {}, True
    return data, True


def dig(data, path):
    """Fetch a dotted key path, or None."""
    node = data
    for part in path.split("."):
        if not isinstance(node, dict):
            return None
        node = node.get(part)
    return node


def need(data, where, path, env_var=None, severity="ERROR"):
    """Require a non-empty value at `path`, optionally satisfiable by an env var."""
    if dig(data, path) not in (None, ""):
        return True
    if env_var and os.environ.get(env_var):
        return True
    hint = " (or set %s)" % env_var if env_var else ""
    report(severity, where, path, "required%s" % hint)
    return False


def vaultwarden_token_sink_holds_a_token():
    """True when the slice-013 token sink exists and carries a non-empty token.

    Mirrors the sink order in ansible/tasks/vaultwarden/token-sink.yml. Read-only and
    failure-tolerant: an unreadable candidate is simply not a match, because this
    function only decides whether to emit a warning.
    """
    candidates = [
        os.environ.get("VAULTWARDEN_TOKEN_SINK"),
        os.path.join(os.environ.get("LAB_SECRETS_DIR", "/etc/homelab-infra/secrets.d"),
                     "vaultwarden.env"),
        os.path.join(CONFIG_DIR, ".generated", "vaultwarden.env"),
    ]
    for path in candidates:
        if not path:
            continue
        try:
            with open(path) as fh:
                for line in fh:
                    if line.startswith("VAULTWARDEN_ADMIN_TOKEN="):
                        if line.split("=", 1)[1].strip():
                            return True
        except OSError:
            continue
    return False


def enum(data, where, path, allowed, required=True):
    value = dig(data, path)
    if value in (None, ""):
        if required:
            report("ERROR", where, path, "required -- one of %s" % " | ".join(allowed))
        return None
    if value not in allowed:
        report("ERROR", where, path,
               "%r is not recognised -- one of %s" % (value, " | ".join(allowed)))
    return value


def validate_mail_block(block, where, path_prefix, inherited=None, require_identity=False):
    """Validate a global mail block or an estate's non-secret mail overlay."""
    if block is None:
        return
    if not isinstance(block, dict):
        report("ERROR", where, path_prefix, "must be a mapping")
        return

    effective = dict(inherited or {})
    effective.update(block)
    provider = effective.get("provider") or "none"
    if "provider" in block and provider not in MAIL_PROVIDERS:
        report("ERROR", where, path_prefix + ".provider",
               "%r is not recognised -- one of %s" % (provider, " | ".join(MAIL_PROVIDERS)))

    if provider == "mailpit":
        # The instance's Deploy record supplies host, port and login.
        for field in ("instance", "from_address"):
            if effective.get(field) in (None, ""):
                report("ERROR", where, path_prefix + "." + field, "required")
    elif provider != "none":
        for field in ("host", "port", "from_address"):
            if effective.get(field) in (None, ""):
                report("ERROR", where, path_prefix + "." + field, "required")
        if require_identity and not block.get("from_address"):
            report("ERROR", where, path_prefix + ".from_address",
                   "required for an estate mail identity")

    encryption = effective.get("encryption")
    if encryption not in (None, "", "starttls", "tls", "none"):
        report("ERROR", where, path_prefix + ".encryption",
               "%r is not one of starttls, tls, none" % encryption)

    for secret_field in ("password", "api_key", "api_secret", "token"):
        if block.get(secret_field) not in (None, ""):
            report("ERROR", where, path_prefix + "." + secret_field,
                   "must not appear in tracked config -- store the credential in "
                   "Vaultwarden homelab-infra/mail or homelab-infra/estates/<estate>/mail")


# ── config/proxmox.yml ────────────────────────────────────────────────────────
PROXMOX_FILE = os.path.join(CONFIG_DIR, "proxmox.yml")
proxmox, found = load(PROXMOX_FILE)
proxmox_found = found
proxmox_body = proxmox.get("proxmox") if isinstance(proxmox, dict) else {}
proxmox_devices = (
    proxmox_body.get("devices", {}) if isinstance(proxmox_body, dict) else {}
)
if not isinstance(proxmox_devices, dict):
    proxmox_devices = {}
# Declared network names, read below and used again by the estate checks. Empty means
# "nothing to check against", never "check against nothing" -- a missing proxmox.yml is
# already its own error and must not produce a second, misleading one per estate.
network_names = set()
if not found:
    report("ERROR", "proxmox.yml", "-",
           "does not exist at %s -- bootstrap-rundeck.sh writes it; "
           "copy config.example/proxmox.yml if you are authoring it by hand" % PROXMOX_FILE)
else:
    for key in ("proxmox.api_host", "proxmox.node", "proxmox.api_user", "proxmox.api_token_id"):
        need(proxmox, "proxmox.yml", key)
    need(proxmox, "proxmox.yml", "proxmox.api_token_secret", env_var="PROXMOX_API_TOKEN")
    validate_device_modes(
        proxmox.get("proxmox"),
        lambda key, message: report("ERROR", "proxmox.yml", key, message),
    )
    if isinstance(proxmox_devices, dict):
        for name, declaration in proxmox_devices.items():
            if not isinstance(declaration, dict) or "stack" not in declaration:
                continue
            stack_name = declaration.get("stack")
            if not isinstance(stack_name, str) or not re.fullmatch(
                    r"[a-z0-9][a-z0-9-]*", stack_name):
                report("ERROR", "proxmox.yml", "proxmox.devices.%s.stack" % name,
                       "must be a lowercase logical stack name such as media")

    need(proxmox, "proxmox.yml", "proxmox.storage")

    # Classed placement is optional topology for multi-node labs. Basic installs use
    # proxmox.node and proxmox.storage; when any classed setting is authored, require
    # the complete map so those paths cannot silently fall back to a different node or
    # storage pool.
    pve = proxmox.get("proxmox")
    if isinstance(pve, dict):
        classed_placement = any(
            key in pve for key in ("node_roles", "storage_ids", "floating_vm_cpu_model")
        )
        roles = pve.get("node_roles")
        if classed_placement:
            if not isinstance(roles, dict):
                report("ERROR", "proxmox.yml", "proxmox.node_roles", "must be a mapping")
                roles = {}
            storage_node = roles.get("storage")
            if not isinstance(storage_node, str) or not storage_node.strip():
                report("ERROR", "proxmox.yml", "proxmox.node_roles.storage", "required")
                storage_node = ""
            compute_nodes = roles.get("compute")
            if not isinstance(compute_nodes, list) or not compute_nodes or any(
                not isinstance(node, str) or not node.strip() for node in compute_nodes
            ):
                report("ERROR", "proxmox.yml", "proxmox.node_roles.compute",
                       "must be a non-empty ordered list of Proxmox node names")
                compute_nodes = []
            elif len(set(compute_nodes)) != len(compute_nodes):
                report("ERROR", "proxmox.yml", "proxmox.node_roles.compute",
                       "must not repeat a node")
            if storage_node and storage_node in compute_nodes:
                report("ERROR", "proxmox.yml", "proxmox.node_roles",
                       "the pinned storage node must not be in the compute role")
        else:
            storage_node = ""
            compute_nodes = []

        node_addresses = pve.get("nodes")
        if (classed_placement or "nodes" in pve) and not isinstance(node_addresses, dict):
            report("ERROR", "proxmox.yml", "proxmox.nodes",
                   "must map every placement node name to an address")
            node_addresses = {}
        devices = pve.get("devices")
        device_nodes = ([device.get("node") for device in devices.values()
                         if isinstance(device, dict) and device.get("node")]
                        if isinstance(devices, dict) else [])
        if device_nodes and not isinstance(node_addresses, dict):
            report("ERROR", "proxmox.yml", "proxmox.nodes",
                   "must map every placement node name to an address")
            node_addresses = {}
        for node in ([storage_node] if isinstance(storage_node, str) else []) + compute_nodes + device_nodes:
            if node and (not isinstance(node_addresses, dict) or node not in node_addresses):
                report("ERROR", "proxmox.yml", "proxmox.nodes",
                       "must include every node named by node_roles or proxmox.devices")

        if classed_placement:
            storage_ids = pve.get("storage_ids")
            if not isinstance(storage_ids, dict):
                report("ERROR", "proxmox.yml", "proxmox.storage_ids", "must be a mapping")
                storage_ids = {}
            for key in ("database_vm", "floating_vm", "floating_lxc"):
                if not isinstance(storage_ids.get(key), str) or not storage_ids[key].strip():
                    report("ERROR", "proxmox.yml", "proxmox.storage_ids." + key, "required")
            cpu_model = pve.get("floating_vm_cpu_model")
            if not isinstance(cpu_model, str) or not cpu_model.strip():
                report("ERROR", "proxmox.yml", "proxmox.floating_vm_cpu_model", "required")
            elif cpu_model.strip().lower() == "host":
                report("ERROR", "proxmox.yml", "proxmox.floating_vm_cpu_model",
                       "must be migratable; host is not permitted")

        storage_nodes = pve.get("storage_nodes")
        if storage_nodes is not None:
            if not isinstance(storage_nodes, list) or any(
                    not isinstance(node, str) or not node.strip() for node in storage_nodes):
                report("ERROR", "proxmox.yml", "proxmox.storage_nodes",
                       "must be a list of Proxmox node names")
            elif len(set(storage_nodes)) != len(storage_nodes):
                report("ERROR", "proxmox.yml", "proxmox.storage_nodes",
                       "must not repeat a node")
            elif isinstance(node_addresses, dict):
                for node in storage_nodes:
                    if node not in node_addresses and node != pve.get("node"):
                        report("ERROR", "proxmox.yml", "proxmox.storage_nodes",
                               "must name a node in proxmox.nodes or proxmox.node")

        firewall = pve.get("firewall", {})
        if not isinstance(firewall, dict):
            report("ERROR", "proxmox.yml", "proxmox.firewall", "must be a mapping")
            firewall = {}
        firewall_enabled = firewall.get("enabled", False)
        if not isinstance(firewall_enabled, bool):
            report("ERROR", "proxmox.yml", "proxmox.firewall.enabled",
                   "must be a boolean")
            firewall_enabled = False
        for key in ("management_sources", "storage_clients"):
            cidrs = firewall.get(key, [])
            if not isinstance(cidrs, list):
                report("ERROR", "proxmox.yml", "proxmox.firewall." + key,
                       "must be a list of CIDRs")
                continue
            if firewall_enabled and key == "management_sources" and not cidrs:
                report("ERROR", "proxmox.yml", "proxmox.firewall.management_sources",
                       "must contain at least one CIDR when the baseline is enabled")
            for index, cidr in enumerate(cidrs):
                if not isinstance(cidr, str) or not cidr.strip():
                    report("ERROR", "proxmox.yml",
                           "proxmox.firewall.%s.%d" % (key, index),
                           "must be a non-empty CIDR")
                    continue
                try:
                    ipaddress.ip_network(cidr, strict=False)
                except ValueError:
                    report("ERROR", "proxmox.yml",
                           "proxmox.firewall.%s.%d" % (key, index),
                           "must be a valid IPv4 or IPv6 CIDR")
        if firewall_enabled and isinstance(node_addresses, dict):
            for node, address in node_addresses.items():
                try:
                    ipaddress.ip_address(address)
                except (TypeError, ValueError):
                    report("ERROR", "proxmox.yml", "proxmox.nodes." + str(node),
                           "must be an IP address when the Proxmox firewall baseline is enabled")

    networks = proxmox.get("networks")
    network_names = set(networks) if isinstance(networks, dict) else set()
    if not isinstance(networks, dict) or not networks:
        report("ERROR", "proxmox.yml", "networks",
               "at least one named network is required")
    else:
        # A named band INHERITS from `default`, exactly as tasks/network/generate-ip.yml
        # merges `networks.default` under the selected network before allocating. That is
        # the whole point of the model: two bands in one flat subnet differ by one number
        # each, and segmenting later means giving a band its own cidr/gateway/vlan. Judging
        # each network in isolation demanded four keys per band, contradicted the runtime
        # AND config.example/proxmox.yml's own "keys you do not repeat are inherited"
        # comment, and rejected the file bootstrap-rundeck.sh writes. So the four keys are
        # required on the EFFECTIVE config, which is what a guest is actually built from.
        default_net = networks.get("default")
        if not isinstance(default_net, dict):
            default_net = {}
        for name, net in networks.items():
            base = "networks.%s" % name
            if not isinstance(net, dict):
                report("ERROR", "proxmox.yml", base, "must be a mapping")
                continue
            effective = dict(default_net)
            effective.update(net)
            for key in ("cidr", "gateway", "dns_servers", "bridge"):
                if effective.get(key) in (None, "", []):
                    inherited = "" if name == "default" else " (and networks.default declares none)"
                    report("ERROR", "proxmox.yml", "%s.%s" % (base, key),
                           "required" + inherited)
            if effective.get("cidr") == "dhcp":
                report("WARN", "proxmox.yml", "%s.cidr" % base,
                       "dhcp -- every app on this network must set an explicit vmid")

    for key in ("ansible.ssh_user", "ansible.ssh_public_key"):
        need(proxmox, "proxmox.yml", key)


# ── config/infrastructure.yml ─────────────────────────────────────────────────
INFRA_FILE = os.path.join(CONFIG_DIR, "infrastructure.yml")
infra, found = load(INFRA_FILE)
default_estate = ""
legacy_instance_names = []
if not found:
    report("ERROR", "infrastructure.yml", "-",
           "does not exist at %s -- bootstrap-rundeck.sh writes it; "
           "copy config.example/infrastructure.yml if you are authoring it by hand" % INFRA_FILE)
else:
    domains = infra.get("domains")
    if not infra.get("domain") and not domains:
        report("ERROR", "infrastructure.yml", "domain",
               "required -- a domain scalar, or a domains map of named estates")
    if domains is not None:
        if not isinstance(domains, dict) or not domains:
            report("ERROR", "infrastructure.yml", "domains",
                   "must be a non-empty mapping of estate name to estate")
        else:
            defaults = [n for n, e in domains.items()
                        if isinstance(e, dict) and e.get("default")]
            if len(defaults) > 1:
                report("ERROR", "infrastructure.yml", "domains",
                       "more than one estate declares default: true (%s)" % ", ".join(defaults))
            if len(domains) > 1 and not defaults:
                report("ERROR", "infrastructure.yml", "domains",
                       "a multi-estate map must declare exactly one default: true -- "
                       "declaration order must not decide which estate is unnamed")
            default_estate = defaults[0] if defaults else next(iter(domains))
            for name, estate in domains.items():
                if not isinstance(name, str) or not re.fullmatch(r"[a-z0-9][a-z0-9-]*", name):
                    report("ERROR", "infrastructure.yml", "domains",
                           "estate names become instance-name segments -- use lowercase "
                           "letters, digits and hyphens only (got %r)" % name)
                if not isinstance(estate, dict) or not estate.get("domain"):
                    report("ERROR", "infrastructure.yml", "domains.%s.domain" % name, "required")
                # An estate's network is the VLAN its guests land on. A typo here does not
                # fail loudly at deploy time -- it resolves to nothing, falls through to
                # `default`, and puts the estate's guests on the shared broadcast domain
                # the estate exists to leave. So it is checked where it is written.
                estate_network = estate.get("network") if isinstance(estate, dict) else None
                if estate_network and network_names and estate_network not in network_names:
                    report("ERROR", "infrastructure.yml", "domains.%s.network" % name,
                           "%r is not a network declared in proxmox.yml (declared: %s)"
                           % (estate_network, ", ".join(sorted(network_names)) or "none"))
                # Per-estate DNS selection: the non-secret half of a provider the
                # estate's records are written to. Same enum and same address rule as
                # the lab-wide dns block below, because it lands in the same place.
                estate_dns = estate.get("dns") if isinstance(estate, dict) else None
                if estate_dns is not None:
                    if not isinstance(estate_dns, dict):
                        report("ERROR", "infrastructure.yml", "domains.%s.dns" % name,
                               "must be a mapping (provider, host)")
                    else:
                        estate_provider = estate_dns.get("provider")
                        if estate_provider not in [None, "", *DNS_PROVIDERS]:
                            report("ERROR", "infrastructure.yml",
                                   "domains.%s.dns.provider" % name,
                                   "%r is not one of %s"
                                   % (estate_provider, ", ".join(DNS_PROVIDERS)))
                        elif estate_provider not in (None, "", "none") \
                                and not estate_dns.get("instance") \
                                and not estate_dns.get("host") \
                                and not dig(infra, "dns.host") \
                                and not dig(infra, "dns.instance"):
                            report("ERROR", "infrastructure.yml",
                                   "domains.%s.dns.host" % name,
                                   "required for provider %r -- the estate inherits "
                                   "dns.host when the lab-wide block names one, and "
                                   "this lab's does not" % estate_provider)

                # Mail identity is the one estate-visible part of the otherwise global
                # relay. It overlays the global non-secret settings, so host/port and
                # encryption may be omitted when estates share a relay. from_address is
                # required when an estate opts into its own mail block; that prevents a
                # block containing only a display name from silently retaining the
                # default estate's From-domain.
                estate_mail = estate.get("mail") if isinstance(estate, dict) else None
                if estate_mail is not None:
                    validate_mail_block(
                        estate_mail,
                        "infrastructure.yml",
                        "domains.%s.mail" % name,
                        inherited=infra.get("mail") if isinstance(infra.get("mail"), dict) else {},
                        require_identity=True,
                    )

                legacy_instances = (
                    estate.get("legacy_instances", [])
                    if isinstance(estate, dict) else []
                )
                if isinstance(estate, dict) and "legacy_instances" in estate:
                    key = "domains.%s.legacy_instances" % name
                    if name != default_estate:
                        report("ERROR", "infrastructure.yml", key,
                               "legacy instances may be assigned only to the default estate")
                    if len(domains) < 2:
                        report("ERROR", "infrastructure.yml", key,
                               "only valid when the lab declares multiple estates")
                    if not isinstance(legacy_instances, list):
                        report("ERROR", "infrastructure.yml", key,
                               "must be a list of exact existing config/apps instance names")
                    else:
                        invalid_names = [
                            instance for instance in legacy_instances
                            if not isinstance(instance, str)
                            or not re.fullmatch(r"[a-z0-9][a-z0-9-]*", instance)
                        ]
                        if invalid_names:
                            report("ERROR", "infrastructure.yml", key,
                                   "entries must use lowercase letters, digits and hyphens")
                        duplicates = sorted({
                            instance for instance in legacy_instances
                            if isinstance(instance, str)
                            and legacy_instances.count(instance) > 1
                        })
                        if duplicates:
                            report("ERROR", "infrastructure.yml", key,
                                   "duplicate instance name(s): %s"
                                   % ", ".join(duplicates))
                        if name == default_estate:
                            legacy_instance_names.extend(
                                instance for instance in legacy_instances
                                if isinstance(instance, str)
                            )

    # A pending endpoint is a complete slot config, not an overlay on current.
    next_choices = yaml.safe_load((Path(REPO_ROOT) / "ansible/vars/providers.yml").read_text())["homelabinfra_provider_choices"]
    next_choices["dns"] = DNS_PROVIDERS
    next_choices["firewall"] = FIREWALL_PROVIDERS
    next_choices["reverse_proxy"] = REVERSE_PROXY_PROVIDERS
    next_choices["notifications"] = NOTIFICATIONS_PROVIDERS
    next_choices["monitoring"] = MONITORING_PROVIDERS
    next_choices["sso"] = SSO_PROVIDERS
    next_choices["mail"] = MAIL_PROVIDERS
    for slot, choices in next_choices.items():
        current = infra.get(slot) or {}
        if not isinstance(current, dict) or "next" not in current:
            continue
        pending = current["next"]
        field = slot + ".next"
        if not isinstance(pending, dict):
            report("ERROR", "infrastructure.yml", field, "must be a mapping")
            continue
        selected = enum(infra, "infrastructure.yml", field + ".provider", choices)
        if selected and selected != "none":
            if not pending.get("instance") and not pending.get("host"):
                report("ERROR", "infrastructure.yml", field,
                       "requires instance or host, independently of " + slot)
            metadata = (Path(REPO_ROOT) / "ansible/tasks/providers/reverse_proxy"
                        / selected / "provider.yml")
            external = (slot == "reverse_proxy" and selected in choices
                        and metadata.is_file()
                        and (yaml.safe_load(metadata.read_text()) or {}).get("app") == "none")
            if slot not in ("dns", "firewall", "mail") and not pending.get("instance") \
                    and not (external and pending.get("host")):
                report("ERROR", "infrastructure.yml", field + ".instance", "is required")
        identity = lambda block: (block.get("provider", "none"),
                                  block.get("instance") or block.get("host") or "")
        if identity(pending) == identity(current):
            report("ERROR", "infrastructure.yml", field,
                   field + " names the same provider and instance or host as " + slot)

    provider = enum(infra, "infrastructure.yml", "reverse_proxy.provider",
                    REVERSE_PROXY_PROVIDERS)
    if provider and provider != "none":
        need(infra, "infrastructure.yml", "reverse_proxy.instance")

    provider = enum(infra, "infrastructure.yml", "sso.provider", SSO_PROVIDERS)
    if provider in SSO_PROVIDERS and provider != "none" and (
            yaml.safe_load((Path(SSO_PROVIDER_DIR) / provider / "provider.yml").read_text())
            or {}).get("app", "none") != "none":
        need(infra, "infrastructure.yml", "sso.instance")

    provider = enum(infra, "infrastructure.yml", "notifications.provider",
                    NOTIFICATIONS_PROVIDERS)
    if provider and provider != "none":
        need(infra, "infrastructure.yml", "notifications.instance")

    # An absent block means uptime_kuma on the instance uptime-kuma, so only an explicit
    # provider is checked and an explicit instance is optional.
    enum(infra, "infrastructure.yml", "monitoring.provider", MONITORING_PROVIDERS, required=False)

    provider = enum(infra, "infrastructure.yml", "dns.provider",
                    DNS_PROVIDERS)
    if provider and provider != "none":
        # An in-lab DNS guest is named by instance and resolved from inventory; an
        # external one (the common case -- OPNsense on the router) needs an address.
        if not dig(infra, "dns.instance") and not dig(infra, "dns.host"):
            report("ERROR", "infrastructure.yml", "dns.host",
                   "required for provider %r unless dns.instance names a guest "
                   "this platform created" % provider)

    # The firewall an app's declared network access is opened on (app_config.firewall,
    # the provider's open-access.yml). Its API key/secret live in the
    # homelab-infra/firewall vault item, never here.
    provider = enum(infra, "infrastructure.yml", "firewall.provider", FIREWALL_PROVIDERS,
                    required=False)
    if provider and provider != "none":
        need(infra, "infrastructure.yml", "firewall.host")
        interfaces = dig(infra, "firewall.interfaces")
        if not isinstance(interfaces, list) or not interfaces or not all(
                isinstance(entry, dict) and entry.get("cidr") and entry.get("interface")
                for entry in interfaces):
            report("ERROR", "infrastructure.yml", "firewall.interfaces",
                   "a list of {cidr, interface} naming the OPNsense interface each guest "
                   "network enters on, e.g. [{cidr: 192.168.40.0/24, interface: opt4}]")

    firewall = infra.get("firewall") if isinstance(infra.get("firewall"), dict) else {}
    firewall_base = firewall.get("base")
    if firewall_base is not None:
        if not isinstance(firewall_base, dict):
            report("ERROR", "infrastructure.yml", "firewall.base", "must be a mapping")
        else:
            enabled = firewall_base.get("enabled", False)
            if not isinstance(enabled, bool):
                report("ERROR", "infrastructure.yml", "firewall.base.enabled",
                       "must be true or false")
            elif enabled:
                if firewall.get("provider", "none") == "none":
                    report("ERROR", "infrastructure.yml", "firewall.base.enabled",
                           "requires a firewall.provider")
                if not firewall.get("host"):
                    report("ERROR", "infrastructure.yml", "firewall.host",
                           "required when firewall.base.enabled is true")

            aliases = firewall_base.get("aliases", {})
            if not isinstance(aliases, dict):
                report("ERROR", "infrastructure.yml", "firewall.base.aliases",
                       "must be a mapping of alias name to address/CIDR list")
                aliases = {}
            for name, addresses in aliases.items():
                key = "firewall.base.aliases.%s" % name
                if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", name):
                    report("ERROR", "infrastructure.yml", key,
                           "alias names must start with a letter and contain only letters, digits and underscores")
                if not isinstance(addresses, list) or not addresses:
                    report("ERROR", "infrastructure.yml", key,
                           "must be a non-empty list of addresses or CIDRs")
                    continue
                for address in addresses:
                    try:
                        ipaddress.ip_network(str(address), strict=False)
                    except ValueError:
                        report("ERROR", "infrastructure.yml", key,
                               "entries must be valid IPv4 or IPv6 addresses/CIDRs")

            rules = firewall_base.get("rules", [])
            if not isinstance(rules, list):
                report("ERROR", "infrastructure.yml", "firewall.base.rules",
                       "must be a list of rule mappings")
                rules = []
            rule_names = set()
            rule_ports = set()
            for index, rule in enumerate(rules):
                key = "firewall.base.rules[%d]" % index
                if not isinstance(rule, dict):
                    report("ERROR", "infrastructure.yml", key, "must be a mapping")
                    continue
                name = rule.get("name")
                if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 _.-]*", name):
                    report("ERROR", "infrastructure.yml", key + ".name",
                           "must start with a letter or digit and contain only letters, digits, spaces, dots, underscores or hyphens")
                elif name in rule_names:
                    report("ERROR", "infrastructure.yml", key + ".name",
                           "duplicates another firewall.base rule name")
                else:
                    rule_names.add(name)

                interface = rule.get("interface")
                if not isinstance(interface, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+", interface):
                    report("ERROR", "infrastructure.yml", key + ".interface",
                           "must name one OPNsense interface")

                for field in ("source", "destination"):
                    reference = rule.get(field)
                    if not isinstance(reference, str) or (reference != "any" and reference not in aliases):
                        report("ERROR", "infrastructure.yml", key + "." + field,
                               "must be `any` or a name declared in firewall.base.aliases")

                protocol = rule.get("protocol")
                protocols = ("TCP", "UDP", "TCP/UDP", "ICMP", "any")
                normalized_protocol = (
                    "any" if isinstance(protocol, str) and protocol.lower() == "any"
                    else protocol.upper() if isinstance(protocol, str) else None
                )
                if normalized_protocol not in protocols:
                    report("ERROR", "infrastructure.yml", key + ".protocol",
                           "must be TCP, UDP, TCP/UDP, ICMP or any")

                if normalized_protocol == "ICMP":
                    rule_families = set()
                    for field in ("source", "destination"):
                        reference = rule.get(field)
                        addresses = aliases.get(reference, []) if isinstance(reference, str) else []
                        if reference != "any" and isinstance(addresses, list):
                            for address in addresses:
                                try:
                                    rule_families.add(
                                        ipaddress.ip_network(str(address), strict=False).version)
                                except ValueError:
                                    pass  # The alias address error is reported above.
                    if len(rule_families) > 1:
                        report("ERROR", "infrastructure.yml", key + ".protocol",
                               "ICMP rules cannot mix IPv4 and IPv6 aliases; split them into "
                               "family-specific rules")

                if "ports" not in rule:
                    report("ERROR", "infrastructure.yml", key + ".ports",
                           "required as a list of destination ports, or [] for any")
                ports = rule.get("ports", [])
                if not isinstance(ports, list):
                    report("ERROR", "infrastructure.yml", key + ".ports",
                           "must be a list of destination ports, or [] for any")
                    ports = []
                elif ports and normalized_protocol not in ("TCP", "UDP", "TCP/UDP"):
                    report("ERROR", "infrastructure.yml", key + ".ports",
                           "only TCP and UDP rules can declare destination ports")
                for port in ports:
                    if isinstance(port, bool) or not re.fullmatch(r"[0-9]+(?:-[0-9]+)?", str(port)):
                        report("ERROR", "infrastructure.yml", key + ".ports",
                               "ports must be numbers or numeric ranges from 1 to 65535")
                        continue
                    limits = [int(piece) for piece in str(port).split("-")]
                    if any(value < 1 or value > 65535 for value in limits) \
                            or (len(limits) == 2 and limits[0] > limits[1]):
                        report("ERROR", "infrastructure.yml", key + ".ports",
                               "ports must be numbers or numeric ranges from 1 to 65535")
                    if name:
                        generated_name = name + (" port " + str(port) if len(ports) > 1 else "")
                        if generated_name in rule_ports:
                            report("ERROR", "infrastructure.yml", key + ".ports",
                                   "duplicates a rendered firewall.base rule description")
                        rule_ports.add(generated_name)

                action = rule.get("action")
                if not isinstance(action, str) or action.lower() not in ("pass", "block", "reject"):
                    report("ERROR", "infrastructure.yml", key + ".action",
                           "must be pass, block or reject")

                sequence = rule.get("sequence")
                if sequence is not None and (isinstance(sequence, bool)
                                             or not re.fullmatch(r"[0-9]+", str(sequence))
                                             or int(sequence) < 1):
                    report("ERROR", "infrastructure.yml", key + ".sequence",
                           "must be a positive rule priority")

    # Mail is always an external relay -- this platform never runs an SMTP server, so
    # unlike dns/pihole there is no in-lab instance option; a configured provider always
    # needs an address. The credential is never authored here at all -- it lives in
    # homelab-infra/mail, or in homelab-infra/estates/<estate>/mail for a relay that
    # requires a separate login.
    #
    # Optional and defaults to disabled: this key did not exist before this contract, so
    # every checkout without a mail: block must keep passing exactly as resolve-mail.yml
    # already treats an absent provider as `enabled: false`.
    global_mail = infra.get("mail")
    validate_mail_block(global_mail, "infrastructure.yml", "mail")
    if isinstance(global_mail, dict) and isinstance(global_mail.get("next"), dict):
        validate_mail_block(global_mail["next"], "infrastructure.yml", "mail.next")

    need(infra, "infrastructure.yml", "backups.datastore_path")

    # Produced during Seed mode, then supplied from encrypted control-plane storage or
    # the canonical vault item. It never needs to remain in authored config.
    if not vaultwarden_token_sink_holds_a_token():
        need(infra, "infrastructure.yml", "vaultwarden.admin_token",
             env_var="VAULTWARDEN_ADMIN_TOKEN", severity="WARN")


# ── The lab's router and each network's DHCP range ────────────────────────────
# firewall.router (infrastructure.yml) serves the networks it lists; a network's own
# dhcp.range must lie inside its cidr, clear of every address fixed another way.
_router_networks = proxmox.get("networks") if isinstance(proxmox, dict) else None
if not isinstance(_router_networks, dict):
    _router_networks = {}
_router_served = validate_router(
    infra if isinstance(infra, dict) else {}, _router_networks,
    lambda where, key, message: report("ERROR", where, key, message),
    FIREWALL_PROVIDER_DIR)
_facts, _ = load(os.path.join(CONFIG_DIR, ".generated", "facts.yml"))
validate_dhcp_ranges(
    _router_networks, _router_served, _facts,
    lambda where, key, message: report("ERROR", where, key, message))


# ── config/apps/<instance>.yml ────────────────────────────────────────────────
# Instance files are override layers over vars/app-defaults/<app>.yml, so almost every
# key is optional. What is checked is shape: a recursive merge means replacing a mapping
# with a scalar silently clobbers the whole subtree (ansible/vars/contract/app-layering.md).
IDENTITY_MODES = ["none", "catalog", "oidc", "forward_auth"]
MAPPING_KEYS = ["proxmox", "app", "routing", "update", "resources", "network", "firewall"]

app_files = sorted(glob.glob(os.path.join(CONFIG_DIR, "apps", "*.yml")))
seen_app_instances = set()
estate_names = set((infra.get("domains") or {}).keys()) if isinstance(infra, dict) else set()
catalog, catalog_found = load(os.path.join(REPO_ROOT, "catalog", "applications.yml"))
catalog_apps = catalog.get("applications", {}) if catalog_found else {}
estate_scoped_slugs = sorted(
    slug for slug, entry in catalog_apps.items()
    if isinstance(entry, dict) and entry.get("scope") == "estate"
)

for path in app_files:
    where = "apps/" + os.path.basename(path)
    instance = os.path.basename(path)[:-4]
    seen_app_instances.add(instance)
    data, _ = load(path)
    if not isinstance(data, dict):
        continue

    for key in MAPPING_KEYS:
        if key in data and not isinstance(data[key], dict):
            report("ERROR", where, key,
                   "must be a mapping -- a scalar here clobbers the whole default subtree")

    if "hosting" in data and not isinstance(data["hosting"], dict):
        report("ERROR", where, "hosting",
               "must be a mapping -- write hosting.method: docker|kubernetes|native, "
               "not a scalar such as `hosting: appliance`")

    if "stack" in data and isinstance(data["stack"], dict):
        report("ERROR", where, "stack", "must be a scalar stack name, e.g. media")

    app_config = data.get("app")
    if isinstance(app_config, dict):
        mqtt = app_config.get("mqtt", {})
        if isinstance(mqtt, dict) and mqtt.get("instance") and mqtt.get("host"):
            report("ERROR", where, "app.mqtt.instance",
                   "cannot be combined with app.mqtt.host -- choose a named broker or a manual host")
        gpu_device = app_config.get("gpu_device")
        if gpu_device not in (None, ""):
            if not isinstance(gpu_device, str) or not gpu_device.strip():
                report("ERROR", where, "app.gpu_device",
                       "must name a proxmox.devices declaration")
            elif proxmox_found and gpu_device not in proxmox_devices:
                report("ERROR", where, "app.gpu_device",
                       "%r is not declared under proxmox.devices" % gpu_device)

    # The platform reserves the leading-underscore tag grammar: `_+` ownership, `_-` machine
    # facts, `_.` topology, and `_<instance>` for applications. An instance whose name began
    # with one of those characters would produce a tag in the wrong lane, and its withdrawal
    # would then either miss it or delete something the guest needs. Refused here, at the
    # only place a name is authored, rather than mangled later.
    if not re.match(r"^[A-Za-z0-9]", instance):
        report("ERROR", where, "filename",
               "instance names must start with a letter or digit -- the leading characters "
               "_ + - . are reserved by the Proxmox tag grammar")

    if "routing" in data and isinstance(data["routing"], dict):
        routing = data["routing"]
        if "auth" in routing:
            report("WARN", where, "routing.auth",
                   "superseded by routing.identity (%s) -- nothing reads it"
                   % " | ".join(IDENTITY_MODES))
        if routing.get("identity") not in (None, "") and routing["identity"] not in IDENTITY_MODES:
            report("ERROR", where, "routing.identity",
                   "%r is not recognised -- one of %s"
                   % (routing["identity"], " | ".join(IDENTITY_MODES)))
        estate = routing.get("estate")
        if estate and estate_names and estate not in estate_names:
            report("ERROR", where, "routing.estate",
                   "%r is not declared under domains: in infrastructure.yml (have: %s)"
                   % (estate, ", ".join(sorted(estate_names))))

    if len(estate_names) > 1:
        owner = max(
            (slug for slug in estate_scoped_slugs
             if instance == slug or instance.startswith(slug + "-")),
            key=len,
            default=None,
        )
        if owner:
            routing = data.get("routing") if isinstance(data.get("routing"), dict) else {}
            selected_estate = routing.get("estate") or default_estate
            expected = "%s-%s" % (owner, selected_estate)
            is_legacy_default = (
                instance in legacy_instance_names
                and selected_estate == default_estate
            )
            if (instance != expected and not instance.startswith(expected + "-")
                    and not is_legacy_default):
                report("ERROR", where, "-",
                       "multi-estate instance for estate %s must be named %s[-<variant>] "
                       "or be an explicitly listed legacy default-estate instance"
                       % (selected_estate, expected))

    if instance != instance.strip() or "/" in instance or " " in instance:
        report("ERROR", where, "-",
               "the filename is the instance name and becomes a hostname -- "
               "use lowercase letters, digits and hyphens only")

for instance in legacy_instance_names:
    key = "domains.%s.legacy_instances" % default_estate
    owner = max(
        (slug for slug in estate_scoped_slugs
         if instance == slug or instance.startswith(slug + "-")),
        key=len,
        default=None,
    )
    if owner is None:
        report("ERROR", "infrastructure.yml", key,
               "%s does not name an estate-scoped application instance" % instance)
        continue
    canonical_prefixes = ["%s-%s" % (owner, estate) for estate in estate_names]
    if any(instance == prefix or instance.startswith(prefix + "-")
           for prefix in canonical_prefixes):
        report("ERROR", "infrastructure.yml", key,
               "%s already uses a canonical estate name; remove it from the legacy list"
               % instance)
    if instance not in seen_app_instances:
        report("ERROR", "infrastructure.yml", key,
               "config/apps/%s.yml does not exist" % instance)


# ── Report ────────────────────────────────────────────────────────────────────
errors = [p for p in PROBLEMS if p[0] == "ERROR"]
warnings = [p for p in PROBLEMS if p[0] == "WARN"]

print("config-doctor: %s" % CONFIG_DIR)
print("  proxmox.yml         %s" % ("present" if os.path.isfile(PROXMOX_FILE) else "MISSING"))
print("  infrastructure.yml  %s" % ("present" if os.path.isfile(INFRA_FILE) else "MISSING"))
print("  apps/               %d instance file(s)" % len(app_files))
print("  proxmox token       %s" % (
    "from PROXMOX_API_TOKEN (environment)" if os.environ.get("PROXMOX_API_TOKEN")
    else "from config/proxmox.yml" if dig(proxmox, "proxmox.api_token_secret")
    else "NOT RESOLVED"))
print("")

if not PROBLEMS:
    print("OK -- no problems found.")
    sys.exit(0)

width = max(len(p[1]) for p in PROBLEMS)
for severity in ("ERROR", "WARN"):
    for _, where, key, message in [p for p in PROBLEMS if p[0] == severity]:
        print("%-5s  %-*s  %s: %s" % (severity, width, where, key, message))

print("")
print("%d error(s), %d warning(s)" % (len(errors), len(warnings)))
sys.exit(1 if errors else 0)
