#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Feature extraction for the HiEQ edge traffic-risk INT8 model.

Shared by tools/edge/train_risk_model.py (PC, training) and the board-side
hieq-edge-watch service so training and inference use identical features.
Pure Python / stdlib only; no numpy needed on the board.
"""

K = 48
HIDDEN = 48
CLASSES = 4
WINDOW_MINUTES = 60
BIN_MINUTES = 5
NBINS = WINDOW_MINUTES // BIN_MINUTES  # 12

CLASS_NAMES = [
    'normal',
    'traffic_spike',
    'bot_scan',
    'telemetry_ssh_abuse',
]

# Summary features (12) occupy indices 36..47. Scales map raw counts to 0..127.
SUMMARY_NAMES = [
    'total_views',
    'total_bots',
    'total_presence',
    'total_telemetry',
    'max_views_1m',
    'max_bots_1m',
    'active_minutes',
    'last_views_1m',
    'last_bots_1m',
    'last_presence_1m',
    'ssh_fail',
    'tcp_estab',
]
SUMMARY_SCALES = [
    0.125,   # total_views / 8
    0.25,    # total_bots / 4
    0.125,   # total_presence / 8
    0.0625,  # total_telemetry / 16
    1.0,
    1.0,
    1.0,
    1.0,
    1.0,
    1.0,
    4.0,     # ssh_fail: each failure counts 4
    1.0,
]

FEATURE_NAMES = (
    ['views_bin%02d' % i for i in range(NBINS)] +
    ['bots_bin%02d' % i for i in range(NBINS)] +
    ['presence_bin%02d' % i for i in range(NBINS)] +
    SUMMARY_NAMES
)
assert len(FEATURE_NAMES) == K


def _row_value(row, key):
    if not row:
        return 0
    v = row.get(key, 0)
    return int(v) if isinstance(v, (int, float)) and v > 0 else 0


def extract_raw_features(minute_rows, end_bucket, ssh_fail=0, tcp_estab=0):
    """Build the 48 raw feature values (before scaling/clipping).

    minute_rows: dict minute_bucket -> dict with views/bots/presence/telemetry/hits.
    end_bucket: bucket of the current minute (inference time). The 60-minute
    window is [end_bucket - 3600, end_bucket - 60] (the last complete minute).
    """
    win_start = end_bucket - WINDOW_MINUTES * 60
    views = []
    bots = []
    presence = []
    telemetry = []
    for i in range(WINDOW_MINUTES):
        b = win_start + i * 60
        r = minute_rows.get(b)
        views.append(_row_value(r, 'views'))
        bots.append(_row_value(r, 'bots'))
        presence.append(_row_value(r, 'presence'))
        telemetry.append(_row_value(r, 'telemetry'))

    def bins(series):
        out = []
        for i in range(NBINS):
            out.append(sum(series[i * BIN_MINUTES:(i + 1) * BIN_MINUTES]))
        return out

    raw = bins(views) + bins(bots) + bins(presence)
    summary = [
        sum(views),
        sum(bots),
        sum(presence),
        sum(telemetry),
        max(views) if views else 0,
        max(bots) if bots else 0,
        sum(1 for i in range(WINDOW_MINUTES) if views[i] or bots[i] or presence[i]),
        views[-1] if views else 0,
        bots[-1] if bots else 0,
        presence[-1] if presence else 0,
        max(0, int(ssh_fail or 0)),
        max(0, int(tcp_estab or 0)),
    ]
    raw.extend(summary)
    assert len(raw) == K
    return raw


def raw_to_int8(raw):
    """Scale/clip raw features to 0..127 integers (stored as int8 bytes 0..127)."""
    out = []
    for i in range(K):
        v = raw[i]
        scale = SUMMARY_SCALES[i - 36] if i >= 36 else 1.0
        if not isinstance(v, (int, float)) or v <= 0:
            out.append(0)
            continue
        q = int(v * scale + 0.5)
        if q < 0:
            q = 0
        elif q > 127:
            q = 127
        out.append(q)
    return out


def extract_features(minute_rows, end_bucket, ssh_fail=0, tcp_estab=0):
    return raw_to_int8(extract_raw_features(minute_rows, end_bucket, ssh_fail, tcp_estab))


if __name__ == '__main__':
    # Smoke test: all-zero window -> all-zero features.
    f = extract_features({}, 3600)
    assert len(f) == K and all(v == 0 for v in f)
    print('risk_features OK K=%d' % K)
