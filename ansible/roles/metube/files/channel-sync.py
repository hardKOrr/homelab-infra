#!/usr/bin/env python3
"""MeTube channel sync: download each listed channel's new videos, then refresh the library.

Usage: channel-sync.py <settings.json>

Runs the Compose project's `sync` service (yt-dlp with a download archive, so a video it
already holds is skipped) over the channels in the settings. When at least one video was
downloaded and a media server is named, it asks that server to refresh the media path:
Jellyfin and Emby through /Library/Media/Updated, Plex through the library section whose
folder holds the path. A failed refresh exits non-zero, so the systemd unit shows it.
"""
import json
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request

AUTH = ('MediaBrowser Client="homelab-infra", Device="metube", '
        'DeviceId="homelab-infra-metube", Version="1.0"')


def request(url, method="GET", body=None, headers=None):
    data = None if body is None else json.dumps(body).encode()
    hdrs = dict(headers or {})
    if data is not None:
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=hdrs)
    with urllib.request.urlopen(req, timeout=60) as resp:
        raw = resp.read()
    return json.loads(raw) if raw.strip().startswith((b"{", b"[")) else raw


def refresh_emby_family(server):
    login = request(
        server["url"] + "/Users/AuthenticateByName", "POST",
        {"Username": server["username"], "Pw": server["password"]},
        {"X-Emby-Authorization": AUTH})
    request(server["url"] + "/Library/Media/Updated", "POST",
            {"Updates": [{"Path": server["path"], "UpdateType": "Created"}]},
            {"X-Emby-Token": login["AccessToken"], "X-Emby-Authorization": AUTH})


def refresh_plex(server):
    headers = {"X-Plex-Token": server["token"], "Accept": "application/json"}
    sections = request(server["url"] + "/library/sections", headers=headers)
    path = server["path"].rstrip("/")
    for section in sections["MediaContainer"].get("Directory", []):
        for location in section.get("Location", []):
            root = location["path"].rstrip("/")
            if path == root or path.startswith(root + "/"):
                query = urllib.parse.urlencode({"path": path})
                request("%s/library/sections/%s/refresh?%s" % (server["url"], section["key"], query),
                        headers=headers)
                return
    raise RuntimeError("no Plex library holds %s" % path)


def refresh(server):
    if server["kind"] == "plex":
        refresh_plex(server)
    else:
        refresh_emby_family(server)


def main():
    with open(sys.argv[1]) as handle:
        cfg = json.load(handle)
    args = [
        "docker", "compose", "--project-directory", cfg["project_dir"],
        "run", "--rm", "-T", cfg["service"],
        "--quiet", "--no-warnings", "--no-progress", "--ignore-errors",
        "--download-archive", cfg["archive"],
        "--playlist-end", str(cfg["max_videos"]),
        "--extractor-args", "youtubepot-bgutilhttp:base_url=" + cfg["pot_url"],
        "-P", "/downloads", "-P", "temp:/temp",
        "-o", "%(channel,uploader|Unknown)s/%(title)s [%(id)s].%(ext)s",
        "--no-simulate", "--print", "after_move:filepath",
    ] + list(cfg.get("ytdl_args", [])) + list(cfg["channels"])
    result = subprocess.run(args, stdout=subprocess.PIPE, text=True)
    files = [line for line in result.stdout.splitlines() if line.strip()]
    print("channel sync: downloaded %d new video(s)" % len(files), flush=True)
    server = cfg.get("media_server") or {}
    if files and server:
        try:
            refresh(server)
            print("refreshed %s on %s" % (server["path"], server["instance"]), flush=True)
        except (urllib.error.URLError, RuntimeError, KeyError, ValueError) as err:
            print("library refresh on %s failed: %s" % (server["instance"], err), file=sys.stderr)
            return 1
    return result.returncode


if __name__ == "__main__":
    sys.exit(main())
