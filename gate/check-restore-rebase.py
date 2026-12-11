#!/usr/bin/env python3
"""Reject redundant Restore App path hooks and conflicting declarations."""
from pathlib import Path
import yaml

ROOT = Path(__file__).resolve().parents[1]


def check(root):
    errors = []
    aliases = yaml.safe_load((root / 'gate/structure.yml').read_text())['role_aliases']
    for hook in (root / 'ansible/roles').glob('*/tasks/restore-config.yml'):
        tasks = yaml.safe_load(hook.read_text())
        if (isinstance(tasks, list) and len(tasks) == 1
                and str(tasks[0].get('ansible.builtin.include_tasks',
                                     tasks[0].get('include_tasks', ''))).endswith('rebase-target-path.yml')):
            errors.append(f'{hook.relative_to(root)}: declare recovery.rebase in app defaults')
    for file in (root / 'ansible/vars/app-defaults').glob('*.yml'):
        app = file.stem
        defaults = yaml.safe_load(file.read_text()).get(app.replace('-', '_') + '_defaults', {})
        hook = root / 'ansible/roles' / (aliases.get(app) or app) / 'tasks/restore-config.yml'
        if 'rebase' in defaults.get('recovery', {}) and hook.exists():
            errors.append(f'{app}: recovery.rebase conflicts with {hook.relative_to(root)}')
    return errors


if __name__ == '__main__':
    errors = check(ROOT)
    print('\n'.join(errors) if errors else 'check-restore-rebase: no redundant or conflicting hooks')
    raise SystemExit(bool(errors))
