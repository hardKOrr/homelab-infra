#!/usr/bin/env python3
"""Guard migrated slots against provider-name comparisons outside their own files.

A slot's providers are its folders under ansible/tasks/providers/<slot>/; a folder whose name
starts with `_` is shared code, not a provider. Database engines are compared through any
`*database*.provider` or engine variable, and the backend roles that deploy them
(BACKEND_ROLES) may name their own engine. Every database engine supplies DATABASE_OPERATIONS.

Guards against: shared dispatch requiring edits when another provider folder is added.
"""
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[1]
SLOTS = ('dns', 'firewall', 'reverse_proxy', 'notifications', 'monitoring', 'sso', 'database', 'mail')  # Extend as each slot's seam merges.
# Extra references to a slot's provider beyond `<slot>.provider`.
EXTRA_REFERENCES = {
    'database': r'(?:\b[\w.]*database\w*\.provider\b|\b\w*database_engine\b|\b_kds(?:_engine|\.engine)\b)'
                r'(?:\s*\|\s*default\([^)]*\))*',
}
BACKEND_ROLES = {'database': ('postgresql', 'mysql', 'mariadb')}
DATABASE_OPERATIONS = ('provider.yml', 'connection.yml', 'provision.yml', 'guard.yml', 'drop.yml',
                       'client.yml', 'dump.yml', 'restore.yml', 'canary.yml', 'canary-run.yml')


def providers(slot):
    """The slot's provider folders; `_`-prefixed folders are shared code."""
    root = ROOT / 'ansible/tasks/providers' / slot
    return sorted(path for path in root.iterdir() if path.is_dir() and not path.name.startswith('_'))


def violations(text, slot):
    # Cover Jinja dotted/get forms, Python aliases, and shell intake variables/case arms.
    extra = EXTRA_REFERENCES.get(slot)
    reference = rf'''(?:{extra + '|' if extra else ''}\b[\w.]*{slot}\.provider\b|\b[\w.]+\.get\(["']{slot}["'][^\n]*?get\(["']provider["'][^\n]*?\)|\b(?:_cw_{slot}|{slot}_provider|estate_provider|LAB_{slot.upper()})\b)'''
    literal = r'''["'](?!none["'])([a-z][a-z0-9_-]*)["']'''
    comparison = re.compile(reference + r"[\"']?\s*(?:==|!=|\b(?:not\s+)?in\b|=)\s*(?:[\[(]\s*)?" + literal, re.I)
    lines = [text.count('\n', 0, match.start()) + 1 for match in comparison.finditer(text)]
    for case in re.finditer(rf'case\s+"?\$LAB_{slot.upper()}"?\s+in(.*?)esac', text, re.S):
        for arm in re.finditer(r'^\s*([a-z][a-z0-9_-]*)\)', case.group(1), re.M):
            if arm.group(1) != 'none':
                lines.append(text.count('\n', 0, case.start()) + 1)
    return lines


for slot in SLOTS:
    assert violations(f"infra.{slot}.provider == 'new-provider'", slot)
    assert violations(f"infra.get('{slot}', {{}}).get('provider') == 'new-provider'", slot)
    assert violations(f'[ "$LAB_{slot.upper()}" = "new-provider" ]', slot)
    assert violations(f'case "$LAB_{slot.upper()}" in\n new-provider) ;;\nesac', slot)
    assert not violations(f"infra.{slot}.provider != 'none'", slot)
    assert not violations(f"infra.{slot}.provider == selected", slot)
    paths = [*ROOT.joinpath('ansible').rglob('*.yml'),
             *ROOT.joinpath('ansible').rglob('*.py'), ROOT / 'rundeck/bootstrap-rundeck.sh']
    failures = []
    for path in paths:
        relative = path.relative_to(ROOT)
        if str(relative).startswith(f'ansible/tasks/providers/{slot}/'):
            continue
        if any(str(relative).startswith(f'ansible/roles/{role}/') for role in BACKEND_ROLES.get(slot, ())):
            continue
        for line in violations(path.read_text(), slot):
            failures.append(f'{relative}:{line}: literal {slot} provider comparison')
    assert not failures, '\n'.join(failures)
assert violations("database_app_target.provider == 'postgresql'", 'database')
assert violations("_x_database_backend.provider | default('') == 'mariadb'", 'database')
assert violations("drill_database_engine in ['mysql', 'redis']", 'database')
assert not violations("_x_redis_backend.provider | default('') == 'redis'", 'database')
engines = providers('database')
assert {path.name for path in engines} >= {'postgresql', 'mysql', 'mariadb'}, engines
assert '_mysql-compatible' not in {path.name for path in engines}
for engine in engines:
    missing = [name for name in DATABASE_OPERATIONS if not (engine / name).is_file()]
    assert not missing, f'{engine.relative_to(ROOT)} lacks {missing}'
print('provider-seams: migrated slots have generic dispatch')
