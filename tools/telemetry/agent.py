#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""HiEQ board telemetry uploader.
Runs npu_perf.py --stream on the board and POSTs compact JSON snapshots to the
Cloudflare Pages Function /api/telemetry using TELEMETRY_TOKEN.
Config: /etc/hieq-telemetry.env (TELEMETRY_URL, TELEMETRY_TOKEN, TELEMETRY_INTERVAL)
"""
import json
import os
import signal
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request

FIELDS = [
    'hw', 'leg', 'nid',
    'pl', 'nu', 'to', 'st', 'ws', 'irq', 'err', 'jobs',
    'cyc', 'feed', 'ab', 'wb', 'cb', 'rb', 'wr', 'di', 'dc',
    'f0', 'f1', 'thr1', 'pll', 'iopll',
    'cpu', 'cpuf', 'mem', 'memu', 'memt', 'temp', 'up',
    'vint', 'vaux', 'vbram', 'l1', 'l5', 'l15',
    'vid', 'vst', 'virq', 'vcyc', 'vin', 'vout', 'vjobs', 'verr', 'von',
    'did', 'dgs', 'dirq', 'ds0', 'ds1', 'dl0', 'dl1',
    'dd0', 'dd1', 'dc0', 'dc1', 'dsp0', 'dsp1', 'don'
]
URL = os.environ.get('TELEMETRY_URL', 'https://hieq-home404.pages.dev/api/telemetry').strip()
TOKEN = os.environ.get('TELEMETRY_TOKEN', '').strip()
INTERVAL = max(5, int(float(os.environ.get('TELEMETRY_INTERVAL', '10'))))
NPUPERF = os.environ.get('NPUPERF', '/usr/local/bin/npu_perf.py')
DRY_RUN = '--dry-run' in sys.argv
ONCE = '--once' in sys.argv


def log(msg):
    print(time.strftime('%Y-%m-%d %H:%M:%S'), msg, flush=True)


def build_payload(rec):
    out = {}
    for k in FIELDS:
        if k in rec and rec[k] is not None:
            out[k] = rec[k]
    return out


def write_temp_cache(payload):
    """Write the XADC die temperature for Byobu's zynq-status (keeps it from
    blocking on the IIO sysfs read, which can wedge on this board)."""
    t = payload.get('temp')
    if t is None:
        return
    try:
        os.makedirs('/var/cache/hieq', exist_ok=True)
        p = '/var/cache/hieq/byobu-temp'
        tmp = p + '.tmp'
        with open(tmp, 'w') as f:
            f.write('%.1f\n' % float(t))
        os.replace(tmp, p)
        os.chmod(p, 0o644)
    except Exception:
        pass


def post(payload):
    data = json.dumps(payload, separators=(',', ':')).encode('utf-8')
    if DRY_RUN:
        log('DRY_RUN ' + data.decode('utf-8'))
        return True
    if not TOKEN:
        log('ERROR TELEMETRY_TOKEN is not set')
        return False
    headers = {
        'Content-Type': 'application/json',
        'Authorization': 'Bearer ' + TOKEN,
        'User-Agent': 'hieq-telemetry/1.0'
    }
    ctx = ssl.create_default_context()
    try:
        ctx.maximum_version = ssl.TLSVersion.TLSv1_2
    except Exception:
        pass
    last_err = None
    for attempt in range(3):
        try:
            req = urllib.request.Request(URL, data=data, headers=headers, method='POST')
            with urllib.request.urlopen(req, timeout=12, context=ctx) as resp:
                body = resp.read(200).decode('utf-8', 'replace')
                if resp.status < 200 or resp.status >= 300:
                    last_err = 'HTTP %s %s' % (resp.status, body)
                else:
                    return True
        except Exception as e:
            last_err = str(e)
        if attempt < 2:
            time.sleep(2)
    log('ERROR upload failed: ' + str(last_err))
    return False


def run_once():
    child = subprocess.Popen([NPUPERF, '--stream', '--interval', '1'],
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                             text=True, bufsize=1)
    try:
        for line in child.stdout:
            if line.startswith('@PM '):
                rec = json.loads(line[4:].strip())
                payload = build_payload(rec)
                write_temp_cache(payload)
                if DRY_RUN:
                    print(json.dumps(payload, ensure_ascii=False, separators=(',', ':')))
                else:
                    post(payload)
                return 0
    finally:
        try:
            child.terminate()
            child.wait(timeout=3)
        except Exception:
            try:
                child.kill()
            except Exception:
                pass
    return 1


def main():
    if not DRY_RUN and not TOKEN:
        log('ERROR TELEMETRY_TOKEN is not set (edit /etc/hieq-telemetry.env)')
        return 1
    if ONCE:
        return run_once()
    log('starting: url=%s interval=%ss' % (URL, INTERVAL))
    while True:
        child = None
        try:
            child = subprocess.Popen([NPUPERF, '--stream', '--interval', str(INTERVAL)],
                                     stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                     text=True, bufsize=1)
            for line in child.stdout:
                if not line.startswith('@PM '):
                    continue
                try:
                    rec = json.loads(line[4:].strip())
                except Exception as e:
                    log('ERROR bad @PM line: ' + str(e))
                    continue
                payload = build_payload(rec)
                if payload:
                    write_temp_cache(payload)
                    post(payload)
        except Exception as e:
            log('ERROR npu_perf/agent: ' + str(e))
        finally:
            if child is not None:
                try:
                    child.terminate()
                    child.wait(timeout=3)
                except Exception:
                    pass
        log('npu_perf exited, restarting in 5s')
        time.sleep(5)


if __name__ == '__main__':
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(0)
