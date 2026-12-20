#!/usr/bin/env python3
"""Config Doctor, precedence, estates, mail, public DNS validation, provider gates, networks.

Guards against: config precedence, validation and provider-gate rules that Config Doctor must enforce.
"""

import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

import yaml
from ansible.parsing.dataloader import DataLoader
from ansible.template import Templar

repo = Path(__file__).resolve().parents[1]
fixtures = repo / "gate/fixtures/config-loading"
os.environ["ANSIBLE_CONFIG"] = str(repo / "ansible/ansible.cfg")


def render(expr, **ctx):
    return Templar(loader=DataLoader(), variables=ctx).template(expr)


def check(label, got, want):
    assert got == want, f"{label}: expected {want!r}, got {got!r}"


def public_dns_contract():
    plugin_path = repo / "ansible/roles/caddy/filter_plugins/public_dns.py"
    spec = importlib.util.spec_from_file_location("public_dns_filter", plugin_path)
    if spec is None or spec.loader is None:
        raise SystemExit("could not load the Caddy public DNS validation filter")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    validate = module.public_dns_errors

    def estate(name="personal", domain="personal.example.test", config=None,
               provider="cloudflare", credentials=True):
        return {
            "name": name,
            "domain": domain,
            "dns_challenge_provider": provider,
            "has_dns_challenge_credentials": credentials,
            "public_dns": {} if config is None else config,
        }

    def errors(config=None, estates=None):
        return validate({} if config is None else config,
                        [estate()] if estates is None else estates)

    enabled = {"enabled": True}
    good_lookup = {
        "source": "lookup",
        "urls": ["https://one.example.test/ip", "https://two.example.test/ip"],
    }
    good_cname = {"source": "cname", "target": "dynamic.operator.example.net"}

    check("public_dns absent is inert", validate({}, []), [])
    check(
        "disabled estate needs neither challenge credentials nor address",
        errors(estates=[estate(config={"enabled": False}, credentials=False)]),
        [],
    )
    check(
        "adopt_existing is accepted for an enabled estate",
        errors({"address": good_lookup}, [estate(config={"enabled": True, "adopt_existing": True})]),
        [],
    )
    for index, config in enumerate(
        (
            {"address": {"source": "static", "address": "203.0.113.10"}},
            {"families": ["ipv6"], "address": {"source": "static", "address": "2001:db8::10"}},
            {"allow_private": True, "address": {"source": "static", "address": "192.168.1.10"}},
            {"address": good_lookup},
            {"address": good_cname},
        ),
        start=1,
    ):
        check(f"public_dns source {index} validates", errors(config, [estate(config=enabled)]), [])

    restricted_message = (
        "public_dns.address.address must not be private, loopback, link-local, "
        "or CGNAT unless public_dns.allow_private is true."
    )
    rejected = (
        ("missing address", {}, [estate(config=enabled)],
         "public_dns.address.source must be static, lookup, or cname."),
        ("unsupported address source", {"address": {"source": "automatic"}}, [estate(config=enabled)],
         "public_dns.address.source must be static, lookup, or cname."),
        ("invalid static IP", {"address": {"source": "static", "address": "not-an-ip"}}, [estate(config=enabled)],
         "public_dns.address.address must be a valid IP address."),
        ("static source without an address", {"address": {"source": "static"}}, [estate(config=enabled)],
         "public_dns.address.address must be a valid IP address."),
        ("static address with an unlisted family", {"families": ["ipv4"], "address": {"source": "static", "address": "2001:db8::10"}}, [estate(config=enabled)],
         "public_dns.address.address must match one of public_dns.families."),
        ("RFC 1918 address", {"address": {"source": "static", "address": "192.168.1.10"}}, [estate(config=enabled)], restricted_message),
        ("loopback address", {"address": {"source": "static", "address": "127.0.0.1"}}, [estate(config=enabled)], restricted_message),
        ("link-local address", {"address": {"source": "static", "address": "169.254.1.10"}}, [estate(config=enabled)], restricted_message),
        ("CGNAT address", {"address": {"source": "static", "address": "100.64.0.1"}}, [estate(config=enabled)], restricted_message),
        ("IPv6 ULA address", {"families": ["ipv6"], "address": {"source": "static", "address": "fd00::1"}}, [estate(config=enabled)], restricted_message),
        ("IPv6 loopback address", {"families": ["ipv6"], "address": {"source": "static", "address": "::1"}}, [estate(config=enabled)], restricted_message),
        ("IPv6 link-local address", {"families": ["ipv6"], "address": {"source": "static", "address": "fe80::1"}}, [estate(config=enabled)], restricted_message),
        ("CNAME under the enabled estate", {"address": {"source": "cname", "target": "ddns.personal.example.test"}}, [estate(config=enabled)],
         "public_dns.address.target must be a valid hostname outside every enabled estate's domain."),
        ("CNAME under another enabled estate", {"address": {"source": "cname", "target": "ddns.beta.example.test"}}, [estate(config=enabled), estate("beta", "beta.example.test", enabled)],
         "public_dns.address.target must be a valid hostname outside every enabled estate's domain."),
        ("invalid CNAME hostname", {"address": {"source": "cname", "target": "https://ddns.example.net"}}, [estate(config=enabled)],
         "public_dns.address.target must be a valid hostname outside every enabled estate's domain."),
        ("lookup with one URL", {"address": {"source": "lookup", "urls": ["https://one.example.test/ip"]}}, [estate(config=enabled)],
         "public_dns.address.urls must contain at least two HTTPS echo URLs."),
        ("lookup with HTTP", {"address": {"source": "lookup", "urls": ["http://one.example.test/ip", "https://two.example.test/ip"]}}, [estate(config=enabled)],
         "public_dns.address.urls must contain valid HTTPS echo URLs."),
        ("lookup URL string instead of list", {"address": {"source": "lookup", "urls": "https://one.example.test/ip"}}, [estate(config=enabled)],
         "public_dns.address.urls must be a list of HTTPS echo URLs."),
        ("unknown global key", {"publish_apps": True}, [], "public_dns has unsupported key 'publish_apps'."),
        ("unknown address key", {"address": {"source": "static", "address": "203.0.113.10", "api_token": None}}, [estate(config=enabled)],
         "public_dns.address has unsupported key 'api_token'."),
        ("source-inappropriate address key", {"address": {"source": "static", "address": "203.0.113.10", "urls": []}}, [estate(config=enabled)],
         "public_dns.address has unsupported key 'urls'."),
        ("invalid TTL", {"ttl": 0}, [], "public_dns.ttl must be a positive integer."),
        ("invalid families", {"families": ["ipv5"]}, [],
         "public_dns.families must be a non-empty list containing only ipv4 and/or ipv6."),
        ("invalid allow_private", {"allow_private": "false"}, [], "public_dns.allow_private must be true or false."),
        ("estate-level TTL", {}, [estate(config={"enabled": False, "ttl": 300})],
         "domains.personal.public_dns has unsupported key 'ttl'."),
        ("estate-level families", {}, [estate(config={"enabled": False, "families": ["ipv4"]})],
         "domains.personal.public_dns has unsupported key 'families'."),
        ("estate-level allow_private", {}, [estate(config={"enabled": False, "allow_private": False})],
         "domains.personal.public_dns has unsupported key 'allow_private'."),
        ("estate-level address", {}, [estate(config={"enabled": False, "address": good_cname})],
         "domains.personal.public_dns has unsupported key 'address'."),
        ("estate-level proxied", {}, [estate(config={"enabled": False, "proxied": False})],
         "domains.personal.public_dns has unsupported key 'proxied'."),
        ("invalid provider", {}, [estate(config={"enabled": False, "provider": "cloudflare/other"})],
         "domains.personal.public_dns.provider must name a Caddy DNS-01 provider module."),
        ("invalid adopt_existing", {}, [estate(config={"enabled": False, "adopt_existing": "true"})],
         "domains.personal.public_dns.adopt_existing must be true or false."),
        ("missing DNS-01 credentials", {"address": good_cname}, [estate(config=enabled, credentials=False)],
         "domains.personal.public_dns.enabled requires provider credentials in this estate's dns_challenge block."),
    )
    for label, config, estates, message in rejected:
        check(label, errors(config, estates), [message])


