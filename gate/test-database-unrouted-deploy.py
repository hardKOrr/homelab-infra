#!/usr/bin/env python3
"""Rendered Deploy facts for an unrouted database backend.

Guards against: an unrouted backend (`routing.proxy: none`) that wrongly requires a domain,
gets a routed hostname, or records a URL. Evaluates deploy-resolve.yml's and deploy.yml's own
Jinja expressions.
"""

import sys
from pathlib import Path

import yaml
from jinja2 import Environment, StrictUndefined

sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents
                            if (p / "repo_root.py").is_file())))
from repo_root import ROOT as REPO  # noqa: E402


def read_yaml(path):
    return yaml.safe_load((REPO / path).read_text(encoding="utf-8"))


def render(expression, **variables):
    body = expression.strip()
    assert body.startswith("{{") and body.endswith("}}"), expression
    environment = Environment(undefined=StrictUndefined)
    environment.filters["bool"] = lambda value: value in (True, "True", "true", "yes", 1)
    return environment.compile_expression(body[2:-2])(**variables)


def main():
    plays = read_yaml("ansible/playbooks/apps/deploy.yml")
    derive = next(t for t in read_yaml("ansible/tasks/apps/deploy-resolve.yml")
                  if "_deploy_routed" in t.get("ansible.builtin.set_fact", {}))
    expression = derive["ansible.builtin.set_fact"]["_deploy_routed"]
    assert render(expression, app_config={"routing": {"proxy": "none"}}) is False
    assert render(expression, app_config={"routing": {}}) is True
    # An unrouted backend deploys before any domain fact exists: its hostname is the bare
    # subdomain. A routed app still requires the domain.
    domain = derive["vars"]["_deploy_domain"]
    fqdn = derive["ansible.builtin.set_fact"]["_deploy_fqdn"]
    unrouted = {"app_config": {"routing": {"proxy": "none"}}, "homelabinfra_infra": {}, "instance": "pg"}
    unrouted["_deploy_domain"] = render(domain, **unrouted)
    assert render(fqdn, **unrouted) == "pg"
    routed = {"app_config": {"routing": {}}, "homelabinfra_infra": {"domain": "example.test"},
              "instance": "app"}
    routed["_deploy_domain"] = render(domain, **routed)
    assert render(fqdn, **routed) == "app.example.test"

    guest = next(t for t in plays[3]["tasks"]
                 if "record-app-on-guest.yml" in str(t.get("ansible.builtin.include_tasks")))
    url = guest["vars"]["record_guest_url"]
    assert render(url, _deploy_routed=False, _deploy_fqdn="db.example.test") == ""
    assert render(url, _deploy_routed=True, _deploy_fqdn="app.example.test") == "https://app.example.test"
    print("Unrouted database Deploy renders a bare hostname and records no URL")


if __name__ == "__main__":
    main()
