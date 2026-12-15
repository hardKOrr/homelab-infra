#!/usr/bin/env python3
"""Proof for #1058, remainder group: every hidden task in ansible/ gives an allowed reason.

- Each literal `no_log: true` anywhere under ansible/ starts its comment with
  `unmaskable:` or `registered after:`, and a `registered after:` task is directly
  followed by an include of register-secret.yml. No task keeps the old placeholder.
- The shared loaders register what they load before the first task that holds it:
  load-user-vars.yml and apps/load-config.yml the authored config credentials,
  write-generated-facts.yml its input, sync-secret.yml the Secret values and
  configure-pbs.yml the encoded Ntfy header.
- register_secret_shaped keeps only values under credential-shaped keys, and skips
  descriptor keys such as `api_token_name`.
- The registrations added after a first read pick the secrets out of what was read.
"""

import importlib.util
import re
import sys
from pathlib import Path

sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents
                            if (p / "repo_root.py").is_file())))
from repo_root import ROOT  # noqa: E402

import yaml  # noqa: E402
from ansible.parsing.dataloader import DataLoader  # noqa: E402
from ansible.template import Templar  # noqa: E402

LITERAL = re.compile(r"^\s*no_log:\s*(true|True|yes)\b(?P<rest>.*)$")
ALLOWED = re.compile(r"^\s*#\s*(unmaskable|registered after):\s*\S")
TASK = re.compile(r"^\s*- name:")
ANSIBLE = ROOT / "ansible"


def tasks_of(data) -> list[dict]:
    """Every task mapping in a task file or playbook, blocks flattened, in file order."""
    found = []
    for item in data or []:
        if not isinstance(item, dict):
            continue
        if "tasks" in item or "pre_tasks" in item:
            for key in ("pre_tasks", "tasks", "post_tasks"):
                found.extend(tasks_of(item.get(key)))
            continue
        found.append(item)
        for key in ("block", "rescue", "always"):
            found.extend(tasks_of(item.get(key)))
    return found


def includes_register(task: dict) -> bool:
    target = task.get("ansible.builtin.include_tasks") or task.get("include_tasks") or ""
    return str(target).endswith("register-secret.yml")


def reason_problems(root: Path) -> list[str]:
    problems = []
    for path in sorted((root / "ansible").rglob("*.yml")):
        rel = path.relative_to(root)
        lines = path.read_text(encoding="utf-8").splitlines()
        for number, line in enumerate(lines, 1):
            match = LITERAL.match(line)
            if not match:
                continue
            if not ALLOWED.match(match.group("rest")):
                problems.append(f"{rel}:{number}: no allowed reason: {line.strip()}")
            elif "registered after:" in line:
                rest = lines[number:]
                start = next((i for i, later in enumerate(rest) if TASK.match(later)), None)
                stop = next((i for i, later in enumerate(rest[start + 1:], start + 1)
                             if TASK.match(later)), len(rest)) if start is not None else 0
                if start is None or not any("register-secret.yml" in later
                                            for later in rest[start:stop]):
                    problems.append(f"{rel}:{number}: registered after, "
                                    "but the next task does not register")
    return problems


def check_reasons() -> None:
    problems = reason_problems(ROOT)
    assert not problems, "\n".join(problems)


def registration_before(path: str, name: str) -> dict:
    tasks = tasks_of(yaml.safe_load((ANSIBLE / path).read_text(encoding="utf-8")))
    names = [task.get("name") for task in tasks]
    index = names.index(name)
    earlier = [task for task in tasks[:index] if includes_register(task)]
    assert earlier, f"{path}: nothing registers before {name!r}"
    return earlier[-1]


def template(expression, **variables):
    return Templar(loader=DataLoader(), variables=variables).template(expression)