def configuration_layers_and_estates():
    SET_FACT = ("ansible.builtin.set_fact", "set_fact")
    ASSERT = ("ansible.builtin.assert", "assert")

    def load_tasks(relpath):
        return yaml.safe_load((repo / relpath).read_text(encoding="utf-8"))

    def find_task(tasks, name):
        for task in tasks:
            if task.get("name") == name:
                return task
        raise SystemExit(
            "%s: no task named %r -- it moved or was renamed; update this test to read it where it now lives"
            % (name, name)
        )

    def find_play_task(plays, play_name, task_name):
        for play in plays:
            if play.get("name") == play_name:
                return find_task(play["tasks"], task_name)
        raise SystemExit("no play named %r" % play_name)

    def module_body(task, module_names):
        for key in module_names:
            if key in task:
                return task[key]
        raise SystemExit(
            "task %r declares none of %s" % (task.get("name"), module_names)
        )

    def render_vars_in_order(vars_map, ctx):
        """Ansible resolves `vars:` lazily in declaration order; iterate and accumulate,
        for each declared variable."""
        rendered = dict(ctx)
        for name, expr in vars_map.items():
            rendered[name] = render(expr, **rendered)
        return rendered

    luv_tasks = load_tasks("ansible/tasks/load-user-vars.yml")
    estate_secret_task = find_task(
        luv_tasks, "Overlay canonical DNS secrets into authored provider shape"
    )
    estate_secret_expr = module_body(estate_secret_task, SET_FACT)[
        "homelabinfra_config"
    ]
    estate_secret_vars = estate_secret_task["vars"]

    def overlay_estate_dns_secret(domains):
        ctx = {
            "homelabinfra_config": {"infrastructure": {"domains": domains}},
            "homelabinfra_vault": {
                "estates": {
                    "personal": {
                        "reverse_proxy": {"dns_api_token": "fixture-token"}
                    }
                }
            },
        }
        ctx = render_vars_in_order(estate_secret_vars, ctx)
        return render(estate_secret_expr, **ctx)["infrastructure"]["domains"]

    no_public_dns = overlay_estate_dns_secret(
        {"personal": {"domain": "personal.example.test"}}
    )
    check(
        "the Vault DNS-01 overlay does not add public_dns to an estate without it",
        no_public_dns["personal"],
        {
            "domain": "personal.example.test",
            "dns_challenge": {"api_token": "fixture-token"},
        },
    )
    authored_public_dns = {
        "enabled": True,
        "address": {"source": "cname", "target": "dynamic.operator.example.net"},
    }
    with_public_dns = overlay_estate_dns_secret(
        {
            "personal": {
                "domain": "personal.example.test",
                "public_dns": authored_public_dns,
            }
        }
    )
    check(
        "the recursive estate DNS-01 overlay preserves authored public_dns",
        with_public_dns["personal"]["public_dns"],
        authored_public_dns,
    )
    check(
        "the estate DNS-01 token remains beside public_dns",
        with_public_dns["personal"]["dns_challenge"],
        {"api_token": "fixture-token"},
    )

    merge_task = find_task(luv_tasks, "Merge config layers into homelabinfra_config")
    merge_expr = module_body(merge_task, SET_FACT)["homelabinfra_config"]
    defaults = {
        "infrastructure": {"backups": {"schedule": "daily"}},
        "proxmox": {"api_port": 8006, "storage": "local-lvm"},
    }
    config_proxmox = {"proxmox": {"node": "pve", "api_port": 8007}}
    config_infrastructure = {
        "domain": "lab.example",
        "backups": {"datastore_path": "/mnt/backup"},
    }
    user_vars_override = {"proxmox": {"node": "pve-override"}}
    result = render(
        merge_expr,
        homelabinfra_defaults=defaults,
        _config_proxmox=config_proxmox,
        _config_infrastructure=config_infrastructure,
        homelabinfra_config={},
    )
    check(
        "proxmox.yml overrides only api_port, node is unset by defaults",
        result["proxmox"]["node"],
        "pve",
    )
    check(
        "proxmox.yml's api_port wins over the defaults seed",
        result["proxmox"]["api_port"],
        8007,
    )
    check(
        "a per-key recursive merge keeps the defaults' proxmox.storage even though config_proxmox's proxmox mapping does not repeat it",
        result["proxmox"]["storage"],
        "local-lvm",
    )
    check(
        "infrastructure.yml's domain lands under .infrastructure",
        result["infrastructure"]["domain"],
        "lab.example",
    )
    check(
        "recursive merge keeps the defaults' backups.schedule alongside infrastructure.yml's backups.datastore_path",
        result["infrastructure"]["backups"],
        {"schedule": "daily", "datastore_path": "/mnt/backup"},
    )
    result_override = render(
        merge_expr,
        homelabinfra_defaults=defaults,
        _config_proxmox=config_proxmox,
        _config_infrastructure=config_infrastructure,
        homelabinfra_config=user_vars_override,
    )
    check(
        "homelabinfra_config from an earlier play wins over config/proxmox.yml",
        result_override["proxmox"]["node"],
        "pve-override",
    )
    result_absent = render(
        merge_expr, homelabinfra_defaults=defaults, homelabinfra_config={}
    )
    check(
        "an absent config/proxmox.yml and config/infrastructure.yml still resolve, seeded only from defaults",
        result_absent["proxmox"],
        {"api_port": 8006, "storage": "local-lvm"},
    )
    env_task = find_task(luv_tasks, "Overlay secrets supplied through the environment")
    env_expr = module_body(env_task, SET_FACT)["homelabinfra_config"]
    env_vars = env_task["vars"]
    file_shaped_config = {
        "proxmox": {"api_token_secret": "from-file-not-a-real-secret"}
    }
    os.environ.pop("PROXMOX_API_TOKEN", None)
    os.environ.pop("PROXMOX_API_TOKEN_ID", None)
    os.environ.pop("PROXMOX_API_USER", None)
    os.environ.pop("VAULTWARDEN_ADMIN_TOKEN", None)
    os.environ.pop("CLOUDFLARE_API_TOKEN", None)
    ctx_absent = render_vars_in_order(
        env_vars, {"homelabinfra_config": file_shaped_config}
    )
    result_env_absent = render(env_expr, **ctx_absent)
    check(
        "an absent PROXMOX_API_TOKEN leaves the file-supplied secret untouched",
        result_env_absent["proxmox"]["api_token_secret"],
        "from-file-not-a-real-secret",
    )
    os.environ["PROXMOX_API_TOKEN"] = "from-env-not-a-real-secret"
    try:
        ctx_present = render_vars_in_order(
            env_vars, {"homelabinfra_config": file_shaped_config}
        )
        result_env_present = render(env_expr, **ctx_present)
    finally:
        del os.environ["PROXMOX_API_TOKEN"]
    check(
        "PROXMOX_API_TOKEN from the environment overlays LAST and wins over the file value",
        result_env_present["proxmox"]["api_token_secret"],
        "from-env-not-a-real-secret",
    )
    estate_tasks = load_tasks("ansible/tasks/resolve-estate.yml")
    overlay_task = find_task(
        estate_tasks, "Resolve estate | Overlay estate-scoped facts"
    )
    overlay_expr = module_body(overlay_task, SET_FACT)["homelabinfra_infra"]
    overlay_vars = overlay_task["vars"]
    overlay_when = overlay_task["when"]
    homelabinfra_infra = {
        "domain": "personal.fixture.invalid",
        "sso": {
            "provider": "authentik",
            "instance": "authentik",
            "admin_user": "akadmin",
            "admin_password": "personal-secret",
        },
        "dns": {
            "provider": "opnsense",
            "host": "198.51.100.1",
            "api_secret": "personal-dns-secret",
        },
        "estates": {"foxglove": {"sso": {"provider": "none"}}},
    }
    estate_domains = {
        "personal": {"domain": "personal.fixture.invalid", "default": True},
        "foxglove": {"domain": "foxglove.fixture.invalid", "network": "foxglove"},
    }

    def overlay_for(infra, selected, default):
        base_ctx = {
            "homelabinfra_infra": infra,
            "_estate_domains": estate_domains,
            "_estate_selected": selected,
            "_estate_default": default,
        }
        ctx = render_vars_in_order(overlay_vars, base_ctx)
        fires = all((render("{{ %s }}" % cond, **ctx) for cond in overlay_when))
        result = render(overlay_expr, **ctx) if fires else infra
        return (result, fires)

    overlaid, fired = overlay_for(homelabinfra_infra, "foxglove", "personal")
    check(
        "the overlay's own when: conditions fire for a genuine non-default estate",
        fired,
        True,
    )
    check(
        "a non-default estate takes its own domain",
        overlaid["domain"],
        "foxglove.fixture.invalid",
    )
    check(
        "a non-default estate's sso is replaced WHOLE, not merged",
        overlaid["sso"],
        {"provider": "none"},
    )
    check(
        "the default estate's sso admin_password does not leak into another estate's sso",
        "admin_password" in overlaid["sso"],
        False,
    )
    check(
        "an estate that declares no dns of its own inherits the global dns entry whole",
        overlaid["dns"],
        homelabinfra_infra["dns"],
    )
    _, fired_default = overlay_for(homelabinfra_infra, "personal", "personal")
    check(
        "the overlay is a real no-op (when: false) for the default estate itself",
        fired_default,
        False,
    )
    homelabinfra_infra_with_estate_dns = dict(homelabinfra_infra)
    homelabinfra_infra_with_estate_dns["estates"] = {
        "foxglove": {
            "sso": {"provider": "none"},
            "dns": {"provider": "pihole", "host": "198.51.100.9"},
        }
    }
    overlaid_dns, _ = overlay_for(
        homelabinfra_infra_with_estate_dns, "foxglove", "personal"
    )
    check(
        "an estate with its own dns block replaces the global one whole",
        overlaid_dns["dns"],
        {"provider": "pihole", "host": "198.51.100.9"},
    )
    mail_task = find_task(
        estate_tasks, "Resolve estate | Overlay the estate's authored mail identity"
    )
    mail_expr = module_body(mail_task, SET_FACT)["homelabinfra_infra"]
    mail_vars = mail_task["vars"]
    mail_when = mail_task["when"]
    mail_domains = {
        "personal": {
            "domain": "personal.fixture.invalid",
            "default": True,
            "mail": {
                "from_address": "personal@personal.fixture.invalid",
                "from_name": "Personal",
            },
        },
        "foxglove": {
            "domain": "foxglove.fixture.invalid",
            "mail": {
                "from_address": "hello@foxglove.fixture.invalid",
                "from_name": "Foxglove",
            },
        },
    }
    mail_global = {
        "provider": "smtp",
        "host": "smtp.fixture.invalid",
        "port": 587,
        "encryption": "starttls",
        "from_address": "default@personal.fixture.invalid",
        "from_name": "Default",
        "username": "shared-login",
        "password": "shared-relay-secret",
    }
    mail_infra = {
        "mail": mail_global,
        "estates": {
            "personal": {"mail": {"password": "default-estate-secret"}},
            "foxglove": {},
        },
    }

    def mail_overlay_for(infra, domains, selected, default):
        ctx = {
            "homelabinfra_infra": infra,
            "_estate_domains": domains,
            "_estate_selected": selected,
            "_estate_default": default,
        }
        ctx = render_vars_in_order(mail_vars, ctx)
        fires = all((render("{{ %s }}" % cond, **ctx) for cond in mail_when))
        result = render(mail_expr, **ctx) if fires else infra
        return (result, fires)

    mail_fox, mail_fox_fired = mail_overlay_for(
        mail_infra, mail_domains, "foxglove", "personal"
    )
    check(
        "mail overlay fires for an estate with an authored identity",
        mail_fox_fired,
        True,
    )
    check(
        "mail overlay selects the estate From address",
        mail_fox["mail"]["from_address"],
        "hello@foxglove.fixture.invalid",
    )
    check(
        "mail overlay selects the estate From name",
        mail_fox["mail"]["from_name"],
        "Foxglove",
    )
    check(
        "mail overlay retains the shared relay host and port",
        (mail_fox["mail"]["host"], mail_fox["mail"]["port"]),
        ("smtp.fixture.invalid", 587),
    )
    check(
        "an estate with no recorded mail credential uses the shared relay credential",
        mail_fox["mail"]["password"],
        "shared-relay-secret",
    )
    if mail_fox["mail"]["password"] == "default-estate-secret":
        raise AssertionError(
            "an estate with no recorded mail credential inherited the default estate credential"
        )
    mail_infra_scoped = {
        "mail": mail_global,
        "estates": {
            "personal": {"mail": {"password": "default-estate-secret"}},
            "foxglove": {"mail": {"password": "foxglove-relay-secret"}},
        },
    }
    mail_fox_scoped, _ = mail_overlay_for(
        mail_infra_scoped, mail_domains, "foxglove", "personal"
    )
    check(
        "a recorded estate credential overrides the shared relay credential",
        mail_fox_scoped["mail"]["password"],
        "foxglove-relay-secret",
    )
    if mail_fox_scoped["mail"]["password"] == "default-estate-secret":
        raise AssertionError(
            "foxglove inherited the recorded default estate credential"
        )
    mail_no_declaration_domains = {
        "personal": {"domain": "personal.fixture.invalid", "default": True},
        "foxglove": {"domain": "foxglove.fixture.invalid"},
    }
    mail_fox_unchanged, mail_unchanged_fired = mail_overlay_for(
        mail_infra, mail_no_declaration_domains, "foxglove", "personal"
    )
    check(
        "an estate with no mail block leaves the registry byte-for-byte unchanged",
        mail_unchanged_fired,
        False,
    )
    check(
        "an estate with no mail block keeps the global From address",
        mail_fox_unchanged["mail"]["from_address"],
        mail_global["from_address"],
    )
    check(
        "the default estate ignores an estate-scoped mail credential",
        mail_overlay_for(mail_infra, mail_domains, "personal", "personal")[0]["mail"][
            "password"
        ],
        "shared-relay-secret",
    )
    compute_task = find_task(estate_tasks, "Resolve estate | Compute estate names")
    compute_fields = module_body(compute_task, SET_FACT)
    assert_task = find_task(
        estate_tasks, "Resolve estate | Require one explicit multi-estate default"
    )
    assert_that = module_body(assert_task, ASSERT)["that"]

    def assert_holds(domains):
        ctx = {"_estate_infra_cfg": {"domains": domains}}
        ctx["_estate_domains"] = render(compute_fields["_estate_domains"], **ctx)
        ctx["_estate_defaults"] = render(compute_fields["_estate_defaults"], **ctx)
        conditions = assert_that if isinstance(assert_that, list) else [assert_that]
        return all((render("{{ %s }}" % cond, **ctx) for cond in conditions))

    check(
        "two estates, one default: true -- the real assert condition holds",
        assert_holds(estate_domains),
        True,
    )
    no_default = {
        "personal": {"domain": "personal.fixture.invalid"},
        "foxglove": {"domain": "foxglove.fixture.invalid"},
    }
    check(
        "two estates, neither default: true -- the real assert condition fails (declaration order must not decide)",
        assert_holds(no_default),
        False,
    )
    two_defaults = {
        "personal": {"domain": "personal.fixture.invalid", "default": True},
        "foxglove": {"domain": "foxglove.fixture.invalid", "default": True},
    }
    check(
        "two estates, both default: true -- the real assert condition fails",
        assert_holds(two_defaults),
        False,
    )
    wire_dns_task = next(task for task in load_tasks("ansible/tasks/wiring/app.yml")
                         if task.get("name") == "Wire DNS")
    wire_dns_when = wire_dns_task["when"]
    UNDEFINED = object()

    def dns_wiring_fires(homelabinfra_infra_value):
        ctx = (
            {}
            if homelabinfra_infra_value is UNDEFINED
            else {"homelabinfra_infra": homelabinfra_infra_value}
        )
        return all((render("{{ %s }}" % cond, **ctx) for cond in wire_dns_when))

    check("undefined infrastructure is a no-op", dns_wiring_fires(UNDEFINED), False)
    check(
        "homelabinfra_infra defined but .dns absent is a silent no-op",
        dns_wiring_fires({}),
        False,
    )
    check(
        "an explicit dns.provider: none is a silent no-op",
        dns_wiring_fires({"dns": {"provider": "none"}}),
        False,
    )
    check(
        "a configured dns.provider fires the wiring gate",
        dns_wiring_fires({"dns": {"provider": "opnsense"}}),
        True,
    )


