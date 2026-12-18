#!/usr/bin/env python3
"""The homelab output callback masks every known secret value in what a run prints.

Runs a real playbook under callback_plugins/homelab.py with three secrets: a vault
contract field (HOMELABINFRA_VAULT_FILE), a Seed-mode environment secret, and a value
registered through tasks/register-secret.yml, plus a bare `url` contract field and short
Seed and registered values. Each is printed by debug, failed with in
stderr and looped over, in plain, base64, URL-encoded and JSON-escaped form. Every form
must read *** and the rest of each message must be unchanged.
Registration must hand no value to another callback, and a run terminated after
registering must leave no copy of the value in any temporary directory.
Public instance and provider names must survive masking so the recovery drill can
read the artifact identifier from backup and restore logs. Otherwise the drill
reports "no recovery point newer than the backup" after a successful backup.
This includes references such as `forgejo_instance` in a runner contract.
A credential equal to a result key (`changed`) must not change which lines print.
A batch larger than the channel queue must register without stalling.
Authored configuration registered by key shape masks its credential-shaped values and
leaves descriptor fields such as `api_token_name` readable.
A credential used as a mapping key, in a result or a structured diff, must stay masked
after YAML quotes it.
A value the channel reader has received but not yet installed must still be masked.

Guards against: the output callback printing a known secret value.
"""

import base64
import importlib.util
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import quote

import yaml


REPO = Path(__file__).resolve().parents[1]
SECRETS = {
    "contract": 'fixture-contract-Ab+/="\\é&q=1',
    "seed": 'fixture-seed-Zx9+/"\\&k=v',
    "registered": 'fixture-registered-Qw7+/"\\&r=s',
    # A bare `url` field is a secret; only suffixed location fields are exempt.
    "contracturl": "fixture-contract-url-Pz5%",
    # Values an environment variable or a play names are masked at any length.
    "seedshort": 'Zq#7"',
    "registeredshort": "X\\w9%",
    # A composite credential, as a Basic-auth header carries it: the encoding of
    # username:password is not derivable from the password's own base64.
    "registeredbasic": "Basic " + base64.b64encode(b"admin:fixture-basic-Hk3+/").decode(),
    # A salted password hash from `openssl passwd -6`, which no registered password yields.
    "registeredhash": "$6$Xk2mQ9$fixtureHashAb+/9.Zq0wE7rT",
}
REGISTERED = ["registered", "registeredshort", "registeredbasic", "registeredhash"]
# Public contract fields stay readable.
CONTRACT_USER = "fixture-contract-user"
CONTRACT_HOST = "fixture-contract-db-host"
CONTRACT_INSTANCE = "fixture-contract-instance"
CONTRACT_PROVIDER = "fixture-contract-provider"


def forms(value):
    return {
        "plain": value,
        "base64": base64.b64encode(value.encode()).decode(),
        "url": quote(value, safe=""),
        "json": json.dumps(value)[1:-1],
    }


CASES = [
    {"label": f"{source}-{form}", "value": text}
    for source, value in SECRETS.items()
    for form, text in forms(value).items()
]

PLAYBOOK = [
    {
        "name": "Secret masking fixture",
        "hosts": "localhost",
        "connection": "local",
        "gather_facts": False,
        "vars_files": ["cases.yml"],
        "tasks": [
            {
                "name": "Register the run-obtained secret",
                "ansible.builtin.include_tasks": str(REPO / "ansible/tasks/register-secret.yml"),
                "vars": {"register_secret_values": "{{ registered_secrets }}"},
            },
            {
                "name": "Print every form",
                "ansible.builtin.debug": {
                    "msg": "debug-start {{ item.label }} {{ item.value }} debug-end user={{ contract_user }} host={{ contract_host }}",
                },
                "loop": "{{ cases }}",
            },
            {
                "name": "Print the recovery point and selected provider",
                "ansible.builtin.debug": {
                    "msg": "host/{{ contract_instance }}/2026-01-01T12:00:00Z provider={{ contract_provider }}",
                },
            },
            {
                "name": "Print the registered secret in a worker diagnostic",
                "gate_verbose": {"credential": "{{ registered_secret }}"},
            },
            {
                "name": "Fail with every form in stderr",
                "ansible.builtin.command": {
                    "argv": ["sh", "-c", 'printf "stderr-start %s %s stderr-end\\n" "$1" "$2" >&2; exit 3',
                             "sh", "{{ item.label }}", "{{ item.value }}"],
                },
                "loop": "{{ cases }}",
                "ignore_errors": True,
            },
            {
                "name": "Loop over every secret",
                "ansible.builtin.command": {"argv": ["true", "{{ item }}"]},
                "loop": "{{ cases | map(attribute='value') | list }}",
                "changed_when": True,
            },
            {
                "name": "Fail the run with the plain secret",
                "ansible.builtin.command": {
                    "argv": ["sh", "-c", 'echo "final-start $1 final-end" >&2; exit 4', "sh",
                             "{{ registered_secret }}"],
                },
            },
        ],
    }
]


