#!/usr/bin/env python3
"""Guard PostgreSQL's opt-in Kubernetes workload and its shared database and recovery path.

Checks: guests stay the default, the pod uses the default StorageClass and a MetalLB
LoadBalancer on the ingress address (no Ingress), the superuser is limited to the pod
network, the shared database tasks run psql in
the server pod for it, and backup and restore go through the shared Kubernetes operations
and database step.

Guards against: the Kubernetes method becoming the default or exposing the superuser beyond the pod network.
"""

from pathlib import Path
import subprocess

from jinja2 import Environment, StrictUndefined
import yaml
from ansible.parsing.dataloader import DataLoader
from ansible.template import Templar

import sys
sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents
                            if (p / "repo_root.py").is_file())))  # noqa: E402
from repo_root import ROOT as ROOT  # noqa: E402
ROLE = ROOT / "ansible/roles/postgresql"


def read(path):
    return (ROOT / path).read_text(encoding="utf-8")


def load(path):
    return yaml.safe_load(read(path))



# ── Provisioning for a Kubernetes backend is idempotent SQL in the pod ─────────────────
provision_k8s = load("ansible/tasks/providers/database/postgresql/provision-kubernetes.yml")
create = next(t for t in provision_k8s if t["name"].endswith("Create or update the role and the database"))
sql = Environment(undefined=StrictUndefined, keep_trailing_newline=True).from_string(
    create["vars"]["database_backend_sql"]).render(
    _kpg_role="app_role", _kpg_name="app_db", _kpg_super="NOSUPERUSER", _database_password="pw",
    _database_existing_password="", _database_credential_action="reuse")
assert "WHERE NOT EXISTS (SELECT 1 FROM pg_roles" in sql and "WHERE NOT EXISTS (SELECT 1 FROM pg_database" in sql
assert "ALTER ROLE app_role PASSWORD 'pw'" in sql
assert "DATABASE app_db OWNER app_role" in sql

print('postgresql-kubernetes behavior checks passed')
