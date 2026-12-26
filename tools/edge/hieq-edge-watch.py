#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""HiEQ edge watch: NPU array + MicroBlaze -> TF card.

Samples the existing npu_perf.py stream (every EDGE_SAMPLE_INTERVAL seconds),
aggregates one compact JSON line per minute, and appends completed lines to
/mnt/tf/hieq-edge/edge-YYYYMMDD.jsonl only every EDGE_FLUSH_SECONDS (default
1200 s) so the TF card is not written often. No network, no alerts.
"""
import ctypes
import json
import os
import re
import select
import signal
import subprocess
import sys
import time

LOG_DIR = (os.environ.get('EDGE_LOG_DIR') or '/mnt/tf/hieq-edge').rstrip('/') or '/'
SAMPLE_S = max(0.5, float(os.environ.get('EDGE_SAMPLE_INTERVAL', '5')))
BUCKET_S = max(2, int(float(os.environ.get('EDGE_BUCKET_SECONDS', '60'))))
FLUSH_S = max(3, int(float(os.environ.get('EDGE_FLUSH_SECONDS', '1200'))))
KEEP_DAYS = max(1, int(float(os.environ.get('EDGE_KEEP_DAYS', '30'))))
MAX_MB = max(1, int(float(os.environ.get('EDGE_MAX_MB', '32'))))
REQUIRE_MOUNT = os.environ.get('EDGE_REQUIRE_MOUNT', '1') not in ('0', 'false', 'no')
NPUPERF = os.environ.get('EDGE_NPU_PERF', '/usr/local/bin/npu_perf.py')
MAX_PENDING = 5000
FILE_RE = re.compile(r'^edge-(\d{8})\.jsonl$')

PENDING = []          # finished minute records waiting to be written to TF
CURRENT = None        # (bucket_id, [rec, ...])
STOP = False
LAST_NOTE = [0.0, '']


def note(msg, every=60):
    now = time.time()
    if msg != LAST_NOTE[1] or now - LAST_NOTE[0] >= every:
        sys.stderr.write(time.strftime('%Y-%m-%d %H:%M:%S ') + msg + '\n')
        sys.stderr.flush()
        LAST_NOTE[0] = now
        LAST_NOTE[1] = msg


def _nums(recs, key):
    out = []
    for r in recs:
        v = r.get(key)
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            out.append(float(v))
    return out


def _avg(recs, key, digits=2):
    v = _nums(recs, key)
    return round(sum(v) / len(v), digits) if v else None


def _max(recs, key, digits=2):
    v = _nums(recs, key)
    return round(max(v), digits) if v else None


def _min(recs, key, digits=2):
    v = _nums(recs, key)
    return round(min(v), digits) if v else None


def _ilast(recs, key):
    for r in reversed(recs):
        v = r.get(key)
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return int(round(v))
    return None


def _imin(recs, key):
    v = _nums(recs, key)
    return int(round(min(v))) if v else None


def _imax(recs, key):
    v = _nums(recs, key)
    return int(round(max(v))) if v else None


def _idelta(recs, key):
    """Per-bucket increase for monotonic hardware counters (0 after a reset)."""
    v = _nums(recs, key)
    if len(v) < 2:
        return 0
    return int(round(v[-1] - v[0])) if v[-1] >= v[0] else 0


def finalize_bucket():
    global CURRENT
    if CURRENT is None:
        return
    b, recs = CURRENT
    CURRENT = None
    if not recs:
        return
    out = {
        't': int(b),
        'at': time.strftime('%Y-%m-%dT%H:%M:%S%z', time.localtime(b)),
        'n': len(recs),
        'leg': _ilast(recs, 'leg'),
        'npu': {
            'mhz': _avg(recs, 'pl', 2),
            'util': _avg(recs, 'nu', 2),
            'util_max': _max(recs, 'nu', 2),
            'tops': _avg(recs, 'to', 3),
            'tops_max': _max(recs, 'to', 3),
            'st': _ilast(recs, 'st'),
            'st_min': _imin(recs, 'st'),
            'st_max': _imax(recs, 'st'),
            'ws': _ilast(recs, 'ws'),
            'kst': _ilast(recs, 'kst'),
            'stall': _idelta(recs, 'stall'),
            'run': _idelta(recs, 'run'),
            'mac': _idelta(recs, 'mac'),
            'op': _idelta(recs, 'op'),
            'cyc': _idelta(recs, 'cyc'),
            'wc': _ilast(recs, 'wc'),
        },
        'mb': {
            'online': _ilast(recs, 'mo'),
            'online_min': _imin(recs, 'mo'),
            'mhz': _avg(recs, 'mf', 2),
            'util': _avg(recs, 'mu', 2),
            'util_max': _max(recs, 'mu', 2),
            'hb': _avg(recs, 'mh', 1),
            'hb_min': _min(recs, 'mh', 1),
            'st': _ilast(recs, 'mst'),
            'st_min': _imin(recs, 'mst'),
            'st_max': _imax(recs, 'mst'),
            'layer': _ilast(recs, 'mprog'),
            'head': _ilast(recs, 'mhead'),
            'tail': _ilast(recs, 'mtail'),
            'ack': _ilast(recs, 'mack'),
            'last': _ilast(recs, 'mlast'),
            'jobs': _idelta(recs, 'mjobs'),
            'busy': _idelta(recs, 'mbcy'),
            'total': _idelta(recs, 'mtcy'),
        },
        'temp': _avg(recs, 'temp', 2),
        'temp_max': _max(recs, 'temp', 2),
    }
    PENDING.append(out)
    if len(PENDING) > MAX_PENDING:
        del PENDING[:len(PENDING) - MAX_PENDING]


def tick(now):
    """Close the current bucket when its window has elapsed (even without samples)."""
    if CURRENT is not None and now >= CURRENT[0] + BUCKET_S:
        finalize_bucket()


def add_sample(rec, now):
    global CURRENT
    b = int(now // BUCKET_S) * BUCKET_S
    if CURRENT is None:
        CURRENT = (b, [rec])
    elif b == CURRENT[0]:
        CURRENT[1].append(rec)
    else:
        finalize_bucket()
        CURRENT = (b, [rec])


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
        'kind': 'meta', 'v': 1, 'node': 'zynq7100', 'src': 'npu_perf',
        'sample_s': SAMPLE_S, 'bucket_s': BUCKET_S, 'flush_s': FLUSH_S,
    }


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
            path = os.path.join(LOG_DIR, 'edge-%s.jsonl' % d)
            has_data = os.path.exists(path) and os.path.getsize(path) > 0
            text = ''
            if not has_data:
                text += json.dumps(meta_record(), separators=(',', ':')) + '\n'
            for obj in groups[d]:
                text += json.dumps(obj, separators=(',', ':'), ensure_ascii=True) + '\n'
            with open(path, 'a', encoding='utf-8') as f:
                f.write(text)
                f.flush()
                os.fsync(f.fileno())
        del PENDING[:]
        LAST_NOTE[1] = ''
        rotate(now)
        return True
    except Exception as e:
        note('TF write failed: %s' % e)
        return False


def _pdeathsig():
    # Kill the npu_perf child if this watcher dies, even on SIGKILL.
    try:
        libc = ctypes.CDLL('libc.so.6')
        libc.prctl(1, signal.SIGTERM, 0, 0, 0)  # PR_SET_PDEATHSIG
    except Exception:
        pass


def spawn():
    cmd = [sys.executable, '-u', NPUPERF, '--stream', '--interval', ('%g' % SAMPLE_S)]
    try:
        return subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            bufsize=0, preexec_fn=_pdeathsig, start_new_session=True)
    except Exception as e:
        note('spawn npu_perf failed: %s' % e)
        return None


def reap(proc):
    if proc is None:
        return
    try:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except Exception:
                proc.kill()
                proc.wait(timeout=2)
    except Exception:
        pass
    try:
        if proc.stdout:
            proc.stdout.close()
    except Exception:
        pass


def _stop(signum, frame):
    global STOP
    STOP = True


def main():
    global STOP
    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    proc = None
    buf = b''
    next_spawn = 0.0
    next_flush = time.time() + FLUSH_S
    note('start dir=%s sample=%ss bucket=%ss flush=%ss' % (LOG_DIR, SAMPLE_S, BUCKET_S, FLUSH_S))
    while not STOP:
        now = time.time()
        if proc is None and now >= next_spawn and not STOP:
            proc = spawn()
            if proc is None:
                next_spawn = now + 10.0
        if proc is not None:
            try:
                ready, _, _ = select.select([proc.stdout], [], [], 0.5)
            except Exception:
                ready = []
            if ready:
                try:
                    chunk = os.read(proc.stdout.fileno(), 65536)
                except OSError:
                    chunk = b''
                if chunk:
                    buf += chunk
                    while b'\n' in buf:
                        line, buf = buf.split(b'\n', 1)
                        if not line.startswith(b'@PM '):
                            continue
                        try:
                            rec = json.loads(line[4:].strip().decode('utf-8', 'replace'))
                        except Exception:
                            continue
                        if isinstance(rec, dict):
                            t = time.time()
                            tick(t)
                            add_sample(rec, t)
                else:
                    rest = buf.strip()
                    buf = b''
                    if rest.startswith(b'@PM '):
                        try:
                            rec = json.loads(rest[4:].strip().decode('utf-8', 'replace'))
                            if isinstance(rec, dict):
                                t = time.time()
                                tick(t)
                                add_sample(rec, t)
                        except Exception:
                            pass
                    note('npu_perf stream ended (rc=%s), restarting' % proc.poll())
                    reap(proc)
                    proc = None
                    next_spawn = time.time() + 5.0
        else:
            time.sleep(0.5)
        now = time.time()
        tick(now)
        if PENDING and now >= next_flush:
            flush_pending(now)
            next_flush = now + FLUSH_S
    now = time.time()
    tick(now)
    finalize_bucket()
    if PENDING:
        flush_pending(now)
    reap(proc)
    return 0


if __name__ == '__main__':
    sys.exit(main())