# An aggregate callback enabled beside homelab. It receives its own copy of each result,
# so it shows what any non-masking callback would see from the registration task.
CAPTURE_CALLBACK = """
import json, os
from ansible.plugins.callback import CallbackBase

class CallbackModule(CallbackBase):
    CALLBACK_VERSION = 2.0
    CALLBACK_TYPE = 'aggregate'
    CALLBACK_NAME = 'gate_capture'
    CALLBACK_NEEDS_ENABLED = True

    def _keep(self, result):
        if result._task.get_name() == 'Register secret values for masking':
            with open(os.environ['GATE_CAPTURE'], 'a') as handle:
                handle.write(json.dumps(result._result, default=str) + '\\n')

    v2_runner_on_ok = v2_runner_on_failed = v2_runner_item_on_ok = _keep
"""

# A notification callback that needs no enabling, so Ansible loads it from the plugin path
# with callbacks_enabled unset. It records the failed credential request it is handed.
AUTO_CALLBACK = """
import json, os
from ansible.plugins.callback import CallbackBase

class CallbackModule(CallbackBase):
    CALLBACK_VERSION = 2.0
    CALLBACK_TYPE = 'notification'
    CALLBACK_NAME = 'gate_auto'

    def v2_runner_on_failed(self, result, ignore_errors=False):
        if result._task.get_name().endswith('Send the credential'):
            with open(os.environ['GATE_AUTO_CAPTURE'], 'a') as handle:
                handle.write(json.dumps(result._result, default=str) + '\\n')
"""

# A module that reports whether Ansible told it to keep its arguments out of the target's
# syslog and journal, which is where it writes them before any callback runs.
SYSLOG_MODULE = """
from ansible.module_utils.basic import AnsibleModule

def main():
    module = AnsibleModule(argument_spec={'headers': {'type': 'dict', 'no_log': False}})
    module.exit_json(changed=False, no_target_syslog=bool(module.no_log))

main()
"""

VERBOSE_ACTION = """
from ansible.plugins.action import ActionBase
from ansible.utils.display import Display

class ActionModule(ActionBase):
    _requires_connection = False

    def run(self, tmp=None, task_vars=None):
        Display().vvv("diagnostic-start %s diagnostic-end" % self._task.args['credential'])
        return super().run(tmp, task_vars)
"""

# A test action that reports a structured diff whose mappings use a credential as a key;
# _get_diff serializes those through _serialize_diff, not _dump_results.
DIFF_ACTION = """
from ansible.plugins.action import ActionBase

class ActionModule(ActionBase):
    _requires_connection = False

    def run(self, tmp=None, task_vars=None):
        result = super().run(tmp, task_vars)
        key = self._task.args['key']
        result.update(changed=True, diff={'before': {key: 'diff-before'},
                                          'after': {key: 'diff-after'}})
        return result
"""

