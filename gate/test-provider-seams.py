#!/usr/bin/env python3
"""Guard migrated slots against provider-name comparisons outside their own files.

Guards against: shared dispatch requiring edits when another provider folder is added.
"""
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[1]
SLOTS = ('dns', 'firewall', 'reverse_proxy', 'notifications', 'monitoring', 'sso')  # Extend as each slot's seam merges.


def violations(text, slot):
    # Cover Jinja dotted/get forms, Python aliases, and shell intake variables/case arms.
    reference = rf'''(?:\b[\w.]*{slot}\.provider\b|\b[\w.]+\.get\(["']{slot}["'][^\n]*?get\(["']provider["'][^\n]*?\)|\b(?:_cw_{slot}|{slot}_provider|estate_provider|LAB_{slot.upper()})\b)'''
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
        for line in violations(path.read_text(), slot):
            failures.append(f'{relative}:{line}: literal {slot} provider comparison')
    assert not failures, '\n'.join(failures)
print('provider-seams: migrated slots have generic dispatch')
