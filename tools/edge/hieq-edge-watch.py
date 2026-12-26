#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""HiEQ edge traffic-risk monitor: website summary -> INT8 model on NPU array + MB -> TF.

Every EDGE_POLL_SECONDS (default 60 s):
  1. Pull /api/edge/summary (Bearer TELEMETRY_TOKEN) from the site; merge the
     per-minute counters into a 60-minute rolling window in RAM.
  2. Build the fixed 48-feature vector (website views/bots/presence/telemetry
     plus local SSH-failure/TCP counts) with risk_features.py.
  3. Run hieq_edge_infer (INT8 48->48->4 MLP on the NPU array, scheduled via
     the MicroBlaze v4 mailbox; weights resident in W cache).
  4. Append one compact JSON result line to RAM and flush completed lines to
     /mnt/tf/hieq-edge/traffic-YYYYMMDD.jsonl only every EDGE_FLUSH_SECONDS
     (default 1200 s) so the TF card is not written often.

No alerts, no automatic firewall/rate-limit changes, no raw IP/UA/path data.
"""
import base64
import json
import math
import os
import pwd
import re
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request

LOG_DIR = (os.environ.get('EDGE_LOG_DIR') or '/mnt/tf/hieq-edge').rstrip('/') or '/'
POLL_S = max(1.0, float(os.environ.get('EDGE_POLL_SECONDS', '60')))
FLUSH_S = max(3, int(float(os.environ.get('EDGE_FLUSH_SECONDS', '1200'))))
KEEP_DAYS = max(1, int(float(os.environ.get('EDGE_KEEP_DAYS', '30'))))
MAX_MB = max(1, int(float(os.environ.get('EDGE_MAX_MB', '32'))))
REQUIRE_MOUNT = os.environ.get('EDGE_REQUIRE_MOUNT', '1') not in ('0', 'false', 'no')
SUMMARY_URL = (os.environ.get('EDGE_SUMMARY_URL') or
               'https://hieq-home404.pages.dev/api/edge/summary')
MODEL_DIR = (os.environ.get('EDGE_MODEL_DIR') or
             '/opt/npu_randk_stress/hieq-edge').rstrip('/')
INFER_BIN = os.environ.get('EDGE_INFER_BIN') or os.path.join(MODEL_DIR, 'hieq_edge_infer')
MODEL_BIN = os.environ.get('EDGE_MODEL_BIN') or os.path.join(MODEL_DIR, 'risk_model.bin')
META_JSON = os.environ.get('EDGE_MODEL_META') or os.path.join(MODEL_DIR, 'risk_model_meta.json')
MAX_PENDING = 5000
FILE_RE = re.compile(r'^(?:traffic|edge)-(\d{8})\.jsonl$')
SSH_FAIL_RE = re.compile(
    r'(Failed |Invalid user|authentication failure|Connection closed by authenticating user|'
    r'Disconnected from authenticating user|maximum authentication attempts|'
    r'Connection reset by authenticating user|Connection closed by invalid user)')

if MODEL_DIR not in sys.path:
    sys.path.insert(0, MODEL_DIR)
try:
    import risk_features as RF
except Exception as _e:
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import risk_features as RF

PENDING = []          # finished minute result records waiting for TF flush
ROWS = {}             # minute bucket -> site summary counters
LOCAL_FAIL = {}       # minute bucket -> sshd auth failure count
SEEN_SSH = set()
LAST_SSH_TS = 0.0
LAST_CURSOR = None    # None -> initial summary request
LAST_INFER_BUCKET = None
LAST_TCP = 0
TOKEN = ''
MODEL_META = {}
STOP = False
LAST_NOTE = [0.0, '']


def note(msg, every=120):
    now = time.time()
    if msg != LAST_NOTE[1] or now - LAST_NOTE[0] >= every:
        sys.stderr.write(time.strftime('%Y-%m-%d %H:%M:%S ') + msg + '\n')
        sys.stderr.flush()
        LAST_NOTE[0] = now
        LAST_NOTE[1] = msg


def _read_env_value(path, keys):
    try:
        with open(path, 'r', encoding='utf-8', errors='replace') as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith('#'):
                    continue
                if '=' not in line:
                    continue
                k, v = line.split('=', 1)
                if k.strip() in keys:
                    v = v.strip().strip('"').strip("'")
                    if v:
                        return v
    except Exception:
        pass
    return ''


def load_token():
    tok = (os.environ.get('TELEMETRY_TOKEN') or os.environ.get('EDGE_TOKEN') or '').strip()
    if tok:
        return tok
    for path in ('/etc/hieq-telemetry.env', '/etc/hieq-edge.env'):
        tok = _read_env_value(path, ('TELEMETRY_TOKEN', 'EDGE_TOKEN'))
        if tok:
            return tok
    return ''


def load_model_meta():
    try:
        with open(META_JSON, 'r', encoding='utf-8') as f:
            obj = json.load(f)
        if isinstance(obj, dict):
            return obj
    except Exception:
        pass
    return {}


def fetch_summary(since):
    url = SUMMARY_URL
    if since is not None:
        sep = '&' if '?' in url else '?'
        url += '%ssince=%d' % (sep, int(since))
    req = urllib.request.Request(url, headers={
        'Authorization': 'Bearer ' + TOKEN,
        'User-Agent': 'hieq-edge-watch/2',
        'Accept': 'application/json',
    })
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            raw = r.read(1024 * 1024)
    except urllib.error.HTTPError as e:
        raise RuntimeError('summary HTTP %s' % e.code)
    except Exception as e:
        raise RuntimeError('summary fetch: %s' % e)
    try:
        obj = json.loads(raw.decode('utf-8', 'replace'))
    except Exception:
        raise RuntimeError('summary bad json')
    if not isinstance(obj, dict) or not obj.get('ok'):
        raise RuntimeError('summary: %s' % (obj.get('error') if isinstance(obj, dict) else 'bad'))
    return obj


def merge_rows(obj):
    now = int(obj.get('now') or time.time())
    rows = obj.get('rows') or []
    for r in rows:
        if not isinstance(r, dict):
            continue
        try:
            t = int(r.get('t') or 0)
            t -= t % 60
            if t <= 0:
                continue
            ROWS[t] = {
                'hits': max(0, int(r.get('hits') or 0)),
                'views': max(0, int(r.get('views') or 0)),
                'presence': max(0, int(r.get('presence') or 0)),
                'bots': max(0, int(r.get('bots') or 0)),
                'telemetry': max(0, int(r.get('telemetry') or 0)),
            }
        except Exception:
            continue
    cut = now - 4 * 3600
    for k in list(ROWS.keys()):
        if k < cut:
            del ROWS[k]
    for k in list(LOCAL_FAIL.keys()):
        if k < cut:
            del LOCAL_FAIL[k]
    cursor = obj.get('cursor')
    try:
        cursor = int(cursor)
    except Exception:
        cursor = None
    return now, cursor


def collect_ssh_fail(initial=False):
    """Count sshd authentication failures per minute (no per-IP details kept)."""
    global LAST_SSH_TS
    now = time.time()
    since = now - 3600 if initial else (LAST_SSH_TS if LAST_SSH_TS > 0 else now - 3600)
    try:
        p = subprocess.run(
            ['journalctl', '-u', 'sshd', '--since', '@%d' % max(0, int(since)),
             '--no-pager', '-o', 'short-unix'],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=8, check=False)
        text = p.stdout.decode('utf-8', 'replace')
    except Exception:
        if initial:
            LAST_SSH_TS = now
        return
    for line in text.splitlines():
        if not SSH_FAIL_RE.search(line):
            continue
        parts = line.strip().split(None, 1)
        if not parts:
            continue
        try:
            ts = float(parts[0])
        except Exception:
            continue
        key = (round(ts, 3), line[:100])
        if key in SEEN_SSH:
            continue
        SEEN_SSH.add(key)
        sec = int(ts)
        bucket = sec - (sec % 60)
        LOCAL_FAIL[bucket] = LOCAL_FAIL.get(bucket, 0) + 1
        if ts > LAST_SSH_TS:
            LAST_SSH_TS = ts
    if len(SEEN_SSH) > 600:
        SEEN_SSH.clear()
    # One-second overlap; duplicate lines are filtered by SEEN_SSH.
    LAST_SSH_TS = max(LAST_SSH_TS, now - 1.0)


def tcp_established():
    cnt = 0
    for path in ('/proc/net/tcp', '/proc/net/tcp6'):
        try:
            with open(path, 'r', encoding='ascii', errors='replace') as f:
                next(f, None)
                for line in f:
                    p = line.split()
                    if len(p) > 3 and p[3] == '01':
                        cnt += 1
        except Exception:
            pass
    return cnt


def run_infer(features):
    data = bytes(int(v) & 0xFF for v in features)
    p = subprocess.run([INFER_BIN, MODEL_BIN], input=data,
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=6)
    out = p.stdout.decode('utf-8', 'replace').strip()
    if not out:
        err = p.stderr.decode('utf-8', 'replace').strip()
        raise RuntimeError('infer rc=%s %s' % (p.returncode, err[:120]))
    try:
        obj = json.loads(out.splitlines()[-1])
    except Exception:
        raise RuntimeError('infer bad json: %s' % out[:120])
    if p.returncode != 0 or not isinstance(obj, dict) or not obj.get('ok'):
        raise RuntimeError('infer: %s' % (obj.get('error') if isinstance(obj, dict) else 'failed'))
    return obj


def confidence_from_logits(logits, pred):
    try:
        scale = float(MODEL_META.get('quant', {}).get('logit_scale') or 0.0)
        if scale <= 0 or not logits:
            return None
        vals = [float(v) * scale for v in logits]
        m = max(vals)
        ex = [math.exp(v - m) for v in vals]
        s = sum(ex)
        if s <= 0:
            return None
        return ex[pred] / s
    except Exception:
        return None


def window_totals(raw):
    # 36..47 are the 12 summary features (see risk_features.SUMMARY_NAMES)
    return {
        'v': int(raw[36]),
        'b': int(raw[37]),
        'p': int(raw[38]),
        'tm': int(raw[39]),
        'sh': int(raw[46]),
        'tc': int(raw[47]),
    }


def infer_record(end_bucket, raw, features):
    rec = {
        't': int(end_bucket),
        'at': time.strftime('%Y-%m-%dT%H:%M:%S%z', time.localtime(end_bucket)),
        'kind': 'risk',
        'x': base64.b64encode(bytes(int(v) & 0xFF for v in features)).decode('ascii'),
        'traffic': window_totals(raw),
    }
    try:
        inf = run_infer(features)
        pred = int(inf.get('pred') or 0)
        logits = [int(v) for v in (inf.get('logits') or [])]
        conf = confidence_from_logits(logits, pred)
        rec['cls'] = pred
        rec['name'] = RF.CLASS_NAMES[pred] if 0 <= pred < len(RF.CLASS_NAMES) else str(pred)
        rec['risk'] = 1 if pred != 0 else 0
        rec['logits'] = logits
        if conf is not None:
            rec['conf'] = round(conf, 3)
        hw = inf.get('hw') if isinstance(inf.get('hw'), dict) else None
        rec['hw'] = {
            'ms': inf.get('ms'),
            'npu': inf.get('npu'),
            'mb': inf.get('mb'),
            'hh': inf.get('hh'),
        }
    except Exception as e:
        rec['err'] = str(e)[:180]
    PENDING.append(rec)
    if len(PENDING) > MAX_PENDING:
        del PENDING[:len(PENDING) - MAX_PENDING]
    return rec


def mount_points():
    pts = set()
    try:
        with open('/proc/self/mountinfo', 'r', encoding='utf-8', errors='replace') as f:
            for line in f:
                parts = line.split(' ')
                if len(parts) > 4:
                    pt = parts[4].replace('\\040', ' ')
                    pts.add(pt.rstrip('/') or '/')
    except Exception:
        pass
    return pts


def on_tf_card():
    if not REQUIRE_MOUNT:
        return True
    p = os.path.abspath(LOG_DIR)
    for m in mount_points():
        if m == '/':
            continue
        if p == m or p.startswith(m + '/'):
            return True
    return False


def meta_record():
    return {
        'kind': 'meta', 'v': 2, 'node': 'zynq7100', 'src': 'edge_risk',
        'model': 'int8-mlp-48x48x4', 'classes': RF.CLASS_NAMES,
        'window_minutes': RF.WINDOW_MINUTES, 'poll_s': POLL_S,
        'flush_s': FLUSH_S, 'summary': '/api/edge/summary',
    }


def fix_owner(path):
    try:
        pw = pwd.getpwnam('hieq')
        os.chown(path, pw.pw_uid, pw.pw_gid)
    except Exception:
        pass
    try:
        os.chmod(path, 0o664)
    except Exception:
        pass


def rotate(now):
    """Keep at most KEEP_DAYS daily files and about MAX_MB in total."""
    try:
        files = []
        for name in os.listdir(LOG_DIR):
            m = FILE_RE.match(name)
            if not m:
                continue
            p = os.path.join(LOG_DIR, name)
            try:
                files.append((m.group(1), p, os.path.getsize(p)))
            except OSError:
                pass
        files.sort()
        cutoff = time.strftime('%Y%m%d', time.localtime(now - KEEP_DAYS * 86400))
        kept = []
        for d, p, sz in files:
            if d < cutoff:
                try:
                    os.remove(p)
                except OSError:
                    pass
            else:
                kept.append((d, p, sz))
        total = sum(sz for _, _, sz in kept)
        limit = MAX_MB * 1024 * 1024
        today = time.strftime('%Y%m%d', time.localtime(now))
        for d, p, sz in kept:
            if total <= limit:
                break
            if d == today:
                continue
            try:
                os.remove(p)
                total -= sz
            except OSError:
                pass
    except Exception as e:
        note('rotate error: %s' % e)


def flush_pending(now):
    if not PENDING:
        return True
    if not on_tf_card():
        note('TF mount not ready, keeping %d line(s) in RAM' % len(PENDING))
        return False
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        groups = {}
        for obj in PENDING:
            d = time.strftime('%Y%m%d', time.localtime(obj['t']))
            groups.setdefault(d, []).append(obj)
        for d in sorted(groups):
            path = os.path.join(LOG_DIR, 'traffic-%s.jsonl' % d)
            has_data = os.path.exists(path) and os.path.getsize(path) > 0
            text = ''
            if not has_data:
                text += json.dumps(meta_record(), separators=(',', ':'), ensure_ascii=True) + '\n'
            for obj in groups[d]:
                text += json.dumps(obj, separators=(',', ':'), ensure_ascii=True) + '\n'
            with open(path, 'a', encoding='utf-8') as f:
                f.write(text)
                f.flush()
                os.fsync(f.fileno())
            fix_owner(path)
        del PENDING[:]
        LAST_NOTE[1] = ''
        rotate(now)
        return True
    except Exception as e:
        note('TF write failed: %s' % e)
        return False


def _stop(signum, frame):
    global STOP
    STOP = True


def main():
    global TOKEN, MODEL_META, LAST_CURSOR, LAST_INFER_BUCKET, LAST_TCP
    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    TOKEN = load_token()
    if not TOKEN:
        note('missing TELEMETRY_TOKEN (check /etc/hieq-telemetry.env)')
        return 2
    MODEL_META = load_model_meta()
    if not os.path.exists(INFER_BIN):
        note('missing infer binary %s' % INFER_BIN)
        return 2
    if not os.path.exists(MODEL_BIN):
        note('missing model %s' % MODEL_BIN)
        return 2
    collect_ssh_fail(initial=True)
    next_poll = 0.0
    next_flush = time.time() + FLUSH_S
    note('start dir=%s poll=%ss flush=%ss model=%s' % (LOG_DIR, POLL_S, FLUSH_S, MODEL_BIN))

    while not STOP:
        nowt = time.time()
        if nowt >= next_poll and not STOP:
            try:
                obj = fetch_summary(LAST_CURSOR)
                server_now, cursor = merge_rows(obj)
                if cursor is not None:
                    LAST_CURSOR = cursor
                collect_ssh_fail(initial=False)
                LAST_TCP = tcp_established()
                cur_bucket = server_now - (server_now % 60)
                if LAST_INFER_BUCKET is None or cur_bucket > LAST_INFER_BUCKET:
                    win_start = cur_bucket - RF.WINDOW_MINUTES * 60
                    ssh_fail = sum(LOCAL_FAIL.get(win_start + i * 60, 0)
                                   for i in range(RF.WINDOW_MINUTES))
                    raw = RF.extract_raw_features(ROWS, cur_bucket, ssh_fail, LAST_TCP)
                    feats = RF.raw_to_int8(raw)
                    rec = infer_record(cur_bucket, raw, feats)
                    LAST_INFER_BUCKET = cur_bucket
                    if 'err' in rec:
                        note('infer error t=%d: %s' % (cur_bucket, rec['err']), every=60)
                    else:
                        note('infer t=%d cls=%s conf=%s tot=%s' %
                             (cur_bucket, rec.get('name'), rec.get('conf'), rec.get('traffic')),
                             every=1200)
            except Exception as e:
                note('poll error: %s' % e, every=60)
            next_poll = time.time() + POLL_S
        time.sleep(0.5)
        nowt = time.time()
        if PENDING and nowt >= next_flush:
            flush_pending(nowt)
            next_flush = nowt + FLUSH_S

    nowt = time.time()
    if PENDING:
        flush_pending(nowt)
    return 0


if __name__ == '__main__':
    sys.exit(main())