# Only the registration step, under the stock callback with every ok result printed.
# Credentials equal to result keys and to the loop variable. At normal verbosity a
# changed result prints only if the callback still reads its `changed` key.
# A credential YAML must quote as a mapping key: it prints `'!fixture-key''quoted'`.
KEY_SECRET = "!fixture-key'quoted"
# A second credential key, so two keys mask to the same text beside a literal `***` key.
KEY_SECRET_2 = "fixture-key-second-Tb6"
OVERLAP_SECRETS = ["changed", "results", "item", KEY_SECRET, KEY_SECRET_2]
OVERLAP = [
    {
        "name": "Credentials that overlap result keys",
        "hosts": "localhost",
        "connection": "local",
        "gather_facts": False,
        "tasks": [
            {
                "name": "Register credentials equal to result keys",
                "ansible.builtin.include_tasks": str(REPO / "ansible/tasks/register-secret.yml"),
                "vars": {"register_secret_values": OVERLAP_SECRETS},
            },
            {
                "name": "Report a change per item",
                "ansible.builtin.command": {"argv": ["true", "{{ item }}"]},
                "loop": ["alpha", "beta"],
                "changed_when": True,
            },
            {
                "name": "Report a change",
                "ansible.builtin.command": {"argv": ["true"]},
                "changed_when": True,
            },
            {
                "name": "Report a structured diff keyed by a credential",
                "gate_diff": {"key": "{{ key_secret }}"},
                "vars": {"key_secret": KEY_SECRET},
            },
            {
                "name": "Print a credential as a mapping key",
                "ansible.builtin.debug": {
                    "msg": "{{ {key_secret: 'keyed-value', key_secret_2: 'keyed-second',"
                           " '***': 'keyed-literal'} }}",
                },
                "vars": {"key_secret": KEY_SECRET, "key_secret_2": KEY_SECRET_2},
            },
        ],
    }
]

# One host, one registration task, far more values than the kernel's datagram queue holds
# (about 70 small ones): the callback must drain them while the task is still sending.
BATCH_SECRETS = [f"fixture-batch-{index:04d}-Kd8" for index in range(300)]
NESTED_SECRET = "fixture-nested-Pw3"
# register_secret_shaped: only values under credential-shaped keys, and not a descriptor.
SHAPED_SECRET = "fixture-shaped-Tq7"
SHAPED_PLAIN = "fixture-shaped-name"
SHAPED_CONFIG = {"proxmox": {"api_token_secret": SHAPED_SECRET, "api_token_name": SHAPED_PLAIN,
                             "host": "fixture-shaped-host"}}
BATCH = [
    {
        "name": "A registration batch larger than the channel queue",
        "hosts": "localhost",
        "connection": "local",
        "gather_facts": False,
        "tasks": [
            {
                "name": "Register a large batch",
                "ansible.builtin.include_tasks": str(REPO / "ansible/tasks/register-secret.yml"),
                "vars": {"register_secret_values": BATCH_SECRETS + [{"config": {"example.test": {"password": NESTED_SECRET}}}]},
            },
            {
                "name": "Print the last value of the batch",
                "ansible.builtin.debug": {"msg": f"batch-start {BATCH_SECRETS[-1]} {NESTED_SECRET} batch-end"},
            },
            {
                "name": "Register authored configuration by key shape",
                "ansible.builtin.include_tasks": str(REPO / "ansible/tasks/register-secret.yml"),
                "vars": {"register_secret_shaped": [SHAPED_CONFIG]},
            },
            {
                "name": "Print the shaped values",
                "ansible.builtin.debug": {"msg": f"shaped-start {SHAPED_SECRET} {SHAPED_PLAIN} shaped-end"},
            },
        ],
    }
]

REGISTER_ONLY = [
    {
        "name": "Registration under a non-masking callback",
        "hosts": "localhost",
        "connection": "local",
        "gather_facts": False,
        "vars_files": ["cases.yml"],
        "tasks": [PLAYBOOK[0]["tasks"][0]],
    }
]

# A credential-bearing task the way the Servarr role writes one: `no_log` follows
# servarr_no_log, and the request fails with the key in its headers. The play reaches it
# through include_role, so the role defaults have the precedence they have in production
# and an inventory variable can override them.
CREDENTIAL_SEND = {
    "name": "Send the credential",
    "ansible.builtin.uri": {
        "url": "http://127.0.0.1:9/api",
        "headers": {"X-Api-Key": "{{ registered_secret }}"},
    },
    "no_log": "{{ servarr_no_log | default(true) }}",
}
CREDENTIAL_TASKS = [
    {
        "name": "Report the target syslog setting",
        "gate_syslog": {"headers": {"X-Api-Key": "not a secret"}},
        "register": "syslog_setting",
    },
    {
        "name": "Require the credential not to reach the target syslog",
        "ansible.builtin.assert": {"that": "syslog_setting.no_target_syslog"},
    },
    CREDENTIAL_SEND,
]


