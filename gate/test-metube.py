#!/usr/bin/env python3
"""Check MeTube's storage resolution, rendered Compose project and channel sync.

Guards against: a Deploy that proceeds with no media_storage path, a PO token provider that
publishes a port or that MeTube is not pointed at, a sync that downloads a video again or
refreshes the media server when nothing was downloaded, and a sync that skips the refresh
when something was.
"""

import http.server
import json
import os
import stat
import subprocess
import tempfile
import threading
from pathlib import Path

import yaml

repo = Path(__file__).resolve().parents[1]
ansible = Path.home() / ".venvs/homelab-ansible/bin/ansible-playbook"
role = repo / "ansible/roles/metube"
defaults = yaml.safe_load((repo / "ansible/vars/app-defaults/metube.yml").read_text())["metube_defaults"]
STORAGE = {"library": "/mnt/media", "mounts": [{"host": "/srv/media", "path": "/mnt/media"}],
           "owner": {"uid": 1313, "gid": 1313}}


def play(tasks, extra, tmp):
    playbook = tmp / "play.yml"
    playbook.write_text(yaml.safe_dump([{"hosts": "localhost", "gather_facts": False, "tasks": tasks}]))
    return subprocess.run(
        [str(ansible), "-i", "localhost,", "-c", "local", str(playbook), "-e", json.dumps(extra)],
        cwd=repo / "ansible", text=True, capture_output=True, check=False,
        env=os.environ | {"ANSIBLE_NOCOLOR": "1", "ANSIBLE_CONFIG": str(repo / "ansible/ansible.cfg")})


def config(**app):
    cfg = json.loads(json.dumps(defaults))
    cfg["app"]["config_path"] = "/opt/metube/data"
    cfg["app"].update(app)
    cfg["media_storage"] = STORAGE
    return cfg


def resolve(app_config, tmp):
    return play([{"ansible.builtin.include_tasks": str(role / "tasks/resolve.yml")},
                 {"ansible.builtin.debug": {"var": "_metube_download_path"}}],
                {"instance": "metube", "app_config": app_config}, tmp)


class Server(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        self.server.calls.append((self.path, json.loads(body or b"{}"), self.headers.get("X-Emby-Token")))
        data = json.dumps({"AccessToken": "tok"}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def run_sync(tmp, files, server_url):
    """Run channel-sync.py with a fake `docker` that prints `files` for a new download."""
    bin_dir = tmp / "bin"
    bin_dir.mkdir(exist_ok=True)
    archive = tmp / "archive"
    docker = bin_dir / "docker"
    docker.write_text(
        "#!/bin/sh\n"
        f'echo "$@" >> {tmp}/docker.args\n'
        f'if [ -s {archive} ]; then exit 0; fi\n'
        f'echo seen > {archive}\n'
        + "".join(f"echo {f}\n" for f in files))
    docker.chmod(docker.stat().st_mode | stat.S_IEXEC)
    settings = tmp / "settings.json"
    settings.write_text(json.dumps({
        "project_dir": "/opt/metube", "service": "sync", "channels": ["https://example.test/@c/videos"],
        "max_videos": 5, "ytdl_args": [], "archive": "/data/yt-dlp-archive.txt", "pot_url": "http://pot:4416",
        "media_server": {"instance": "jellyfin", "kind": "jellyfin", "url": server_url, "path": "/mnt/media/metube",
                         "username": "u", "password": "p", "token": ""}}))
    return subprocess.run(["python3", str(role / "files/channel-sync.py"), str(settings)], text=True,
                          capture_output=True, env=os.environ | {"PATH": f"{bin_dir}:{os.environ['PATH']}"})


def main():
    with tempfile.TemporaryDirectory() as raw:
        tmp = Path(raw)

        ok = resolve(config(), tmp)
        assert ok.returncode == 0 and "/mnt/media/metube" in ok.stdout, ok.stdout + ok.stderr
        bare = config()
        del bare["media_storage"]
        bad = resolve(bare, tmp)
        assert bad.returncode != 0 and "media_storage.mounts" in bad.stdout + bad.stderr, bad.stdout
        outside = resolve(config(download_path="/elsewhere/metube"), tmp)
        assert outside.returncode != 0 and "not inside any media_storage mount" in outside.stdout + outside.stderr

        out = tmp / "compose.yml"
        rendered = play([{"ansible.builtin.template": {"src": str(role / "templates/docker-compose.yml.j2"),
                                                       "dest": str(out)}}],
                        {"instance": "metube", "app_config": config(), "homelabinfra_config": {},
                         "_metube_uid": 1313, "_metube_gid": 1313, "_metube_download_path": "/mnt/media/metube",
                         "_metube_ytdl_options": {"extractor_args": {"youtubepot-bgutilhttp": {
                             "base_url": ["http://pot:4416"]}}}}, tmp)
        assert rendered.returncode == 0, rendered.stdout + rendered.stderr
        services = yaml.safe_load(out.read_text())["services"]
        assert "ports" not in services["pot"] and services["pot"]["expose"] == ["4416"]
        env = services["metube"]["environment"]
        assert "PUID=1313" in env and any("http://pot:4416" in e for e in env if e.startswith("YTDL_OPTIONS="))
        assert "/mnt/media/metube:/downloads" in services["metube"]["volumes"]
        assert services["sync"]["profiles"] == ["sync"] and services["sync"]["user"] == "1313:1313"

        httpd = http.server.HTTPServer(("127.0.0.1", 0), Server)
        httpd.calls = []
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{httpd.server_port}"
        first = run_sync(tmp, ["/downloads/c/video.mkv"], url)
        assert first.returncode == 0 and "downloaded 1 new" in first.stdout, first.stdout + first.stderr
        refresh = [c for c in httpd.calls if c[0] == "/Library/Media/Updated"]
        assert len(refresh) == 1 and refresh[0][1]["Updates"][0]["Path"] == "/mnt/media/metube"
        assert refresh[0][2] == "tok"
        args = (tmp / "docker.args").read_text()
        assert "--download-archive /data/yt-dlp-archive.txt" in args and "youtubepot-bgutilhttp:base_url=http://pot:4416" in args
        second = run_sync(tmp, ["/downloads/c/video.mkv"], url)
        assert second.returncode == 0 and "downloaded 0 new" in second.stdout, second.stdout + second.stderr
        assert len([c for c in httpd.calls if c[0] == "/Library/Media/Updated"]) == 1, "refreshed with nothing new"
        httpd.shutdown()
    print("metube: ok")


if __name__ == "__main__":
    main()
