#!/usr/bin/env python3
"""Prove shipped image pins, config overrides and Action SHA enforcement."""
import importlib.util
from pathlib import Path
import sys
import tempfile
import unittest

import yaml
from ansible.parsing.dataloader import DataLoader
from ansible.template import Templar
from ansible.plugins.loader import init_plugin_loader

init_plugin_loader()

sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents
                          if (p / 'repo_root.py').is_file())))
from repo_root import ROOT


def module(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / f'gate/{name}.py')
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result


pins = module('check-image-pins')
workflow = module('check-workflow-policy')


class Pins(unittest.TestCase):
    def test_invalid_defaults_and_templates(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'defaults.yml'
            for image in ('repo/image', 'localhost:5000/image', 'repo/image:latest',
                          'repo/image:release', 'repo/image:stable', 'repo/image:main',
                          'repo/image:nightly'):
                for key in ('image', 'chrome_image', 'base_image'):
                    path.write_text(yaml.safe_dump({'app': {key: image}}))
                    findings = pins.check_defaults(path)
                    self.assertIn(str(path), findings[0])
                    self.assertIn(image, findings[0])
                path.write_text(f'  image: "{image}"\n')
                self.assertIn(image, pins.check_template(path)[0])
            for tag in ('', 'release'):
                path.write_text(yaml.safe_dump({'app': {'image_tag': tag}}))
                self.assertIn(str(path), pins.check_defaults(path)[0])
            for image in ('postgres:16', 'redis:7-alpine', 'mysql:8.4',
                          'localhost:5000/app:1.2.3'):
                self.assertTrue(pins.pinned(image))
            path.write_text('image: {{ app_config.app.image }}\n')
            self.assertEqual(pins.check_template(path), [])

    def test_scan_scope_excludes_lab_config_and_examples(self):
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for folder in ('ansible/vars/app-defaults', 'ansible/roles/sample/templates',
                           'config', 'config.example'):
                (root / folder).mkdir(parents=True)
            for name in ('homelabinfra-defaults.yml', 'pbs-client.yml'):
                (root / 'ansible/vars' / name).write_text('image: sample:1.0\n')
            (root / 'config/app.yml').write_text('image: sample:latest\n')
            (root / 'config.example/app.yml').write_text('image: sample:latest\n')
            with patch.object(pins, 'ROOT', root):
                self.assertEqual(pins.main(), 0)
                bad = root / 'ansible/roles/sample/templates/compose.yml.j2'
                bad.write_text('image: sample:latest\n')
                self.assertEqual(pins.main(), 1)

    def test_workflow_references(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'workflow.yml'
            for key in ('uses', '"uses"'):
                for ref in ('actions/checkout@v4', 'actions/checkout@abc', './local'):
                    path.write_text(f'permissions: {{}}\njobs:\n  build:\n    {key}: {ref}\n')
                    self.assertIn('workflow.yml:4:', workflow.check_workflow(path)[0])
            path.write_text('permissions: {}\njobs:\n  build:\n    uses: actions/checkout@' + 'a'*40 + ' # v4.3.1\n')
            self.assertEqual(workflow.check_workflow(path), [])
            path.write_text(path.read_text().replace(' # v4.3.1', ''))
            self.assertIn('release-tag comment', workflow.check_workflow(path)[0])

    def test_configured_images_render_as_written(self):
        for app, templates, keys in (
            ('forgejo-runner', ('docker-compose.yml.j2', 'manifest.yaml.j2'), ('dind_image',)),
            ('plane', ('docker-compose.yml.j2', 'manifest.yaml.j2', 'migrator-job.yaml.j2'),
             ('busybox_image', 'rabbitmq_image', 'silo_image')),
        ):
            config = yaml.safe_load((ROOT / f'ansible/vars/app-defaults/{app}.yml').read_text())[app.replace('-', '_') + '_defaults']
            config['app'].update(forgejo_url='https://forgejo.example.test', runner_name='test')
            config['app'].update({key: f'registry.example/{key}:latest' for key in keys})
            variables = dict(app_config=config, instance='test', ansible_managed='managed',
                             labels='', plane_fqdn='plane.example.test', plane_env_file='/tmp/env',
                             forgejo_runner_env_file='/tmp/env', forgejo_runner_entrypoint='/tmp/start',
                             forgejo_runner_labels=[], forgejo_runner_secret_name='runner',
                             forgejo_runner_config_path='/tmp/config',
                             _forgejo_runner_registration_fingerprint='test')
            for template in templates:
                source = (ROOT / f'ansible/roles/{app}/templates/{template}').read_text()
                loader = DataLoader()
                loader.set_basedir(str(ROOT / f'ansible/roles/{app}/files'))
                rendered = Templar(loader=loader, variables=variables).template(source)
                for key in keys:
                    if f'app_config.app.{key}' in source:
                        self.assertIn(config['app'][key], rendered, template)
                self.assertNotIn('{{', rendered, template)

    def test_authentik_empty_override(self):
        tasks = yaml.safe_load((ROOT / 'ansible/roles/authentik/tasks/main/install.yml').read_text())
        lookup = next(t for t in tasks if t.get('name') == 'Get latest Authentik release')
        select = next(t for t in tasks if t.get('name') == 'Select the image tag')
        for tag, expected in (('', '2026.11.0'), ('2026.10.1', '2026.10.1')):
            templar = Templar(loader=DataLoader(), variables={
                'app_config': {'app': {'image_tag': tag}},
                '_authentik_release': {'json': {'tag_name': 'version/2026.11.0'}} if not tag else {'skipped': True},
            })
            self.assertEqual(templar.template('{{ ' + lookup['when'] + ' }}'), not bool(tag))
            self.assertEqual(templar.template(select['ansible.builtin.set_fact']['_authentik_tag']), expected)


if __name__ == '__main__':
    unittest.main()