def credential_play(tasks_file):
    return [
        {
            "name": "Credential task under the Servarr no_log default",
            "hosts": "localhost",
            "connection": "local",
            "gather_facts": False,
            "vars_files": ["cases.yml"],
            "tasks": [
                PLAYBOOK[0]["tasks"][0],
                {"name": "Run the credential tasks as the role",
                 "ansible.builtin.include_role": {"name": "servarr", "tasks_from": tasks_file}},
            ],
        }
    ]


# Registers, then waits to be terminated the way lab-run.sh cancels a run (SIGTERM).
CANCELLED = [
    {
        "name": "Registration in a cancelled run",
        "hosts": "localhost",
        "connection": "local",
        "gather_facts": False,
        "vars_files": ["cases.yml"],
        "tasks": [
            PLAYBOOK[0]["tasks"][0],
            {"name": "Wait to be cancelled", "ansible.builtin.command": {"argv": ["sleep", "120"]}},
        ],
    }
]


def cancel_run(playbook_bin, work, env):
    """Terminate a run once it has registered its secrets; return its output."""
    log = work / "cancel.log"
    with open(log, "w") as stream:
        proc = subprocess.Popen(
            [playbook_bin, "-i", "localhost,", str(work / "cancelled.yml")],
            env=env, cwd=work, stdin=subprocess.DEVNULL, stdout=stream,
            stderr=subprocess.STDOUT, start_new_session=True,
        )
        try:
            deadline = time.time() + 120
            while time.time() < deadline and proc.poll() is None:
                if "TASK [Wait to be cancelled]" in log.read_text(encoding="utf-8"):
                    break
                time.sleep(0.5)
            proc.terminate()
            try:
                proc.wait(timeout=60)
            except subprocess.TimeoutExpired:
                pass
        finally:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass
            proc.wait()
    return log.read_text(encoding="utf-8")


def files_holding(roots, values):
    """Every file under roots that holds one of values, in plain or JSON-escaped form."""
    needles = {form.encode() for value in values for form in (value, json.dumps(value)[1:-1])}
    found = []
    for root in roots:
        for path in Path(root).rglob("*"):
            if path.is_file() and any(needle in path.read_bytes() for needle in needles):
                found.append(str(path.relative_to(root.parent)))
    return found


def run_playbook(playbook_bin, work, env, playbook, verbose=True, extra=()):
    return subprocess.run(
        [playbook_bin, *(["-v"] if verbose else []), *extra, "-i", "localhost,",
         str(work / playbook)],
        env=env, cwd=work, stdin=subprocess.DEVNULL, text=True, capture_output=True,
        check=False,
    )