def fixture_layers_and_provider_gates():
    loader_file = repo / "ansible" / "tasks" / "load-user-vars.yml"
    tasks = yaml.safe_load(loader_file.read_text(encoding="utf-8"))
    merge_task = next(
        (
            t
            for t in tasks
            if t.get("name") == "Merge config layers into homelabinfra_config"
        ),
        None,
    )
    if merge_task is None:
        raise SystemExit(
            "config-fixtures test: load-user-vars.yml no longer has a 'Merge config layers into homelabinfra_config' task; the merge moved, update this test to read it where it now lives."
        )
    merge_expr = merge_task["ansible.builtin.set_fact"]["homelabinfra_config"]
    defaults_raw = yaml.safe_load(
        (repo / "ansible" / "vars" / "homelabinfra-defaults.yml").read_text(
            encoding="utf-8"
        )
    )
    homelabinfra_defaults = defaults_raw["homelabinfra_defaults"]
    config_proxmox = yaml.safe_load(
        (fixtures / "valid" / "proxmox.yml").read_text(encoding="utf-8")
    )
    config_infrastructure = yaml.safe_load(
        (fixtures / "valid" / "infrastructure.yml").read_text(encoding="utf-8")
    )

    def merged(pre_existing_config=None, infrastructure=config_infrastructure):
        return render(
            merge_expr,
            homelabinfra_defaults=homelabinfra_defaults,
            _config_proxmox=config_proxmox,
            _config_infrastructure=infrastructure,
            homelabinfra_config=pre_existing_config or {},
        )

    result = merged()
    pbs_defaults = homelabinfra_defaults["infrastructure"]["backups"]
    expected_pbs_retention = {
        "keep_last": 3,
        "keep_daily": 7,
        "keep_weekly": 4,
    }
    check("PBS retention defaults are defined", pbs_defaults["retention"], expected_pbs_retention)
    check("PBS prune schedule default is defined", pbs_defaults["prune_schedule"], "03:00")
    check("PBS GC schedule default is defined", pbs_defaults["gc_schedule"], "04:00")

    example_backups = yaml.safe_load(
        (repo / "config.example" / "infrastructure.yml").read_text(encoding="utf-8")
    )["backups"]
    check("config.example documents PBS default retention", example_backups["retention"], expected_pbs_retention)
    check("config.example documents the default PBS prune schedule", example_backups["prune_schedule"], pbs_defaults["prune_schedule"])
    check("config.example documents the default PBS GC schedule", example_backups["gc_schedule"], pbs_defaults["gc_schedule"])

    infrastructure_without_retention = dict(config_infrastructure)
    infrastructure_without_retention["backups"] = dict(config_infrastructure["backups"])
    infrastructure_without_retention["backups"].pop("retention", None)
    loaded_without_retention = merged(infrastructure=infrastructure_without_retention)
    check(
        "PBS retention defaults apply when infrastructure.backups.retention is unset",
        loaded_without_retention["infrastructure"]["backups"]["retention"],
        expected_pbs_retention,
    )
    check(
        "PBS schedule defaults apply when their config values are unset",
        (
            loaded_without_retention["infrastructure"]["backups"]["prune_schedule"],
            loaded_without_retention["infrastructure"]["backups"]["gc_schedule"],
        ),
        ("03:00", "04:00"),
    )

    infrastructure_with_partial_retention = dict(infrastructure_without_retention)
    infrastructure_with_partial_retention["backups"] = dict(
        infrastructure_without_retention["backups"]
    )
    infrastructure_with_partial_retention["backups"].update(
        {
            "retention": {"keep_daily": 14},
            "prune_schedule": "02:30",
            "gc_schedule": "05:00",
        }
    )
    loaded_with_partial_retention = merged(
        infrastructure=infrastructure_with_partial_retention
    )
    check(
        "configured PBS retention wins while omitted retention keys keep defaults",
        loaded_with_partial_retention["infrastructure"]["backups"]["retention"],
        {"keep_last": 3, "keep_daily": 14, "keep_weekly": 4},
    )
    check(
        "configured PBS schedules override defaults independently",
        (
            loaded_with_partial_retention["infrastructure"]["backups"]["prune_schedule"],
            loaded_with_partial_retention["infrastructure"]["backups"]["gc_schedule"],
        ),
        ("02:30", "05:00"),
    )

    if not homelabinfra_defaults:
        raise AssertionError(
            "vars/homelabinfra-defaults.yml unwrapped to nothing; fixture assumption stale"
        )
    else:
        default_only_keys = [
            k
            for k in homelabinfra_defaults
            if k not in ("proxmox", "networks", "ansible", "infrastructure")
        ]
        for key in default_only_keys:
            check(
                "default-only key %r survives the merge" % key,
                result.get(key),
                homelabinfra_defaults[key],
            )
    check(
        "proxmox.yml -> homelabinfra_config.proxmox.api_host",
        result["proxmox"]["api_host"],
        config_proxmox["proxmox"]["api_host"],
    )
    check(
        "proxmox.yml -> homelabinfra_config.networks.default.cidr",
        result["networks"]["default"]["cidr"],
        config_proxmox["networks"]["default"]["cidr"],
    )
    check(
        "proxmox.yml layering keeps a proxmox.* default the fixture never mentions",
        result["proxmox"]["lxc"]["ostemplate"],
        homelabinfra_defaults["proxmox"]["lxc"]["ostemplate"],
    )
    check(
        "proxmox.yml layering keeps proxmox.api_user's git-managed default untouched by an unrelated fixture key",
        result["proxmox"]["api_port"],
        homelabinfra_defaults["proxmox"]["api_port"],
    )
    check(
        "a partial networks.shared band does not erase a defaulted sibling key",
        result["networks"]["shared"]["ip_offset"],
        config_proxmox["networks"]["shared"]["ip_offset"],
    )
    check(
        "infrastructure.yml -> homelabinfra_config.infrastructure.domain",
        result["infrastructure"]["domain"],
        config_infrastructure["domain"],
    )
    check(
        "infrastructure.yml -> homelabinfra_config.infrastructure.reverse_proxy.provider",
        result["infrastructure"]["reverse_proxy"]["provider"],
        config_infrastructure["reverse_proxy"]["provider"],
    )
    check(
        "infrastructure.yml layering keeps infrastructure.media_storage.owner.uid, a nested default the fixture never mentions",
        result["infrastructure"]["media_storage"]["owner"]["uid"],
        homelabinfra_defaults["infrastructure"]["media_storage"]["owner"]["uid"],
    )
    default_boot_order = homelabinfra_defaults["infrastructure"]["maintenance"]["boot"][
        "order"
    ]
    fixture_boot_order = config_infrastructure["maintenance"]["boot"]["order"]
    if default_boot_order == fixture_boot_order:
        raise AssertionError(
            "fixture assumption stale: infrastructure.yml maintenance.boot.order no longer differs from the git-managed default (%r) -- the override/sibling check below would be vacuous"
            % default_boot_order
        )
    check(
        "infrastructure.yml's maintenance.boot.order overrides the git-managed default",
        result["infrastructure"]["maintenance"]["boot"]["order"],
        fixture_boot_order,
    )
    check(
        "maintenance.boot.up survives from the default beside the overridden sibling key",
        result["infrastructure"]["maintenance"]["boot"]["up"],
        homelabinfra_defaults["infrastructure"]["maintenance"]["boot"]["up"],
    )
    overridden = merged(
        pre_existing_config={"infrastructure": {"domain": "override.example.test"}}
    )
    check(
        "a higher layer overrides one key",
        overridden["infrastructure"]["domain"],
        "override.example.test",
    )
    check(
        "a higher layer overriding one key keeps its sibling",
        overridden["infrastructure"]["reverse_proxy"]["provider"],
        config_infrastructure["reverse_proxy"]["provider"],
    )
    PROVIDER_CASES = [
        ("caddy.yml", "reverse_proxy", "caddy"),
        ("nginx.yml", "reverse_proxy", "nginx"),
        ("pihole.yml", "dns", "pihole"),
        ("opnsense.yml", "dns", "opnsense"),
        ("uptime-kuma.yml", "monitoring", "uptime_kuma"),
    ]

    def render_when(expr, homelabinfra_infra, extra=None):
        ctx = {"homelabinfra_infra": homelabinfra_infra, **(extra or {})}
        return render("{{ (%s) }}" % expr, **ctx) is True

    def gate_condition(task):
        when = task.get("when")
        if when is None:
            return None
        if isinstance(when, list):
            return " and ".join(("(%s)" % w for w in when))
        return str(when)

    for filename, role_key, provider in PROVIDER_CASES:
        path = (repo / "ansible/tasks/providers/dns" / filename.removesuffix(".yml") / "wire.yml"
                if filename in ("pihole.yml", "opnsense.yml")
                else repo / "ansible/tasks/providers/reverse_proxy" / filename.removesuffix(".yml") / "wire.yml"
                if filename in ("caddy.yml", "nginx.yml")
                else repo / "ansible/tasks/providers/monitoring/uptime_kuma/wire.yml"
                if filename == "uptime-kuma.yml"
                else repo / "ansible/tasks/wiring" / filename)
        wiring_tasks = yaml.safe_load(path.read_text(encoding="utf-8"))
        gated = [t for t in wiring_tasks if t.get("when") is not None]
        if not gated:
            raise AssertionError(
                "%s: no gated task found — cannot confirm the no-op contract" % filename
            )
        task = gated[0]
        expr = gate_condition(task)
        try:
            ran = render_when(expr, {})
        except Exception as exc:
            raise AssertionError(
                "%s: could not render its when: condition (%s)" % (filename, exc)
            )
        check(
            "%s is a no-op when homelabinfra_infra has no %r key"
            % (filename, role_key),
            ran,
            False,
        )
        ran = render_when(expr, {role_key: {"provider": "none"}})
        check(
            "%s is a no-op when %s.provider is none" % (filename, role_key), ran, False
        )
        ran = render_when(expr, {role_key: {"provider": "not-" + provider}})
        check(
            "%s does not fire for a different provider on %s" % (filename, role_key),
            ran,
            False,
        )
        ran = render_when(expr, {role_key: {"provider": provider}})
        check(
            "%s fires when %s.provider is %r" % (filename, role_key, provider),
            ran,
            True,
        )

    npm_tasks = yaml.safe_load(
        (repo / "ansible/tasks/providers/reverse_proxy/nginx/wire.yml").read_text(encoding="utf-8")
    )
    npm_vars = npm_tasks[0]["vars"]
    fa_facts = yaml.safe_load(
        (repo / "ansible/tasks/providers/sso/authentik/forward-auth.yml").read_text(encoding="utf-8")
    )[0]["ansible.builtin.set_fact"]["sso_forward_auth"]
    fa_facts["upstream"] = "https://auth.example.test"
    snippet = render(npm_vars["_npm_forward_auth_config"],
                     sso_forward_auth=fa_facts,
                     _npm_outpost="https://auth.example.test",
                     _npm_copy_headers=fa_facts["copy_headers"]["nginx"],
                     wiring_upstream_host="192.0.2.25", wiring_upstream_port=8080)
    app_location = snippet.split("location / {", 1)[1].split("}", 1)[0]
    directives = [line.strip().split() for line in app_location.splitlines()]
    copied = [h.lower() for h in fa_facts["copy_headers"]["nginx"]]
    for suffix in ("username", "groups", "email", "name", "uid", "jwt", "meta-jwks",
                   "meta-outpost", "meta-provider", "meta-app", "meta-version"):
        lifted = "x-authentik-" + suffix in copied
        values = [parts[2] for parts in directives if len(parts) == 3
                  and parts[0] == "proxy_set_header"
                  and parts[1].lower() == "x-authentik-" + suffix]
        check("NPM replaces client X-Authentik-" + suffix, len(values), 1)
        if lifted:
            variable = values[0].rstrip(";")
            check("NPM identity value comes from the outpost: " + suffix,
                  ["auth_request_set", variable,
                   "$upstream_http_x_authentik_" + suffix.replace("-", "_") + ";"] in directives, True)
        else:
            check("NPM blanks client X-Authentik-" + suffix, values, ['"";'])

    def find_task(block_tasks, name):
        for task in block_tasks:
            if task.get("name") == name:
                return task
            nested = task.get("block")
            if nested:
                found = find_task(nested, name)
                if found is not None:
                    return found
        return None

    def assert_holds(task, ctx):
        """True if every condition in an assert task's `that:` currently evaluates true."""
        that = task["ansible.builtin.assert"]["that"]
        if isinstance(that, str):
            that = [that]
        return all(
            (
                render_when(cond, ctx.get("homelabinfra_infra", {}), extra=ctx)
                for cond in that
            )
        )

    CREDENTIAL_CASES = [
        (
            "nginx.yml",
            "Wire Nginx | Assert NPM credentials are available",
            {"reverse_proxy": {"provider": "nginx"}},
            {
                "reverse_proxy": {
                    "provider": "nginx",
                    "admin_user": "admin",
                    "admin_password": "s3cret-test",
                }
            },
            {},
        ),
        (
            "authentik.yml",
            "Wire Authentik | Assert wiring contract vars",
            {"sso": {"provider": "authentik"}},
            {
                "sso": {
                    "provider": "authentik",
                    "host": "http://authentik.example.test",
                    "token": "test-token",
                }
            },
            {
                "_ak_mode": "forward_auth",
                "wiring_app_name": "sample-app",
                "wiring_domain": "sample-app.lab.example.test",
                "wiring_upstream_host": "198.51.100.50",
                "wiring_upstream_port": 8080,
            },
        ),
        (
            "pihole.yml",
            "Wire Pihole | Assert wiring contract vars",
            {"dns": {"provider": "pihole"}},
            {"dns": {"provider": "pihole", "api_key": "test-app-password"}},
            {"wiring_domain": "sample-app.lab.example.test", "_ph_ip": "198.51.100.5"},
        ),
        (
            "opnsense.yml",
            "Wire OPNsense | Assert wiring contract vars",
            {"dns": {"provider": "opnsense"}},
            {
                "dns": {
                    "provider": "opnsense",
                    "api_key": "test-key",
                    "api_secret": "test-secret",
                }
            },
            {
                "wiring_domain": "sample-app.lab.example.test",
                "_opn_hostname": "sample-app",
                "_opn_zone": "lab.example.test",
                "_opn_ip": "198.51.100.5",
            },
        ),
    ]
    for (
        filename,
        task_name,
        infra_no_creds,
        infra_with_creds,
        extra_vars,
    ) in CREDENTIAL_CASES:
        path = (repo / "ansible/tasks/providers/dns" / filename.removesuffix(".yml") / "wire.yml"
                if filename in ("pihole.yml", "opnsense.yml")
                else repo / "ansible/tasks/providers/reverse_proxy" / filename.removesuffix(".yml") / "wire.yml"
                if filename in ("caddy.yml", "nginx.yml")
                else repo / "ansible/tasks/providers/sso/authentik/wire.yml")
        wiring_tasks = yaml.safe_load(path.read_text(encoding="utf-8"))
        gated = [t for t in wiring_tasks if t.get("when") is not None or "block" in t]
        if not gated or "block" not in gated[0]:
            raise AssertionError(
                "%s: no gated block found — cannot locate %r" % (filename, task_name)
            )
        task = find_task(gated[0]["block"], task_name)
        if task is None:
            raise AssertionError(
                "%s: guarding task %r not found -- the credential check moved or was removed; update this test to where it now lives"
                % (filename, task_name)
            )
        ctx_no_creds = {"homelabinfra_infra": infra_no_creds, **extra_vars}
        ctx_with_creds = {"homelabinfra_infra": infra_with_creds, **extra_vars}
        try:
            without = assert_holds(task, ctx_no_creds)
            withc = assert_holds(task, ctx_with_creds)
        except Exception as exc:
            raise AssertionError(
                "%s: could not evaluate %r (%s)" % (filename, task_name, exc)
            )
        check(
            "%s: %r fails (degrades) when the configured provider has no credentials"
            % (filename, task_name),
            without,
            False,
        )
        check(
            "%s: %r succeeds once the configured provider has credentials"
            % (filename, task_name),
            withc,
            True,
        )
    kuma_tasks = yaml.safe_load(
        (repo / "ansible" / "tasks" / "providers" / "monitoring" / "uptime_kuma" / "wire.yml").read_text(
            encoding="utf-8"
        )
    )
    kuma_gated = [t for t in kuma_tasks if t.get("when") is not None]
    kuma_task = (
        find_task(
            kuma_gated[0]["block"],
            "Wire Uptime Kuma | Record what the registry supplies",
        )
        if kuma_gated
        else None
    )
    if kuma_task is None:
        raise AssertionError(
            "uptime-kuma.yml: credential-recording task not found -- update this test to where it now lives"
        )
    else:
        kuma_expr = kuma_task["ansible.builtin.set_fact"]["_kuma_credentialed"]
        no_creds = render(
            kuma_expr, homelabinfra_infra={"monitoring": {"provider": "uptime_kuma"}}
        )
        with_creds = render(
            kuma_expr,
            homelabinfra_infra={
                "monitoring": {
                    "provider": "uptime_kuma",
                    "host": "http://kuma.example.test",
                    "admin_user": "admin",
                    "admin_password": "test-password",
                }
            },
        )
        check(
            "uptime-kuma.yml: _kuma_credentialed is false without registry credentials",
            str(no_creds).strip().lower() == "true",
            False,
        )
        check(
            "uptime-kuma.yml: _kuma_credentialed is true with registry credentials",
            str(with_creds).strip().lower() == "true",
            True,
        )


