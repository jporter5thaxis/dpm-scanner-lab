"""Pass/fail check of a Jetson scanner station. Standard library only.

    python3 scripts/check-station.py            # full check
    python3 scripts/check-station.py --no-capture-test

Verifies what the IoTiView page depends on: camera frames, a responsive
scanner in station mode, the calibrated source and symbology, Chromium's
private-network preflight, the stall watchdog, and a short real capture.
The capture test starts capture only if it is stopped, and stops it again.
Exit status is 1 if any check fails.
"""
import argparse
import http.client
import http.cookiejar
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

ROOT = Path(__file__).resolve().parent.parent
ORIGINS = ('https://api.iotiview.io', 'https://uat.iotiview.io', 'https://dev.iotiview.io', 'https://dev1.iotiview.io')
parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
parser.add_argument('--scanner-url', default='http://127.0.0.1:8095')
parser.add_argument('--camera-url', default='http://127.0.0.1:8096')
parser.add_argument('--unit', default='dpm-scanner-lab.service', help='scanner user unit to inspect')
parser.add_argument('--no-capture-test', action='store_true', help='do not start capture')
args = parser.parse_args()
opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
failures = 0


def report(level, message):
    global failures
    failures += level == 'FAIL'
    print(f'  {level:4}  {message}', flush=True)


def call(url, body=None, method=None, timeout=5):
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(url, data=data, method=method or ('POST' if data else 'GET'),
                                     headers={'Content-Type': 'application/json'})
    with opener.open(request, timeout=timeout) as response:
        return json.load(response)


def token():
    value = os.environ.get('DPM_TOKEN', '')
    environment = ROOT/'data'/'service.env'
    if not value and environment.is_file():
        for line in environment.read_text().splitlines():
            if line.startswith('DPM_TOKEN='):
                value = line.split('=', 1)[1].strip()
    return value


def scanner(path, **kwargs):
    try:
        return call(args.scanner_url+path, **kwargs)
    except urllib.error.HTTPError as error:
        if error.code != 401 or not token():
            raise
        call(args.scanner_url+'/api/login', {'token': token()})
        return call(args.scanner_url+path, **kwargs)


def command(*arguments):
    try:
        return subprocess.run(arguments, capture_output=True, text=True, timeout=10).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return None


def camera_frames():
    status = call(args.camera_url+'/status', timeout=3)
    fresh = status.get('available') and status.get('frames_received', 0) > 0 and (status.get('frame_age_ms') or 9999) < 2000
    return fresh, status


print('Camera producer')
state = command('systemctl', 'is-active', 'csi-webcam.service')
if state is not None:
    report('ok' if state == 'active' else 'FAIL', f'csi-webcam.service is {state or "not installed"}')
try:
    fresh, status = camera_frames()
    if fresh:
        report('ok', f"IMX219 delivering frames at {status.get('measured_fps')} fps "
                     f"(exposure compensation {status.get('controls', {}).get('exposure_compensation')})")
    else:
        report('FAIL', f"camera service answers but has no fresh frames: {status.get('error') or 'no frames received'}")
except (OSError, ValueError) as error:
    report('FAIL', f'camera service on {args.camera_url} is not answering ({error})')

print('Scanner service')
health = None
try:
    health = scanner('/api/health')
    report('ok', f"scanner answering, commit {health.get('commit') or 'unknown (not a git clone)'}")
    report('ok' if health.get('station') else 'FAIL',
           'station mode is on' if health.get('station') else
           'station mode is off: set DPM_STATION=1 in the unit (install.sh does), or settings can drift to ones that break IoTiView')
except (OSError, ValueError) as error:
    report('FAIL', f'scanner on {args.scanner_url} is not answering ({error}); journalctl --user -u {args.unit} -n 40')

if health:
    settings = scanner('/api/settings')
    source = (settings['adapter'], settings['device'])
    report('ok' if source == ('v4l2', 10) else 'FAIL',
           f"source is {source[0]} device {source[1]}" + ('' if source == ('v4l2', 10) else
           " (must be v4l2 device 10; 'browser' shows black in IoTiView)"))
    if settings['barcode_mode'] == 'data_matrix':
        report('ok', 'decoding Data Matrix only')
    else:
        report('WARN', 'QR + Data Matrix mode is on; the QR reader has stalled the decoder before (the watchdog recovers it)')

    started = time.monotonic()
    try:
        status = scanner('/api/status', timeout=5)
        report('ok', f'status answered in {(time.monotonic()-started)*1000:.0f} ms')
    except (OSError, ValueError):
        status = None
        report('FAIL', 'status did not answer within 5 s: the decoder is stalled')

    target = urllib.parse.urlsplit(args.scanner_url)
    refused = []
    for origin in ORIGINS:
        connection = http.client.HTTPConnection(target.hostname, target.port, timeout=5)
        connection.request('OPTIONS', '/api/status', headers={
            'Origin': origin, 'Access-Control-Request-Method': 'GET', 'Access-Control-Request-Private-Network': 'true'})
        response = connection.getresponse()
        response.read()
        if response.status != 200 or response.getheader('access-control-allow-private-network') != 'true':
            refused.append(origin)
        connection.close()
    report('FAIL' if refused else 'ok', f"Chromium private-network preflight refused for {', '.join(refused)}" if refused
           else 'IoTiView origins may call the scanner from Chromium')

    if status and not args.no_capture_test:
        was = status['camera']['state']
        if was in ('STOPPED', 'ERROR'):
            scanner('/api/camera/start', method='POST')
        deadline, live = time.monotonic()+25, None
        while time.monotonic() < deadline:
            live = scanner('/api/status')
            if live['camera']['state'] == 'RUNNING' and live['camera']['fps'] > 0 and live['processing_fps'] > 0:
                break
            time.sleep(1)
        if live['camera']['state'] == 'RUNNING' and live['processing_fps'] > 0:
            report('ok', f"capture test: {live['camera']['fps']} fps captured, {live['processing_fps']} fps decoded, "
                         f"sharpness {live.get('quality', {}).get('sharpness')}")
        else:
            report('FAIL', f"capture test: camera {live['camera']['state']}, error {live['camera']['error']}, "
                           f"decoded {live['processing_fps']} fps")
        if was in ('STOPPED', 'ERROR'):
            scanner('/api/camera/stop', method='POST')

print('Lifecycle')
watchdog = command('systemctl', '--user', 'show', args.unit, '-p', 'WatchdogUSec', '--value')
if watchdog is not None:
    report('ok' if watchdog not in ('', '0', 'infinity') else 'FAIL',
           f'stall watchdog {watchdog}' if watchdog not in ('', '0', 'infinity') else
           f'{args.unit} has no WatchdogSec: a stalled decoder would stay stalled')
linger = command('loginctl', 'show-user', os.environ.get('USER', ''), '-p', 'Linger', '--value')
if linger is not None:
    report('ok' if linger == 'yes' else 'FAIL', 'services start at boot without a login (linger)' if linger == 'yes'
           else 'linger is off: the scanner will not start until this user logs in (sudo loginctl enable-linger $USER)')

print('\nStation is ready.' if not failures else f'\n{failures} check(s) failed.')
print('Not checked here: lens focus at the working distance, and Chromium\'s "Allow local network access" prompt.')
sys.exit(1 if failures else 0)
