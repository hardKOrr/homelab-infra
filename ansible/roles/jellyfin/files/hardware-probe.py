#!/usr/bin/env python3
"""Inside the Jellyfin guest: force H.264 playback and require hardware-encoded output.

verify-hardware.yml sends this file to the guest and runs it with --inside-guest
<instance> <source>, with the Jellyfin URL, config path, token and user in
JELLYFIN_PROBE_* variables. It requires a produced HLS segment plus a new
hardware-encoder log with nonzero frames. It creates then removes a uniquely named
temporary library, even on failure, leaving the source and existing libraries untouched,
and never prints tokens.
"""
import argparse
import json
import pathlib
import re
import os
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid


def request(path, token, body=None, method=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        os.environ.get('JELLYFIN_PROBE_URL', 'http://127.0.0.1:8096').rstrip('/') + '/' + path, data=data, method=method,
        headers={'Authorization': 'MediaBrowser Token="' + token + '"', 'Content-Type': 'application/json'})
    try:
        with urllib.request.urlopen(req, timeout=90) as response:
            raw = response.read()
            return json.loads(raw) if raw and 'json' in response.headers.get('Content-Type', '') else raw
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f'Jellyfin HTTP {exc.code} at {path.split(chr(63))[0]}') from None


def hardware_evidence(text):
    """Require actual frames as well as a hardware encoder, not just its command."""
    return (bool(re.search(r'(?:h264_vaapi|h264_qsv)', text))
            and bool(re.search(r'(?:frame=\s*[1-9]\d*|frame:\s*[1-9]\d*)', text))
            and not re.search(r'Conversion failed!|Error muxing|Error submitting|Task finished with error code: -', text))


def guest_probe(source):
    config = pathlib.Path(os.environ.get('JELLYFIN_PROBE_CONFIG', '/opt/jellyfin/config'))
    token = os.environ['JELLYFIN_PROBE_TOKEN']
    user = os.environ['JELLYFIN_PROBE_USER']
    probe = json.loads(subprocess.check_output([
        'docker', 'exec', 'jellyfin', '/usr/lib/jellyfin-ffmpeg/ffprobe', '-v', 'error',
        '-show_entries', 'stream=codec_type,codec_name', '-of', 'json', source]))
    if not any(s.get('codec_type') == 'video' and s.get('codec_name') == 'h264' for s in probe['streams']):
        raise RuntimeError('Source must contain H.264 video')
    name = 'lab-h264-' + uuid.uuid4().hex
    play = uuid.uuid4().hex
    bitrate = 300000 + int(play[:6], 16) % 10000
    logs = config / 'log'
    before = set(logs.glob('FFmpeg.Transcode*'))
    created = False
    try:
        request('Library/VirtualFolders?' + urllib.parse.urlencode({
            'name': name, 'collectionType': 'movies', 'refreshLibrary': 'true'}), token,
            {'LibraryOptions': {'PathInfos': [{'Path': str(pathlib.PurePosixPath(source).parent)}],
                                'EnableRealtimeMonitor': False, 'EnableAutomaticSeriesGrouping': False}}, 'POST')
        created = True
        deadline = time.monotonic() + 120
        item = None
        while time.monotonic() < deadline:
            items = request('Items?' + urllib.parse.urlencode({
                'Recursive': 'true', 'IncludeItemTypes': 'Movie', 'Fields': 'Path', 'UserId': user}), token)
            item = next((x for x in items['Items'] if x.get('Path') == source), None)
            if item:
                break
            time.sleep(2)
        if item is None:
            raise RuntimeError('Source was not indexed within 120 seconds')
        params = {'MediaSourceId': item['Id'], 'UserId': user, 'DeviceId': name, 'PlaySessionId': play,
                  'VideoCodec': 'h264', 'AudioCodec': 'aac', 'VideoBitrate': bitrate,
                  'AudioBitrate': 64000, 'MaxWidth': 640, 'MaxHeight': 360,
                  'TranscodingMaxAudioChannels': 2, 'SegmentContainer': 'mp4',
                  'MinSegments': 1, 'BreakOnNonKeyFrames': 'true', 'EnableAutoStreamCopy': 'false',
                  'AllowVideoStreamCopy': 'false', 'AllowAudioStreamCopy': 'false'}
        base = 'Videos/' + item['Id'] + '/'
        playlist = request(base + 'master.m3u8?' + urllib.parse.urlencode(params), token).decode()
        variant = next(x for x in playlist.splitlines() if x and not x.startswith('#'))
        # Resolve relative HLS URLs, retaining the session's authentication header.
        def child(parent, value):
            origin = os.environ.get('JELLYFIN_PROBE_URL', 'http://127.0.0.1:8096').rstrip('/')
            result = urllib.parse.urljoin(origin + '/' + parent, value)
            parsed = urllib.parse.urlsplit(result)
            if (parsed.scheme, parsed.netloc) != (urllib.parse.urlsplit(origin).scheme, urllib.parse.urlsplit(origin).netloc):
                raise RuntimeError('Unexpected HLS origin')
            return parsed.path.lstrip('/') + ('?' + parsed.query if parsed.query else '')
        variant_path = child(base + 'master.m3u8', variant)
        segments = request(variant_path, token).decode()
        segment = next(x for x in segments.splitlines() if x and not x.startswith('#'))
        output = request(child(variant_path, segment), token)
        if len(output) < 188:
            raise RuntimeError('No media segment')
        init = re.search(r'#EXT-X-MAP:URI="([^"]+)"', segments)
        initialization = request(child(variant_path, init.group(1)), token) if init else b''
        decoded = subprocess.run([
            'docker', 'exec', '-i', 'jellyfin', '/usr/lib/jellyfin-ffmpeg/ffmpeg',
            '-v', 'error', '-i', 'pipe:0', '-map', '0:v:0', '-frames:v', '1', '-f', 'framehash', '-'],
            input=initialization + output, capture_output=True, timeout=30)
        if decoded.returncode or not any(line and not line.startswith(b'#') for line in decoded.stdout.splitlines()):
            raise RuntimeError('Returned segment did not decode to a video frame')
        request('Videos/ActiveEncodings?' + urllib.parse.urlencode({'DeviceId': name, 'PlaySessionId': play}), token, method='DELETE')
        for _ in range(10):
            evidence = [p for p in set(logs.glob('FFmpeg.Transcode*')) - before
                        if json.loads(p.read_text(errors='replace').splitlines()[0]).get('Id') == item['Id']
                        and f'-b:v {bitrate}' in p.read_text(errors='replace')
                        and hardware_evidence(p.read_text(errors='replace'))]
            if evidence:
                print('RESULT H264 hardware transcode PASS; source=h264; encoder=VA-API/QSV; output segment bytes=' + str(len(output)))
                for p in evidence:
                    print('EVIDENCE ' + p.name + ' hardware encoder and nonzero frames; no conversion failure')
                return
            time.sleep(1)
        raise RuntimeError('No new session log proves hardware encoding and produced frames')
    finally:
        try:
            request('Videos/ActiveEncodings?' + urllib.parse.urlencode({'DeviceId': name, 'PlaySessionId': play}), token, method='DELETE')
        finally:
            if created:
                request('Library/VirtualFolders?' + urllib.parse.urlencode({'name': name, 'refreshLibrary': 'false'}), token, method='DELETE')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--inside-guest', action='store_true', required=True)
    parser.add_argument('guest')
    parser.add_argument('source')
    args = parser.parse_args()
    try:
        guest_probe(args.source)
    except Exception as exc:
        # Never expose a request URL or a traceback containing authentication.
        print('FAIL H264 probe: ' + (str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__), file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
