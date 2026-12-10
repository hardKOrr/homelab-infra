#!/usr/bin/env python3
"""Check shipped image defaults and literal role-template images, never lab config."""
import re
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]


def pinned(image):
    tag = str(image).rsplit('/', 1)[-1].partition(':')[2].split('@', 1)[0]
    return bool(re.search(r'[0-9]', tag))


def values(data):
    if isinstance(data, dict):
        for key, value in data.items():
            if key == 'image' or key.endswith('_image') or key == 'image_tag':
                yield key, value
            else:
                yield from values(value)
    elif isinstance(data, list):
        for value in data:
            yield from values(value)


def check_defaults(path):
    data = yaml.safe_load(path.read_text())
    findings = []
    for key, image in values(data):
        if key == 'image_tag':
            valid = bool(re.search(r'[0-9]', str(image or '')))
        elif path.name == 'pbs-client.yml' and image == 'localhost/homelab-pbs-client:{suite}-{version}':
            # This Python-format tag is resolved from every suite's pinned client version.
            suites = data['pbs_client_defaults']['suites']
            valid = bool(suites) and all(pinned(image.format(suite=suite, **entry))
                                         for suite, entry in suites.items())
        else:
            valid = pinned(image)
        if not valid:
            findings.append(f'{path}: {key}: {image!r} needs a tag containing a version number')
    return findings


def check_template(path):
    findings = []
    for line, text in enumerate(path.read_text().splitlines(), 1):
        match = re.match(r'\s*image:\s*[\"\']?([^\"\'\s]+)', text)
        if match and '{{' not in text and '{%' not in text and not pinned(match[1]):
            findings.append(f'{path}:{line}: image {match[1]!r} needs a version-number tag')
    return findings


def main():
    paths = sorted((ROOT / 'ansible/vars/app-defaults').glob('*.yml'))
    paths += [ROOT / 'ansible/vars/homelabinfra-defaults.yml', ROOT / 'ansible/vars/pbs-client.yml']
    findings = [finding for path in paths for finding in check_defaults(path)]
    findings += [finding for path in sorted((ROOT / 'ansible/roles').glob('*/templates/**/*.j2'))
                 for finding in check_template(path)]
    if findings:
        print('\n'.join(findings), file=sys.stderr)
        return 1
    print('check-image-pins: shipped defaults and role templates pinned')
    return 0


if __name__ == '__main__':
    sys.exit(main())
