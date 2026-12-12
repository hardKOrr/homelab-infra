#!/usr/bin/env python3
"""Prevent the seven Kubernetes adapters from copying their shared credential step (#1185)."""

import unittest

import yaml

from repo_root import ROOT

STEPS = {
    'odoo': 'prepare.yml',
    'plane': 'credentials.yml',
    'searxng': 'secrets.yml',
    'mautic': 'credentials.yml',
    'n8n': 'credentials.yml',
    'immich': 'credentials.yml',
    'open-webui': 'credentials.yml',
}


def windows(source, size=8):
    """Ignore blank/comment/document-marker lines and indentation when comparing runs."""
    lines = [line.strip() for line in source.splitlines()
             if line.strip() and not line.lstrip().startswith('#') and line.strip() != '---']
    return {tuple(lines[i:i + size]) for i in range(len(lines) - size + 1)}


class CredentialStepTests(unittest.TestCase):
    def test_no_kubernetes_copies(self):
        for role, step in STEPS.items():
            with self.subTest(role=role):
                tasks = ROOT / 'ansible/roles' / role / 'tasks'
                shared = windows((tasks / step).read_text())
                self.assertTrue(shared, f'{role}: credential step must contain at least eight lines')
                self.assertFalse(shared & windows((tasks / 'kubernetes.yml').read_text()),
                                 f'{role}: Kubernetes repeats eight credential lines; include {step}')

    def test_both_paths_include_the_step(self):
        for role, step in STEPS.items():
            callers = ['main.yml' if role != 'plane' else 'prepare.yml', 'kubernetes.yml']
            if role in ('searxng', 'mautic'):
                callers = ['kubernetes.yml']
            for caller in callers:
                with self.subTest(role=role, caller=caller):
                    tasks = yaml.safe_load((ROOT / 'ansible/roles' / role / 'tasks' / caller).read_text())
                    includes = [task for task in tasks if task.get('ansible.builtin.include_tasks') == step]
                    self.assertEqual(len(includes), 1)
                    if (role, caller) == ('odoo', 'kubernetes.yml'):
                        self.assertEqual(includes[0]['when'],
                                         'not (odoo_credentials_prepared | default(false) | bool)')
                    else:
                        self.assertNotIn('when', includes[0])

    def test_eight_line_boundary(self):
        seven = '\n'.join(f'line {i}' for i in range(7))
        self.assertFalse(windows(seven))
        eight = seven + '\nline 7'
        self.assertTrue(windows(eight) & windows('prefix\n' + eight + '\nsuffix'))
        decorated = '\n# comment\n\n'.join('  ' + line for line in eight.splitlines())
        self.assertEqual(windows(eight), windows('---\n' + decorated))
        self.assertFalse(windows(eight) & windows(eight.replace('line 4', 'different')))


if __name__ == '__main__':
    unittest.main()