def check_reader_race():
    """A value the reader has received but not yet installed must still be masked."""
    spec = importlib.util.spec_from_file_location(
        "homelab_callback_under_test", REPO / "ansible/callback_plugins/homelab.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    masker = module.SecretMasker()
    received = threading.Event()
    install = masker.add

    def slow_add(value, minimum=1):
        # Pause the reader between receiving a value and installing it.
        if threading.current_thread().name == "homelab-mask-reader":
            received.set()
            time.sleep(1.5)
        install(value, minimum)

    masker.add = slow_add
    saved = os.environ.get(module._CHANNEL_ENV)
    try:
        masker.open_channel()
        _, _, fd = os.environ[module._CHANNEL_ENV].partition(":")
        value = "fixture-in-flight-Hn4"
        with socket.socket(fileno=os.dup(int(fd))) as sender:
            sender.send(value.encode())
        if not received.wait(10):
            return ["the channel reader never received the in-flight value"]
        rendered = masker.text(f"render-start {value} render-end")
    finally:
        if saved is None:
            os.environ.pop(module._CHANNEL_ENV, None)
        else:
            os.environ[module._CHANNEL_ENV] = saved
    if rendered != "render-start *** render-end":
        return [f"a value the reader had received but not installed rendered as {rendered!r}"]
    return []


def main():
    playbook_bin = os.environ.get("GATE_ANSIBLE_PLAYBOOK") or shutil.which("ansible-playbook")
    if not playbook_bin:
        print("FAIL: ansible-playbook not found")
        return 1
    errors = check_reader_race()
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        temp_roots = [work / "tmp", work / "ansible-local", work / "ansible-remote"]
        for root in temp_roots:
            root.mkdir()
        (work / "plugins").mkdir()
        (work / "plugins/gate_capture.py").write_text(CAPTURE_CALLBACK, encoding="utf-8")
        (work / "actions").mkdir()
        (work / "actions/gate_verbose.py").write_text(VERBOSE_ACTION, encoding="utf-8")
        (work / "vault.json").write_text(json.dumps({
            "apps": {"fixture": {"api_key": SECRETS["contract"], "url": SECRETS["contracturl"],
                                 "username": CONTRACT_USER, "database_host": CONTRACT_HOST,
                                 "instance": CONTRACT_INSTANCE, "forgejo_instance": CONTRACT_INSTANCE,
                                 "provider": CONTRACT_PROVIDER}},
        }), encoding="utf-8")
        (work / "cases.yml").write_text(yaml.safe_dump({
            "cases": CASES,
            "registered_secret": SECRETS["registered"],
            "registered_secrets": [SECRETS[name] for name in REGISTERED],
            "contract_user": CONTRACT_USER,
            "contract_host": CONTRACT_HOST,
            "contract_instance": CONTRACT_INSTANCE,
            "contract_provider": CONTRACT_PROVIDER,
        }), encoding="utf-8")
        (work / "playbook.yml").write_text(yaml.safe_dump(PLAYBOOK, sort_keys=False), encoding="utf-8")
        (work / "register-only.yml").write_text(yaml.safe_dump(REGISTER_ONLY, sort_keys=False),
                                                encoding="utf-8")
        env = {key: value for key, value in os.environ.items()
               if not key.startswith(("ANSIBLE_", "HOMELABINFRA_", "BW_", "LAB_"))}
        env.update({
            "ANSIBLE_CONFIG": str(REPO / "ansible/ansible.cfg"),
            "ANSIBLE_LIBRARY": str(work / "library"),
            "ANSIBLE_ROLES_PATH": str(work / "roles"),
            "ANSIBLE_NOCOLOR": "1",
            "TMPDIR": str(work / "tmp"),
            "ANSIBLE_LOCAL_TEMP": str(work / "ansible-local"),
            "ANSIBLE_REMOTE_TEMP": str(work / "ansible-remote"),
        })
        masked_env = env | {
            "ANSIBLE_ACTION_PLUGINS": f"{REPO / 'ansible/action_plugins'}:{work / 'actions'}",
            "ANSIBLE_CALLBACK_PLUGINS": f"{REPO / 'ansible/callback_plugins'}:{work / 'plugins'}",
            "ANSIBLE_CALLBACKS_ENABLED": "gate_capture",
            "GATE_CAPTURE": str(work / "capture.jsonl"),
            "HOMELABINFRA_VAULT_FILE": str(work / "vault.json"),
            "LAB_MAIL_PASSWORD": SECRETS["seed"],
            "LAB_DNS_API_KEY": SECRETS["seedshort"],
        }
        run = run_playbook(playbook_bin, work, masked_env, "playbook.yml",
                           verbose=False, extra=("-vvv",))
        capture = (work / "capture.jsonl").read_text(encoding="utf-8") \
            if (work / "capture.jsonl").exists() else ""
        (work / "cancelled.yml").write_text(yaml.safe_dump(CANCELLED, sort_keys=False),
                                            encoding="utf-8")
        cancelled = cancel_run(playbook_bin, work, masked_env)
        leftovers = files_holding(temp_roots, [SECRETS[name] for name in REGISTERED])

        plain_env = env | {"ANSIBLE_STDOUT_CALLBACK": "default", "ANSIBLE_DISPLAY_OK_HOSTS": "1"}
        plain = run_playbook(playbook_bin, work, plain_env, "register-only.yml")

        (work / "library").mkdir()
        (work / "library/gate_syslog.py").write_text(SYSLOG_MODULE, encoding="utf-8")
        (work / "autoplugins").mkdir()
        (work / "autoplugins/gate_auto.py").write_text(AUTO_CALLBACK, encoding="utf-8")
        # A stand-in `servarr` role: the real defaults file, linked so it is loaded as role
        # defaults, with the credential tasks in place of the role's own.
        role = work / "roles/servarr"
        (role / "tasks").mkdir(parents=True)
        (role / "defaults").mkdir()
        (role / "defaults/main.yml").symlink_to(REPO / "ansible/roles/servarr/defaults/main.yml")
        (role / "tasks/credential-tasks.yml").write_text(yaml.safe_dump(CREDENTIAL_TASKS),
                                                         encoding="utf-8")
        (role / "tasks/credential-send.yml").write_text(yaml.safe_dump([CREDENTIAL_SEND]),
                                                        encoding="utf-8")
        (work / "credential.yml").write_text(
            yaml.safe_dump(credential_play("credential-tasks.yml"), sort_keys=False),
            encoding="utf-8")
        # An inventory that turns target logging back on must not expose the key.
        (work / "override/group_vars").mkdir(parents=True)
        (work / "override/group_vars/all.yml").write_text("ansible_no_target_syslog: false\n",
                                                          encoding="utf-8")
        (work / "override/cases.yml").write_text((work / "cases.yml").read_text(encoding="utf-8"),
                                                 encoding="utf-8")
        (work / "override/credential.yml").write_text(
            yaml.safe_dump(credential_play("credential-send.yml"), sort_keys=False),
            encoding="utf-8")
        sole_env = {key: value for key, value in masked_env.items()
                    if key not in ("ANSIBLE_CALLBACKS_ENABLED", "GATE_CAPTURE")}
        override = run_playbook(playbook_bin, work, sole_env, "override/credential.yml")
        credential = {
            "masking callback alone": run_playbook(playbook_bin, work, sole_env, "credential.yml"),
            "masking callback plus another": run_playbook(playbook_bin, work, masked_env,
                                                          "credential.yml"),
            "default callback": run_playbook(playbook_bin, work, plain_env, "credential.yml"),
            # No callbacks_enabled, yet Ansible loads a notification plugin that does not
            # need enabling and so sees the raw result.
            "masking callback plus an auto-loaded one": run_playbook(
                playbook_bin, work, sole_env | {
                    "ANSIBLE_CALLBACK_PLUGINS":
                        f"{REPO / 'ansible/callback_plugins'}:{work / 'autoplugins'}",
                    "GATE_AUTO_CAPTURE": str(work / "auto.jsonl")},
                "credential.yml"),
        }

        auto = (work / "auto.jsonl").read_text(encoding="utf-8") \
            if (work / "auto.jsonl").exists() else ""

        (work / "overlap.yml").write_text(yaml.safe_dump(OVERLAP, sort_keys=False), encoding="utf-8")
        (work / "actions/gate_diff.py").write_text(DIFF_ACTION, encoding="utf-8")
        overlap = run_playbook(playbook_bin, work, masked_env, "overlap.yml", verbose=False,
                               extra=("--diff",))

        (work / "batch.yml").write_text(yaml.safe_dump(BATCH, sort_keys=False), encoding="utf-8")
        started = time.time()
        batch = run_playbook(playbook_bin, work, masked_env, "batch.yml", verbose=False)
        batch_seconds = time.time() - started

    output = run.stdout + run.stderr
    if os.environ.get("GATE_MASKING_LOG"):
        Path(os.environ["GATE_MASKING_LOG"]).write_text(output, encoding="utf-8")
    if run.returncode != 2:
        errors.append(f"expected the final task to fail the run (rc 2), got rc {run.returncode}")
    for case in CASES:
        if case["value"] in output:
            errors.append(f"{case['label']} printed unmasked")
        for marker in (f"debug-start {case['label']} *** debug-end user={CONTRACT_USER} host={CONTRACT_HOST}",
                       f"stderr-start {case['label']} *** stderr-end"):
            if marker not in output:
                errors.append(f"missing masked message: {marker}")
    for expected in ("final-start *** final-end", "(item=***)", "HOMELAB_RUN result=FAILED",
                     "diagnostic-start *** diagnostic-end",
                     f"host/{CONTRACT_INSTANCE}/2026-01-01T12:00:00Z provider={CONTRACT_PROVIDER}"):
        if expected not in output:
            errors.append(f"missing {expected!r}")

    # The registration result itself must never carry the value, to any callback.
    if f'"registered": {len(REGISTERED)}' not in capture:
        errors.append(f"the capture callback saw no registration result: {capture[:300]!r}")
    for name in REGISTERED:
        if any(form in capture or json.dumps(form)[1:-1] in capture
               for form in forms(SECRETS[name]).values()):
            errors.append(f"a second callback received {name} from its registration task")
    overlap_output = overlap.stdout + overlap.stderr
    if overlap.returncode != 0:
        errors.append(f"the key-overlap run failed (rc {overlap.returncode})")
    overlap_lines = overlap_output.splitlines()
    for expected in ("***: [localhost] => (***=alpha)", "***: [localhost] => (***=beta)",
                     "***: [localhost]"):
        if expected not in overlap_lines:
            errors.append(f"a credential equal to a result key hid the result line {expected!r}")
    batch_output = batch.stdout + batch.stderr
    if batch.returncode != 0 or batch_seconds > 45:
        errors.append(f"registering {len(BATCH_SECRETS)} values in one task failed "
                      f"(rc {batch.returncode}, {batch_seconds:.0f}s)")
    if "batch-start *** *** batch-end" not in batch_output or BATCH_SECRETS[-1] in batch_output \
            or NESTED_SECRET in batch_output:
        errors.append("the last value of a large registration batch printed unmasked")
    if f"shaped-start *** {SHAPED_PLAIN} shaped-end" not in batch_output:
        errors.append("register_secret_shaped did not mask the credential-shaped value "
                      "and only that value")
    if "multi-threaded" in output + batch_output:
        errors.append("the channel reader thread made Python warn about fork")
    if "fixture-key" in overlap_output:
        errors.append("a credential used as a mapping key printed unmasked after YAML quoting")
    for value in ("keyed-value", "keyed-second", "keyed-literal", "diff-before", "diff-after"):
        if value not in overlap_output:
            errors.append(f"a mapping entry was lost when its key was masked: {value}")
    if "TASK [Wait to be cancelled]" not in cancelled:
        errors.append("the cancelled run never reached the task after registration")
    if leftovers:
        errors.append(f"a registered secret survived the cancelled run in: {leftovers}")
    for name in REGISTERED:
        if SECRETS[name] in cancelled:
            errors.append(f"the cancelled run printed {name}")
    plain_output = plain.stdout + plain.stderr
    if plain.returncode != 0:
        errors.append(f"registration under the default callback failed (rc {plain.returncode})")
    if "Register secret values for masking" not in plain_output:
        errors.append("the default callback did not print the registration task")
    for name in REGISTERED:
        if SECRETS[name] in plain_output or json.dumps(SECRETS[name])[1:-1] in plain_output:
            errors.append(f"the default callback printed {name}")

    registered_value = SECRETS["registered"]
    for label, outcome in credential.items():
        text = outcome.stdout + outcome.stderr
        if outcome.returncode != 2:
            errors.append(f"credential task under the {label} should fail (rc 2), got {outcome.returncode}")
        for form in forms(registered_value).values():
            if form in text:
                errors.append(f"credential task under the {label} printed the key")
    override_text = override.stdout + override.stderr
    if override.returncode != 2:
        errors.append(f"credential task with target logging enabled should fail (rc 2), got {override.returncode}")
    if "censored" not in override_text:
        errors.append("credential task should keep no_log when the inventory enables target logging")
    for form in forms(registered_value).values():
        if form in override_text:
            errors.append("credential task printed the key when the inventory enables target logging")
    alone = credential["masking callback alone"]
    if "***" not in alone.stdout + alone.stderr or "censored" in alone.stdout + alone.stderr:
        errors.append("the masking callback alone should show the failed request with the key as ***")
    for label in ("masking callback plus another", "default callback",
                  "masking callback plus an auto-loaded one"):
        outcome = credential[label]
        if "censored" not in outcome.stdout + outcome.stderr:
            errors.append(f"credential task under the {label} should keep no_log")

    if not auto:
        errors.append("the auto-loaded callback was never handed the failed request")
    for form in forms(registered_value).values():
        if form in auto:
            errors.append("an auto-loaded callback received the key in the failed request result")

    if errors:
        print("\n".join(f"FAIL: {error}" for error in errors))
        print("---- output tail ----")
        print(output[-3000:])
        print("---- batch output ----")
        print(batch_output[-1500:])
        print("---- key-overlap output ----")
        print(overlap_output[-1500:])
        print("---- default callback output ----")
        print(plain_output[-1500:])
        return 1
    print(f"PASS: {len(CASES)} secret forms masked in debug, stderr and loop output; "
          "registration exposes no value to another callback")
    return 0

if __name__ == "__main__":
    sys.exit(main())
