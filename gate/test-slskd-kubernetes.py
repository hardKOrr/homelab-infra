#!/usr/bin/env python3
"""Check slskd's Docker-default and Kubernetes hosting contract."""

from pathlib import Path
import json

import jinja2
import yaml

import sys
sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents
                            if (p / "repo_root.py").is_file())))  # noqa: E402
from repo_root import ROOT as REPO  # noqa: E402
ROLE = "ansible/roles/slskd"


def read_yaml(path):
    return yaml.safe_load((REPO / path).read_text())


def includes(tasks, target):
    return any(target in str(task.get("ansible.builtin.include_tasks", "")) for task in tasks)


def render_manifest():
    env = jinja2.Environment(extensions=["jinja2.ext.do"], keep_trailing_newline=True)
    env.filters["to_json"] = json.dumps
    env.filters["regex_replace"] = lambda v, a, b: __import__("re").sub(a, b, str(v))
    env.filters["hash"] = lambda v, _algo: __import__("hashlib").sha256(str(v).encode()).hexdigest()
    template = env.from_string((REPO / ROLE / "templates/manifest.yaml.j2").read_text())
    text = template.render(
        instance="slskd",
        app_config={"app": {"image": "example/slskd:1", "port": 5030, "container_port": 5030,
                            "listen_port": 50300, "puid": 1313, "pgid": 1313, "storage": 2,
                            "shared_dirs": ["/mnt/media/music"]}},
        homelabinfra_config={"timezone": "UTC"},
        _slskd_api_key="k" * 32, _slskd_web_password="w", _slskd_soulseek_username="u",
        _slskd_soulseek_password="p", slskd_fqdn="slskd.example.test",
        k8s_media_volumes=[{"name": "share-0", "nfs": {"server": "192.0.2.5", "path": "/export/media/downloads/complete", "readOnly": False}}],
        k8s_media_volume_mounts=[{"name": "share-0", "mountPath": "/downloads/complete", "readOnly": False}],
    )
    return [d for d in yaml.safe_load_all(text) if d]


def main():
    resolve = read_yaml(f"{ROLE}/tasks/resolve-kubernetes-media.yml")
    order = [str(t.get("ansible.builtin.include_tasks", "")) + str(t.get("ansible.builtin.file", ""))
             for t in resolve]
    safe = next(i for i, t in enumerate(resolve) if "safe absolute" in t["name"])
    guard = resolve[safe]["ansible.builtin.assert"]["that"]
    pattern = next(g for g in guard if "search('/(" in g).split("search('")[1].rsplit("')", 1)[0]
    import re
    for bad in ("/mnt/media/../../etc", "/mnt/media/./x", "/mnt/media/.."):
        assert re.search(pattern, bad), bad
    assert not re.search(pattern, "/mnt/media/down.loads/a..b")
    nfs = next(i for i, x in enumerate(order) if "resolve-media-nfs.yml" in x)
    made = next(i for i, x in enumerate(order) if "directory" in x)
    assert safe < nfs < made, "NFS validation must precede directory creation"
    print('slskd-kubernetes behavior checks passed')


if __name__ == '__main__':
    main()