def network_selection():
    task_file = repo / "ansible" / "tasks" / "network" / "resolve-network.yml"
    tasks = yaml.safe_load(task_file.read_text(encoding="utf-8"))
    SET_FACT = ("ansible.builtin.set_fact", "set_fact")

    def set_fact_of(task):
        for key in SET_FACT:
            if key in task:
                return task[key]
        return {}

    decide = next((t for t in tasks if "network_selected" in set_fact_of(t)), None)
    if decide is None:
        raise SystemExit(
            "network-scope test: no set_fact publishing network_selected in resolve-network.yml. The decision moved; update this test to read it where it now lives."
        )
    ORDER = [
        "_entry",
        "_domains",
        "_default_estate",
        "_estate",
        "_estate_network",
        "_shared",
        "_requested",
        "_hint",
    ]

    def resolve(catalog, config, app="", estate="", shared=None, requested=""):
        ctx = {
            "_resolve_network_catalog": catalog,
            "homelabinfra_config": config,
            "resolve_network_app": app,
            "resolve_network_estate": estate,
            "resolve_network_requested": requested,
        }
        if shared is not None:
            ctx["resolve_network_shared"] = shared
        declared = decide["vars"]
        for name in ORDER:
            if name in declared:
                ctx[name] = render(str(declared[name]), **ctx)
        return {
            key: render(str(expr), **ctx) for key, expr in set_fact_of(decide).items()
        }

    catalog = yaml.safe_load(
        (repo / "catalog/applications.yml").read_text(encoding="utf-8")
    )
    FLAT = {"networks": {"default": {}}, "infrastructure": {}}
    SEGMENTED = {
        "networks": {
            "default": {},
            "shared": {},
            "personal": {},
            "foxglove": {},
            "iot": {},
        },
        "infrastructure": {
            "domains": {
                "personal": {"domain": "a.example", "default": True},
                "foxglove": {"domain": "b.example"},
            }
        },
    }
    NAMED_ESTATE_NET = {
        "networks": {"default": {}, "shared": {}, "vlan21": {}},
        "infrastructure": {
            "domains": {
                "personal": {"domain": "a.example", "default": True},
                "foxglove": {"domain": "b.example", "network": "vlan21"},
            }
        },
    }
    check(
        "flat lab, lab-scoped app",
        resolve(catalog, FLAT, app="caddy")["network_selected"],
        "default",
    )
    check(
        "flat lab, estate app",
        resolve(catalog, FLAT, app="sonarr")["network_selected"],
        "default",
    )
    check(
        "flat lab, shared stack",
        resolve(catalog, FLAT, shared=True)["network_selected"],
        "default",
    )
    check(
        "flat lab, no domains map, no app",
        resolve(catalog, FLAT)["network_selected"],
        "default",
    )
    check(
        "lab-scoped app takes shared",
        resolve(catalog, SEGMENTED, app="caddy")["network_selected"],
        "shared",
    )
    check(
        "the vault takes shared",
        resolve(catalog, SEGMENTED, app="vaultwarden")["network_selected"],
        "shared",
    )
    check(
        "estate app, named estate",
        resolve(catalog, SEGMENTED, app="sonarr", estate="foxglove")[
            "network_selected"
        ],
        "foxglove",
    )
    check(
        "estate app, unnamed estate takes the DEFAULT estate, not shared",
        resolve(catalog, SEGMENTED, app="sonarr")["network_selected"],
        "personal",
    )
    check(
        "an estate's own SSO stays in its estate",
        resolve(catalog, SEGMENTED, app="authentik", estate="foxglove")[
            "network_selected"
        ],
        "foxglove",
    )
    check(
        "shared stack takes shared",
        resolve(catalog, SEGMENTED, estate="foxglove", shared=True)["network_selected"],
        "shared",
    )
    check(
        "ordinary stack stays in its estate",
        resolve(catalog, SEGMENTED, estate="foxglove", shared=False)[
            "network_selected"
        ],
        "foxglove",
    )
    check(
        "shared passed as an Ansible string, not a bool",
        resolve(catalog, SEGMENTED, estate="foxglove", shared="True")[
            "network_selected"
        ],
        "shared",
    )
    check(
        "explicit network beats scope",
        resolve(catalog, SEGMENTED, app="caddy", requested="iot")["network_selected"],
        "iot",
    )
    check(
        "explicit network beats an estate",
        resolve(catalog, SEGMENTED, app="sonarr", estate="foxglove", requested="iot")[
            "network_selected"
        ],
        "iot",
    )
    check(
        "estate names its own network",
        resolve(catalog, NAMED_ESTATE_NET, app="sonarr", estate="foxglove")[
            "network_selected"
        ],
        "vlan21",
    )
    check(
        "an estate declaring no network, and none named after it, falls back",
        resolve(catalog, NAMED_ESTATE_NET, app="sonarr", estate="personal")[
            "network_selected"
        ],
        "default",
    )
    check(
        "hint names the estate even in a flat lab",
        resolve(catalog, FLAT, app="sonarr", estate="foxglove")["network_hint"],
        "foxglove",
    )
    check(
        "hint names shared even in a flat lab",
        resolve(catalog, FLAT, app="caddy")["network_hint"],
        "shared",
    )
    effective = next((t for t in tasks if "network_effective" in set_fact_of(t)), None)
    if effective is None:
        raise AssertionError(
            "resolve-network.yml publishes no network_effective; callers would have to re-merge networks.default themselves, which is the bug this guards"
        )
    else:
        BANDS = {
            "networks": {
                "default": {"cidr": "198.51.100.0/24", "bridge": "vmbr1", "vlan": 0},
                "shared": {"ip_offset": 1034, "max_hosts": 32},
                "personal": {"ip_offset": 1066},
            },
            "infrastructure": {
                "domains": {"personal": {"domain": "a.example", "default": True}}
            },
        }

        def effective_for(config, **kwargs):
            selected = resolve(catalog, config, **kwargs)["network_selected"]
            expression = str(set_fact_of(effective)["network_effective"])
            return render(
                expression, homelabinfra_config=config, network_selected=selected
            )

        shared_band = effective_for(BANDS, app="caddy")
        check("a band inherits the subnet", shared_band.get("cidr"), "198.51.100.0/24")
        check("a band inherits the bridge", shared_band.get("bridge"), "vmbr1")
        check("a band keeps its own offset", shared_band.get("ip_offset"), 1034)
        estate_band = effective_for(BANDS, app="sonarr")
        check(
            "the estate band inherits the same subnet",
            estate_band.get("cidr"),
            "198.51.100.0/24",
        )
        check(
            "the estate band keeps its own offset", estate_band.get("ip_offset"), 1066
        )
        check(
            "a band does not inherit its neighbour's cap",
            estate_band.get("max_hosts"),
            None,
        )