def check_loaders_register_first() -> None:
    user_vars = registration_before("tasks/load-user-vars.yml",
                                    "Overlay secrets supplied through the environment")
    assert "register_secret_shaped" in user_vars["vars"], user_vars
    shaped = template(user_vars["vars"]["register_secret_shaped"],
                      _config_proxmox={"api_token_secret": "pve"},
                      _config_infrastructure={"mail": {"password": "mail"}})
    assert shaped == [{"api_token_secret": "pve"}, {"mail": {"password": "mail"}}], shaped

    app = registration_before("tasks/apps/load-config.yml",
                              "Publish the loaded application config and authored values")
    assert app["vars"] == {"register_secret_shaped": "{{ _load_config_result.config }}"}, app

    facts = registration_before("tasks/bootstrap/write-generated-facts.yml",
                                "Generated facts | Initialize output data")
    assert "register_secret_shaped" in facts["vars"], facts

    secret = registration_before("tasks/kubernetes/sync-secret.yml",
                                 "k8s secret | Write the runtime copy of the canonical credentials")
    values = template(secret["vars"]["register_secret_values"],
                      k8s_secret_data={"webui-user": "admin", "webui-password": "pw-1",
                                       "DB_HOST": "db", "SECRET_KEY": "sk-1",
                                       "DATABASE_URL": "postgresql://app:pw-2@db:5432/app",
                                       "PUBLIC_URL": "https://app.example.test"})
    # The whole credential-bearing URL is registered: its base64 in the manifest is masked
    # only as a registered value's own form.
    assert values == ["pw-1", "sk-1", "postgresql://app:pw-2@db:5432/app"], values

    header = registration_before("tasks/bootstrap/configure-pbs.yml",
                                 "PBS | Create the webhook notification target")
    encoded = template(header["vars"]["register_secret_values"],
                       notify_pbs_target={"authorization": "Bearer tk"})
    assert encoded == "QmVhcmVyIHRr", encoded  # base64 of "Bearer tk"


def check_shaped_leaves() -> None:
    spec = importlib.util.spec_from_file_location(
        "register_secret_under_test", ANSIBLE / "action_plugins/register_secret.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    config = {
        "proxmox": {"api_token_secret": "pve-secret", "api_token_id": "id",
                    "api_token_name": "ansible", "host": "pve"},
        "apps": [{"mail": {"username": "u", "password": "p"}, "token_ttl": 3600}],
        "litellm": {"api_key_env": "OPENAI_API_KEY"},
    }
    leaves = sorted(module.shaped_leaves(config, module.secret_key()))
    assert leaves == ["p", "pve-secret"], leaves


def check_first_reads_register() -> None:
    cases = [
        ("roles/authentik/tasks/main/secrets.yml",
         "Check whether this instance already has a PostgreSQL database",
         {"_authentik_env_existing": {"PG_PASS": "pg", "AUTHENTIK_SECRET_KEY": "sk",
                                      "AUTHENTIK_LOG_LEVEL": "info"}},
         ["pg", "sk"]),
        ("tasks/app-wiring/bazarr-arr.yml", "Bazarr | Build the wanted connection",
         {"_mw_settings": {"json": {"general": {"use_sonarr": True},
                                    "sonarr": {"apikey": "son", "ip": "h"},
                                    "auth": {"password": "pw", "username": "me"}}}},
         ["son", "pw"]),
        ("roles/wireguard/tasks/restore-staged.yml", "WireGuard restore | Require valid wg-quick syntax",
         {"_wg_restore_strip": {"stdout": "[Interface]\nPrivateKey = priv=\nListenPort = 1\n"
                                          "[Peer]\nPublicKey = pub=\nPresharedKey = psk=\n"}},
         ["priv=", "psk="]),
        ("roles/redis/tasks/reconcile-default-user.yml", "Redis | Require at most one default ACL rule",
         {"_redis_default_acl_rules": ["user default on sanitize-payload #" + "a" * 64 + " ~*"]},
         ["a" * 64]),
        ("tasks/providers/sso/authentik/wire/oauth2-provider.yml", "Wire Authentik | Select existing OAuth2 provider",
         {"_ak_oauth_list": {"json": {"results": [{"name": "x", "client_secret": "cs"},
                                                  {"name": "y"}]}}},
         ["cs"]),
    ]
    for path, name, variables, expected in cases:
        register = registration_before(path, name)
        values = template(register["vars"]["register_secret_values"], **variables)
        assert values == expected, (path, values)


def main() -> None:
    check_reasons()
    check_loaders_register_first()
    check_shaped_leaves()
    check_first_reads_register()
    print("Remainder group no_log reasons proof passed")


if __name__ == "__main__":
    main()
