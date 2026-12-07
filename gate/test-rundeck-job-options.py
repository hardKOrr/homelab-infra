#!/usr/bin/env python3
"""Exercise rendered job scripts and the real runner's literal variable transport.

Guards against: job scripts mangling option values through the runner's variable transport."""

import importlib.util
import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

import yaml
from ansible.parsing.dataloader import DataLoader
from ansible.template import Templar


REPO = Path(__file__).resolve().parents[1]
RENDERER_SPEC = importlib.util.spec_from_file_location("render_job", REPO / "rundeck/render-job.py")
RENDERER = importlib.util.module_from_spec(RENDERER_SPEC)
RENDERER_SPEC.loader.exec_module(RENDERER)
LITERAL = """ leading '" @ = $HOME $(rundeck_canary) `rundeck_canary` {{ 6 * 7 }} {{ lookup('ansible.builtin.env', 'CANARY') }}
{% if true %}text{% endif %} {# comment #}
unicode: café 🧪
"""
VALID_NAME = "App.dev_1-test"
ALIASES = {
    "decommission": {"request_file": "decommission_request_file"},
    "repair-orphan-stack-tag": {
        "instance": "repair_instance",
        "vmids": "repair_vmids",
        "execute": "repair_execute",
        "confirmation": "repair_confirmation",
    },
    "rollback-container": {"instance": "container"},
    "troubleshoot-plex-client": {"log_path": "plex_log_path"},
    "vaultwarden-recovery": {"confirm": "vault_recovery_confirm"},
}
ENVIRONMENT_INPUTS = {"ansible_vault_password", "value"}
CATALOG_VARIABLES = {"app", "app_scope"}


def executable(path, source):
    path.write_text(source, encoding="utf-8")
    path.chmod(0o755)


def run_job(script, env, options):
    return subprocess.run(
        ["bash", "-c", script],
        env=env | {f"RD_OPTION_{key.upper()}": value for key, value in options.items()},
        text=True,
        capture_output=True,
        check=False,
    )


def check_render_validation():
    for script in (
        "lab-run playbook.yml --option key '@option.value@'",
        'lab-run playbook.yml --option key "${option.value}"',
        'lab-run playbook.yml -e "key=$RD_OPTION_VALUE"',
        'lab-run playbook.yml --extra-vars="key=$RD_OPTION_VALUE"',
        'ARGS+=(-e "$key=$value")\nexec lab-run playbook.yml "${ARGS[@]}"',
    ):
        job = {"sequence": {"commands": [{"script": script}]}}
        try:
            RENDERER.check_option_transport(job, "test")
        except ValueError:
            pass
        else:
            raise AssertionError(f"Unsafe job transport accepted: {script}")


