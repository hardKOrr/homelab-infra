#!/usr/bin/env python3
"""Check Odoo's restore-swap inputs.

gate/test-restore-swap.py proves the swap, the database dump, load and rollback. This test
proves what Odoo supplies: its data_dir as the image's uid, its database and dump, and its
service and health URL.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents
                            if (p / "repo_root.py").is_file())))  # noqa: E402
from restore_swap_inputs import swap_inputs  # noqa: E402


def main():
    swap = swap_inputs("odoo", "restore-guest.yml")
    assert swap["recovery_swap_archives"] == ["database.pxar", "filestore.pxar"]
    assert swap["recovery_swap_paths"] == [{
        "path": "{{ _odoo_restore_filestore_path }}", "source": "filestore",
        "owner": "{{ odoo_owner }}", "group": "{{ odoo_group }}",
        "mode": "0750"}]
    assert swap["recovery_swap_database"] == {
        "instance": "{{ restore_target }}", "config": "{{ app_config.app.database }}", "dump": "database/odoo.dump"}
    assert swap["recovery_swap_runtime"] == "{{ app_config.hosting.method | default('docker') }}"
    assert swap["recovery_swap_stop_services"] == ["{{ odoo_native_service if odoo_native | bool else 'odoo' }}"]
    assert swap["recovery_swap_compose_project"] == "/opt/{{ restore_target }}"
    assert swap["recovery_swap_health_url"].endswith("/web/health")
    print("Odoo: restore swap inputs passed")


if __name__ == "__main__":
    main()
