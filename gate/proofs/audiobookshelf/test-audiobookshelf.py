#!/usr/bin/env python3
"""Render Audiobookshelf isolation and exercise setup decisions with real task expressions."""
from pathlib import Path
import sys
import yaml
from ansible.parsing.dataloader import DataLoader
from ansible.template import Templar
sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents if (p / 'repo_root.py').is_file())))
from repo_root import ROOT

role = ROOT / 'ansible/roles/audiobookshelf'
def load(name):
    return yaml.safe_load((role / 'tasks' / name).read_text())
def render(value, variables):
    return Templar(loader=DataLoader(), variables=variables).template(value)
config = yaml.safe_load((ROOT / 'ansible/vars/app-defaults/audiobookshelf.yml').read_text())['audiobookshelf_defaults']
config['app']['data_path'] = '/opt/books/data'
compose = yaml.safe_load(render((role / 'templates/docker-compose.yml.j2').read_text(), dict(instance='books', app_config=config, homelabinfra_config={}, _audiobookshelf_audiobooks_path='/mnt/library/audiobooks')))
service = compose['services']['books']
assert service['volumes'] == ['/opt/books/data/config:/config', '/opt/books/data/metadata:/metadata', '/mnt/library/audiobooks:/audiobooks:ro']
assert service['user'] == '1313:1313'
steps = load('initialize.yml')
init = next(t for t in steps if t.get('ansible.builtin.uri', {}).get('url', '').endswith('/init'))
create = steps[-1]
match = next(t['ansible.builtin.set_fact']['_abs_matching_libraries'] for t in steps if '_abs_matching_libraries' in t.get('ansible.builtin.set_fact', {}))
for libraries, expected in [([], True), ([{'folders': [{'fullPath': '/other'}]}], True), ([{'folders': [{'fullPath': '/audiobooks'}]}], False)]:
    found = render(match, {'_abs_libraries': {'json': {'libraries': libraries}}})
    assert render('{{ ' + create['when'] + ' }}', {'_abs_matching_libraries': found}) == expected
for initialized in (True, False):
    assert render('{{ ' + init['when'] + ' }}', {'_abs_status': {'json': {'isInit': initialized}}}) == (not initialized)
assert create['ansible.builtin.uri']['body']['mediaType'] == 'book'
assert '_abs_login.json.user.accessToken' in create['ansible.builtin.uri']['headers']['Authorization']
backup = next(t['vars'] for t in load('backup.yml') if 'pbs_client_archives' in t.get('vars', {}))
assert backup['pbs_client_archives'] == [{'name': 'data.pxar', 'path': '{{ app_config.app.data_path }}'}]
restore = load('restore.yml')[-1]['vars']
assert restore['recovery_swap_archives'] == ['data.pxar']
assert len(restore['recovery_swap_paths']) == 1
print('Audiobookshelf runtime isolation, initialization, library reuse and recovery inputs PASS')