def check_job_scripts(work):
    bin_dir = work / "bin"
    bin_dir.mkdir()
    fixture = work / "ansible/playbooks/maintenance/vaultwarden-recovery.yml"
    fixture.parent.mkdir(parents=True)
    fixture.touch()
    (work / "ansible/inventory").mkdir()
    (work / "ansible/inventory/localhost.ini").write_text("localhost ansible_connection=local\n")
    config = work / "ansible.cfg"
    config.write_text("[defaults]\n")
    capture = work / "options.json"
    canary = work / "canary"
    runner = REPO / "ansible/scripts/lab-run.sh"
    env = {
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "LAB_REPO": str(work),
        "LAB_ENV_FILE": str(work / "missing.env"),
        "LAB_VAULT_MARKER": str(work / "missing-marker"),
        "LAB_VENV": str(work),
        "LAB_SEED_MODE": "1",
        "LAB_LOG_BRIEF": "1",
        "ANSIBLE_CONFIG": str(config),
        "CAPTURE": str(capture),
        "CANARY": str(canary),
        "REAL_LAB_RUN": str(runner),
    }
    # Keep rendered scripts and runner transport real, with a fixture playbook and no lab.
    executable(bin_dir / "lab-run", """#!/bin/bash
shift
exec "$REAL_LAB_RUN" playbooks/maintenance/vaultwarden-recovery.yml "$@"
""")
    executable(bin_dir / "rundeck_canary", '#!/bin/bash\ntouch "$CANARY"\n')
    backend = bin_dir / "ansible-playbook"
    executable(backend, """#!/usr/bin/env python3
import json, os, sys
with open(os.environ["CAPTURE"], "w") as stream:
    json.dump(sys.argv[4:], stream)
""")
    request = work / "request.yml"
    request.touch(mode=0o600)

    for source in sorted((REPO / "rundeck/jobs").glob("*.yaml")):
        job = RENDERER.render(source)[0]
        scripts = [command["script"] for command in job["sequence"]["commands"]
                   if re.search(r"\bexec lab-run\b", command.get("script", ""))]
        for script in scripts:
            option_names = {option["name"] for option in job.get("options", [])
                            if "storagePath" not in option}
            inputs = {name: f"{name}:{LITERAL}" for name in option_names}
            for name in option_names & {"instance", "target"}:
                inputs[name] = VALID_NAME
            if source.stem == "decommission":
                # Keep the mode, owner and filename checks under test.
                script = script.replace("/var/lib/rundeck/decommission/", f"{work}/")
                inputs["request_file"] = str(request)
            if source.stem == "vaultwarden-cutover":
                # This job explicitly requires live Vaultwarden even in Seed mode.
                continue

            result = run_job(script, env, inputs)
            assert result.returncode == 0, (source.name, result.stdout, result.stderr)
            args = json.loads(capture.read_text())
            capture.unlink()
            expected = {ALIASES.get(source.stem, {}).get(name, name): value
                        for name, value in inputs.items() if name not in ENVIRONMENT_INPUTS}
            if args:
                assert len(args) == 2 and args[0] == "--extra-vars", (source.name, args)
                loader = DataLoader()
                options = loader.load(args[1])
                actual = {key: value for key, value in options.items() if key not in CATALOG_VARIABLES}
                assert actual == expected, (source.name, actual, expected)
                assert all(getattr(value, "__UNSAFE__", False) for value in options.values()), source
                templar = Templar(loader=loader, variables=options)
                for key, value in actual.items():
                    assert templar.template("{{ " + key + " }}") == value, (source.name, key)
            else:
                assert not expected, (source.name, expected)

            for name in option_names & {"instance", "target"}:
                result = run_job(script, env, inputs | {name: "App.dev_1-test extra=value"})
                assert result.returncode != 0 and "Invalid instance name" in result.stderr, source
                assert not capture.exists() and "[lab-run] Seed mode" not in result.stdout, source

    backend.unlink()
    backend.symlink_to(os.environ.get("GATE_ANSIBLE_PLAYBOOK") or shutil.which("ansible-playbook"))
    fixture.write_text(yaml.safe_dump([{
        "hosts": "localhost", "gather_facts": False,
        "tasks": [
            {"ansible.builtin.set_fact": {"copied": "{{ {'value': vault_recovery_confirm} }}"}},
            {"ansible.builtin.assert": {"that": [
                "vault_recovery_confirm is string",
                "copied.value is string",
                "copied.value == lookup('ansible.builtin.env', 'LITERAL_EXPECTED')",
                "vault_recovery_confirm == copied.value",
            ]}},
        ],
    }]))
    recovery = RENDERER.render(REPO / "rundeck/jobs/vaultwarden-recovery.yaml")[0]
    script = recovery["sequence"]["commands"][0]["script"]
    for value in (LITERAL, "true", "123", "[1, 2]", "{a: 2}"):
        result = run_job(script, env | {"LITERAL_EXPECTED": value}, {"confirm": value})
        assert result.returncode == 0, (repr(value), result.stdout, result.stderr)
    assert not canary.exists(), "The shell evaluated an option value"

    configure = yaml.safe_load((REPO / "ansible/playbooks/maintenance/configure-app.yml").read_text())[0]
    hostname_guard = next(task for task in configure["tasks"]
                          if task.get("name") == "Assert an instance name was supplied")
    fixture.write_text(yaml.safe_dump([{
        "hosts": "localhost", "gather_facts": False, "tasks": [hostname_guard],
    }]))
    configure_job = RENDERER.render(REPO / "rundeck/jobs/configure-app.yaml")[0]
    configure_script = configure_job["sequence"]["commands"][0]["script"]
    configure_env = env | {"ANSIBLE_TEST_PLUGINS": str(REPO / "ansible/test_plugins")}
    result = run_job(configure_script, configure_env, {"instance": "radarr-4k", "reset": "false"})
    assert result.returncode == 0, (result.stdout, result.stderr)
    for name in ("Radarr-4k", "radarr.4k", "radarr_4k"):
        result = run_job(configure_script, configure_env, {"instance": name, "reset": "false"})
        assert result.returncode != 0 and "becomes a hostname" in result.stdout, (
            name, result.stdout, result.stderr,
        )

    # Test the actual Configure assertion that protects subsequent config reloads.
    guard = next(task for task in configure["tasks"]
                 if task.get("name") == "Refuse template syntax in values being written to config")
    fixture.write_text(yaml.safe_dump([{
        "hosts": "localhost", "gather_facts": False,
        "vars": {"_authored": {},
                 "_extra": "{{ {'app': {'text': vault_recovery_confirm}} }}"},
        "tasks": [guard],
    }]))
    result = run_job(script, env, {"confirm": "dashboard @ home"})
    assert result.returncode == 0, (result.stdout, result.stderr)
    for value in ("{{ 6 * 7 }}", "{% if true %}", "{# comment #}"):
        result = run_job(script, env, {"confirm": value})
        assert result.returncode != 0 and "Config options cannot write Jinja" in result.stdout, (
            result.stdout, result.stderr,
        )


if __name__ == "__main__":
    check_render_validation()
    with tempfile.TemporaryDirectory(prefix="rundeck-options-") as directory:
        check_job_scripts(Path(directory))
    print("Rendered Rundeck job options reached Ansible as literal strings")