def doctor_and_secret_shape():
    env = {
        k: v
        for k, v in os.environ.items()
        if k
        not in {
            "PROXMOX_API_TOKEN",
            "PROXMOX_API_TOKEN_ID",
            "PROXMOX_API_USER",
            "VAULTWARDEN_ADMIN_TOKEN",
            "CLOUDFLARE_API_TOKEN",
        }
    }

    def doctor(path):
        return subprocess.run(
            ["bash", str(repo / "ansible/scripts/config-doctor.sh"), str(path)],
            capture_output=True,
            text=True,
            env=env,
        )

    for name in ("valid", "multi-estate"):
        result = doctor(fixtures / name)
        assert result.returncode == 0, result.stdout + result.stderr
    with tempfile.TemporaryDirectory() as directory:
        target = Path(directory)
        source = fixtures / "valid"
        for source_path in source.rglob("*"):
            if source_path.is_file():
                relative = source_path.relative_to(source)
                destination = target / relative
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source_path, destination)
        proxmox = yaml.safe_load((target / "proxmox.yml").read_text(encoding="utf-8"))
        for key in ("node_roles", "storage_ids", "floating_vm_cpu_model", "nodes"):
            proxmox["proxmox"].pop(key, None)
        (target / "proxmox.yml").write_text(
            yaml.safe_dump(proxmox, sort_keys=False), encoding="utf-8"
        )
        result = doctor(target)
        assert result.returncode == 0, (
            "single-node Proxmox config should need only proxmox.node and "
            "proxmox.storage\n" + result.stdout + result.stderr
        )

        # A scalar hosting (the old `hosting: appliance`) is refused naming the file;
        # a hosting mapping passes.
        (target / "apps").mkdir(exist_ok=True)
        hosting_file = target / "apps" / "hosting-probe.yml"
        hosting_file.write_text("hosting: appliance\n", encoding="utf-8")
        result = doctor(target)
        output = result.stdout + result.stderr
        assert result.returncode != 0 and "apps/hosting-probe.yml" in output, output
        assert "hosting.method: docker|kubernetes|native" in output, output
        hosting_file.write_text("hosting:\n  method: native\n", encoding="utf-8")
        result = doctor(target)
        assert result.returncode == 0, result.stdout + result.stderr
        hosting_file.unlink()
    # Unimplemented providers must fail before deploy, including estate overrides.
    for field, rejected, accepted in (
        ("notifications.provider", ("discord",), ("ntfy", "gotify", "none")),
        ("dns.provider", ("unknown",), ("adguard", "pihole", "opnsense", "none")),
        ("domains.personal.dns.provider", ("unknown",), ("adguard", "pihole", "opnsense", "none")),
    ):
        for provider in rejected:
            with tempfile.TemporaryDirectory() as directory:
                target = Path(directory) / "config"
                shutil.copytree(fixtures / "multi-estate", target)
                path = target / "infrastructure.yml"
                infra = yaml.safe_load(path.read_text())
                block = infra
                for key in field.split(".")[:-1]:
                    block = block.setdefault(key, {})
                block["provider"] = provider
                path.write_text(yaml.safe_dump(infra))
                result = doctor(target)
                output = result.stdout + result.stderr
                assert result.returncode != 0, output
                errors = [line for line in output.splitlines()
                          if field in line and "one of" in line]
                assert errors and all(value in errors[0] for value in accepted), output

    # mail.provider mailpit needs mail.instance and mail.from_address, not host and port.
    for block, expect in (
        ({"provider": "mailpit", "instance": "mailpit", "from_address": "lab@example.test"}, None),
        ({"provider": "mailpit", "from_address": "lab@example.test"}, "mail.instance"),
        ({"provider": "mailpit", "instance": "mailpit"}, "mail.from_address"),
    ):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "config"
            shutil.copytree(fixtures / "valid", target)
            path = target / "infrastructure.yml"
            infra = yaml.safe_load(path.read_text())
            infra["mail"] = block
            path.write_text(yaml.safe_dump(infra))
            result = doctor(target)
            output = result.stdout + result.stderr
            if expect is None:
                assert result.returncode == 0, output
            else:
                assert result.returncode != 0 and expect in output, output
                assert "mail.host" not in output and "mail.port" not in output, output

    invalid = doctor(fixtures / "invalid")
    assert invalid.returncode != 0, "invalid configuration accepted"
    output = invalid.stdout + invalid.stderr
    for filename, key in (
        ("proxmox.yml", "proxmox.node"),
        ("proxmox.yml", "networks.default.gateway"),
        ("apps/broken-app.yml", "routing"),
        ("apps/broken-app.yml", "stack"),
    ):
        assert any(
            filename in line and key in line for line in output.splitlines()
        ), output
    with tempfile.TemporaryDirectory() as directory:
        target = Path(directory)
        proxmox = yaml.safe_load(
            (fixtures / "valid/proxmox.yml").read_text(encoding="utf-8")
        )
        proxmox["proxmox"]["devices"] = {
            "intel-igpu": {
                "kind": "igpu",
                "mode": "dedicated",
                "node": "fixture-compute-1",
                "stack": "media",
                "identifiers": ["0000:00:02.0"],
            }
        }
        (target / "proxmox.yml").write_text(
            yaml.safe_dump(proxmox, sort_keys=False), encoding="utf-8"
        )
        (target / "infrastructure.yml").write_text(
            (fixtures / "valid/infrastructure.yml").read_text(encoding="utf-8"),
            encoding="utf-8",
        )
        apps = target / "apps"
        apps.mkdir()
        immich = {"stack": "photos", "app": {"gpu_device": "intel-igpu"}}
        (apps / "immich.yml").write_text(
            yaml.safe_dump(immich, sort_keys=False), encoding="utf-8"
        )
        result = doctor(target)
        assert result.returncode == 0, result.stdout + result.stderr

        # Only app.gpu_device changes when moving to a second dedicated iGPU.
        proxmox["proxmox"]["devices"]["second-igpu"] = {
            "kind": "igpu", "mode": "dedicated", "node": "fixture-compute-2",
            "stack": "second-media", "identifiers": ["0000:00:02.0"],
        }
        (target / "proxmox.yml").write_text(
            yaml.safe_dump(proxmox, sort_keys=False), encoding="utf-8"
        )
        immich["app"]["gpu_device"] = "second-igpu"
        (apps / "immich.yml").write_text(
            yaml.safe_dump(immich, sort_keys=False), encoding="utf-8"
        )
        result = doctor(target)
        assert result.returncode == 0, result.stdout + result.stderr
        immich["app"]["gpu_device"] = "intel-igpu"

        immich["stack"] = "media"
        (apps / "immich.yml").write_text(
            yaml.safe_dump(immich, sort_keys=False), encoding="utf-8"
        )
        result = doctor(target)
        assert result.returncode == 0, result.stdout + result.stderr

        # An inherited default stack may differ. The runtime resolver replaces that
        # default with the GPU owner's stack, as it does for explicit instance values.
        immich.pop("stack")
        (apps / "immich.yml").write_text(
            yaml.safe_dump(immich, sort_keys=False), encoding="utf-8"
        )
        result = doctor(target)
        assert result.returncode == 0, result.stdout + result.stderr

        del proxmox["proxmox"]["devices"]["intel-igpu"]["stack"]
        (target / "proxmox.yml").write_text(
            yaml.safe_dump(proxmox, sort_keys=False), encoding="utf-8"
        )
        immich["stack"] = "media"
        (apps / "immich.yml").write_text(
            yaml.safe_dump(immich, sort_keys=False), encoding="utf-8"
        )
        result = doctor(target)
        assert result.returncode == 0, result.stdout + result.stderr
    with tempfile.TemporaryDirectory() as directory:
        target = Path(directory)
        (target / "proxmox.yml").write_text(
            (fixtures / "multi-estate/proxmox.yml").read_text()
        )
        infra = yaml.safe_load(
            (fixtures / "multi-estate/infrastructure.yml").read_text()
        )
        for estate in infra["domains"].values():
            estate.pop("default", None)
        (target / "infrastructure.yml").write_text(yaml.safe_dump(infra))
        result = doctor(target)
        assert (
            result.returncode != 0
        ), "multi-estate config accepted without an explicit default"
        assert (
            "multi-estate map must declare exactly one default: true"
            in result.stdout + result.stderr
        )
    with tempfile.TemporaryDirectory() as directory:
        target = Path(directory)
        (target / "proxmox.yml").write_text(
            (fixtures / "multi-estate/proxmox.yml").read_text()
        )
        infra = yaml.safe_load(
            (fixtures / "multi-estate/infrastructure.yml").read_text()
        )
        infra["domains"]["personal"]["legacy_instances"] = ["authentik", "radarr-2"]
        (target / "infrastructure.yml").write_text(yaml.safe_dump(infra))
        apps = target / "apps"
        apps.mkdir()
        (apps / "authentik.yml").write_text("{}\n")
        (apps / "radarr-2.yml").write_text("{}\n")
        result = doctor(target)
        assert result.returncode == 0, result.stdout + result.stderr

        (apps / "radarr-2.yml").unlink()
        result = doctor(target)
        assert result.returncode != 0, "a stale legacy instance declaration was accepted"
        assert "config/apps/radarr-2.yml does not exist" in result.stdout + result.stderr

        (apps / "radarr-2.yml").write_text("{}\n")
        (apps / "authentik.yml").write_text("routing:\n  estate: foxglove\n")
        result = doctor(target)
        assert result.returncode != 0, "a legacy default name was allowed on another estate"
        assert "must be named authentik-foxglove" in result.stdout + result.stderr

        infra["domains"]["personal"].pop("legacy_instances")
        infra["domains"]["foxglove"]["legacy_instances"] = ["authentik"]
        (target / "infrastructure.yml").write_text(yaml.safe_dump(infra))
        (apps / "authentik.yml").write_text("{}\n")
        result = doctor(target)
        assert result.returncode != 0, "a non-default estate was allowed legacy instances"
        assert "only to the default estate" in result.stdout + result.stderr
    for document, code in (
        (
            {
                "domain": "fixture.invalid",
                "reverse_proxy": {"provider": "caddy", "host": "http://198.51.100.5"},
            },
            0,
        ),
        ({"reverse_proxy": {"admin_password": "fixture-secret"}}, 2),
        ({"backups": {"api_token_id": "fixture-id"}}, 0),
    ):
        result = subprocess.run(
            [sys.executable, str(repo / "ansible/scripts/secret-shape.py")],
            input=json.dumps(document),
            capture_output=True,
            text=True,
        )
        check("generated fact secret shape", result.returncode, code)
        if code:
            assert "admin_password" in result.stderr, result.stderr


if __name__ == "__main__":
    doctor_and_secret_shape()
    fixture_layers_and_provider_gates()
    configuration_layers_and_estates()
    network_selection()
    public_dns_contract()
    print(
        "Config: doctor, precedence, estates, mail, public DNS, providers and networks passed"
    )
