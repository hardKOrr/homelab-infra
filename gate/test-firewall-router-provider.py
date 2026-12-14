#!/usr/bin/env python3
"""firewall.router needs a firewall provider whose provider.yml declares router: true.

Guards against: the router check naming a provider, or accepting one that cannot host it.
Each fake provider is checked alone in its own provider directory.
"""
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "ansible/scripts"))
from router_validation import validate_router  # noqa: E402

ROUTER = {"instance": "gw", "networks": ["lan"], "wan": {"interface": "igb0"},
          "lan": {"interface": "igb1"}}
NETWORKS = {"lan": {"cidr": "192.0.2.0/24", "gateway": "192.0.2.1"}}


def errors(provider_dir, provider):
    found = []
    infra = {"firewall": {"provider": provider, "router": dict(ROUTER),
                          "interfaces": [{"cidr": "192.0.2.0/24", "interface": "lan"}]}}
    validate_router(infra, NETWORKS, lambda where, key, message: found.append((key, message)),
                    str(provider_dir))
    return [(k, m) for k, m in found if k == "firewall.router" and "firewall.provider" in m]


def provider_dir(parent, name, meta):
    root = parent / name
    (root / name).mkdir(parents=True)
    (root / name / "provider.yml").write_text(meta)
    return root


with tempfile.TemporaryDirectory() as tmp:
    capable = provider_dir(Path(tmp), "a", "app: none\nrouter: true\n")
    assert not errors(capable, "a"), "a router: true provider must host firewall.router"
    plain = provider_dir(Path(tmp), "b", "app: none\n")
    assert errors(plain, "b"), "a provider without router: true must be refused"
    assert errors(plain, "none"), "provider none must be refused"
    assert errors(plain, "missing"), "an unknown provider must be refused"
# The real opnsense provider declares router: true.
assert not errors(ROOT / "ansible/tasks/providers/firewall", "opnsense")
print("firewall-router-provider: router needs router: true")
