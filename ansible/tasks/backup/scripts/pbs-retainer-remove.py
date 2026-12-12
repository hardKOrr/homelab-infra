#!/usr/bin/env python3
"""Remove unused PBS image keepers before destroying an owned Docker guest.

Usage: pbs-retainer-remove.py [--help]. Other containers remain for Remove's guard.
The image-derived name and inert, never-started shape identify legacy keepers too.
"""
import argparse
import hashlib
import json
import subprocess


def is_retainer(container):
    config = container.get('Config', {})
    image = config.get('Image', '')
    expected = '/homelab-pbs-retain-' + hashlib.sha1(image.encode()).hexdigest()
    return bool(image and container.get('Name') == expected
                and config.get('Entrypoint') == ['/bin/true']
                and container.get('State', {}).get('Status') == 'created'
                and container.get('Mounts') == []
                and not container.get('HostConfig', {}).get('Binds')
                and not container.get('HostConfig', {}).get('Mounts'))


def clean(run=subprocess.run):
    def docker(*args):
        return run(['docker', *args], check=True, capture_output=True, text=True).stdout
    ids = docker('ps', '--all', '--filter', 'name=homelab-pbs-retain-', '--quiet').split()
    removed = 0
    for identifier in ids:
        container, = json.loads(docker('container', 'inspect', identifier))
        if is_retainer(container):
            # No force: a keeper started between inspect and removal must block removal.
            docker('container', 'rm', identifier)
            removed += 1
    return removed


if __name__ == '__main__':
    argparse.ArgumentParser(description=__doc__).parse_args()
    print(json.dumps({'removed': clean()}))
