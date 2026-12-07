#!/usr/bin/env python3
"""Run SABnzbd's init-container config script against existing INI files: it replaces or adds the managed API key in [misc] and keeps a same-named key elsewhere.

The static assertions are in gate/proofs/sabnzbd/test-sabnzbd-kubernetes-config.py.

Guards against: the init-container script overwriting existing INI settings on a repeat run.
"""

from pathlib import Path
import subprocess
import tempfile

import jinja2
import yaml

import sys
sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents
                            if (p / "repo_root.py").is_file())))  # noqa: E402
from repo_root import ROOT as REPO  # noqa: E402
ROLE = "ansible/roles/sabnzbd"


def read_yaml(path):
    return yaml.safe_load((REPO / path).read_text())


def includes(tasks, target):
    return any(target in str(task.get("ansible.builtin.include_tasks", "")) for task in tasks)


def render_manifest():
    env = jinja2.Environment(extensions=["jinja2.ext.do"], keep_trailing_newline=True)
    env.filters["to_json"] = lambda v: __import__("json").dumps(v)
    env.filters["quote"] = lambda v: __import__("shlex").quote(str(v))
    env.filters["hash"] = lambda v, _algo: __import__("hashlib").sha256(str(v).encode()).hexdigest()
    template = env.from_string((REPO / ROLE / "templates/manifest.yaml.j2").read_text())
    text = template.render(
        instance="sabnzbd",
        app_config={"app": {"image": "example/sabnzbd:1", "port": 8085, "container_port": 8080,
                            "puid": 1313, "pgid": 1313, "storage": 1}},
        homelabinfra_config={"timezone": "UTC"},
        _sab_api_key="k" * 32,
        _sab_k8s_whitelist=["sabnzbd.example.test", "sabnzbd"],
        _sab_incomplete_dir="/mnt/media/down loads/incomplete",
        _sab_complete_dir="/mnt/media/down loads/complete",
        sabnzbd_fqdn="sabnzbd.example.test",
        k8s_media_volumes=[{"name": "media-0", "nfs": {"server": "192.0.2.5", "path": "/export/media",
                                                       "readOnly": False}}],
        k8s_media_volume_mounts=[{"name": "media-0", "mountPath": "/mnt/media"}],
    )
    return [d for d in yaml.safe_load_all(text) if d]


def main():
    pod = next(d for d in render_manifest() if d["kind"] == "Deployment")["spec"]["template"]["spec"]
    # Exercise the init container's config edit: seed once, enforce the API key always, keep
    # the operator's settings, and report no change on a repeat.
    script = pod["initContainers"][0]["args"][0]
    key = "k" * 32
    with tempfile.TemporaryDirectory() as directory:
        run = script.replace("/config", directory)
        env = {"PUID": str(Path(directory).stat().st_uid), "PGID": str(Path(directory).stat().st_gid),
               "SAB_API_KEY": key, "PATH": "/usr/bin:/bin"}
        conf = Path(directory) / "sabnzbd.ini"

        def start():
            subprocess.run(["sh", "-c", run], check=True, env=env, capture_output=True)
            return conf.read_text()

        first = start()
        assert f"api_key = {key}" in first and "port = 8080" in first
        assert "host_whitelist = sabnzbd.example.test, sabnzbd" in first
        assert "download_dir = /mnt/media/down loads/incomplete" in first
        assert start() == first
        # A key regenerated in the UI is put back in place; other sections stay untouched.
        conf.write_text(first.replace(key, "other") + "[servers]\n[[news]]\napi_key = unrelated\n")
        again = start()
        assert again.count(f"api_key = {key}") == 1 and "api_key = other" not in again
        assert "[[news]]\napi_key = unrelated" in again
        # A file whose [misc] has no key gets one right after the header.
        conf.write_text("[misc]\nhost = 0.0.0.0\n[other]\nx = 1\n")
        assert start().startswith(f"[misc]\napi_key = {key}\nhost = 0.0.0.0\n")
        assert sorted(p.name for p in conf.parent.iterdir()) == ["sabnzbd.ini"]
    print('sabnzbd-kubernetes behavior checks passed')


if __name__ == '__main__':
    main()
