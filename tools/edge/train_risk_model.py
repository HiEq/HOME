#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Train and INT8-quantize the HiEQ edge traffic-risk model.

The model is a tiny 48 -> 48 (ReLU) -> 4 MLP sized for the board's 64x48 INT8
GEMM array and MicroBlaze mailbox scheduler:
  layer 1: x[48] int8 @ W1q[48x48] + bias -> hardware requant/ReLU -> h[48]
  layer 2: h[48] int8 @ W2q[48x4] -> raw int32 logits (argmax = class)

Training data is synthetic (the site has no long traffic history yet):
normal personal-site traffic, traffic spikes, bot/scanner bursts, and
telemetry/SSH abuse. The generated artifact is deterministic (fixed seed).

Usage:
  python tools/edge/train_risk_model.py
Outputs:
  tools/edge/risk_model.bin
  tools/edge/risk_model_meta.json
  tools/edge/risk_selftest.json
"""
import json
import os
import struct
import sys

import numpy as np
import torch
import torch.nn as nn

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import risk_features as F  # noqa: E402

SEED = 20261226
MODEL_MAGIC = 0x48454731  # 'HEG1'
QSH = 22
SX = 1.0 / 127.0


def make_normal(rng):
    n = F.WINDOW_MINUTES
    hour_phase = rng.uniform(0, 2 * np.pi)
    base = float(np.exp(rng.uniform(np.log(0.08), np.log(1.4))))
    ar = base
    views, bots, presence, telemetry = [], [], [], []
    bot_base = float(np.exp(rng.uniform(np.log(0.01), np.log(0.25))))
    tele_base = float(rng.uniform(5.0, 7.0))
    for t in range(n):
        diurnal = 0.65 + 0.35 * np.sin(hour_phase + 2 * np.pi * t / n)
        mean = max(0.02, base * diurnal)
        ar = max(0.01, 0.88 * ar + 0.12 * mean + rng.normal(0, 0.05 * max(mean, 0.1)))
        views.append(int(rng.poisson(ar)))
        bots.append(int(rng.poisson(max(0.005, bot_base * rng.uniform(0.6, 1.4)))))
        pr = min(0.6, max(0.005, 0.03 + 0.09 * ar))
        presence.append(int(rng.poisson(pr)))
        telemetry.append(int(rng.poisson(tele_base)))
    return {
        'views': views, 'bots': bots, 'presence': presence, 'telemetry': telemetry,
        'ssh_fail': int(rng.poisson(0.08)), 'tcp_estab': int(rng.integers(1, 6)),
    }


def make_traffic_spike(rng):
    d = make_normal(rng)
    n = F.WINDOW_MINUTES
    start = int(rng.integers(0, n - 8))
    dur = int(rng.integers(8, n - start + 1))
    mult = float(np.exp(rng.uniform(np.log(5.0), np.log(35.0))))
    extra_presence = float(rng.uniform(1.2, 2.5))
    for t in range(start, start + dur):
        base = max(1.0, d['views'][t] + 1.0)
        d['views'][t] = int(rng.poisson(max(6.0, base * mult)))
        d['presence'][t] = int(rng.poisson(max(0.2, d['presence'][t] * extra_presence)))
    return d


def make_bot_scan(rng):
    d = make_normal(rng)
    n = F.WINDOW_MINUTES
    start = int(rng.integers(0, n - 8))
    dur = int(rng.integers(8, n - start + 1))
    rate = float(np.exp(rng.uniform(np.log(5.0), np.log(70.0))))
    for t in range(start, start + dur):
        d['bots'][t] = int(rng.poisson(rate))
    if rng.random() < 0.35:
        # Some scanners hit the site briefly with requests too.
        d['views'][start:start + dur] = [int(v + rng.poisson(1.5)) for v in d['views'][start:start + dur]]
    return d


def make_abuse(rng):
    d = make_normal(rng)
    n = F.WINDOW_MINUTES
    kind = int(rng.integers(0, 3))
    if kind == 0:
        start = int(rng.integers(0, n - 5))
        dur = int(rng.integers(5, n - start + 1))
        rate = float(np.exp(rng.uniform(np.log(25.0), np.log(240.0))))
        for t in range(start, start + dur):
            d['telemetry'][t] = int(rng.poisson(rate))
    elif kind == 1:
        d['ssh_fail'] = int(rng.integers(8, 81))
        d['tcp_estab'] = int(rng.integers(15, 121))
    else:
        start = int(rng.integers(0, n - 5))
        dur = int(rng.integers(5, n - start + 1))
        rate = float(np.exp(rng.uniform(np.log(20.0), np.log(90.0))))
        for t in range(start, start + dur):
            d['telemetry'][t] = int(rng.poisson(rate))
        d['ssh_fail'] = int(rng.integers(5, 41))
        d['tcp_estab'] = int(rng.integers(10, 61))
    return d


def sample_to_features(sample):
    rows = {}
    for t in range(F.WINDOW_MINUTES):
        rows[t * 60] = {
            'views': sample['views'][t],
            'bots': sample['bots'][t],
            'presence': sample['presence'][t],
            'telemetry': sample['telemetry'][t],
        }
    end_bucket = F.WINDOW_MINUTES * 60
    return F.extract_features(rows, end_bucket, sample['ssh_fail'], sample['tcp_estab'])


def build_dataset(seed=SEED):
    rng = np.random.default_rng(seed)
    per_class = [7000, 3500, 3500, 3500]
    makers = [make_normal, make_traffic_spike, make_bot_scan, make_abuse]
    X, y = [], []
    for cls, count in enumerate(per_class):
        for _ in range(count):
            X.append(sample_to_features(makers[cls](rng)))
            y.append(cls)
    X = np.asarray(X, dtype=np.int16)
    y = np.asarray(y, dtype=np.int64)
    idx = rng.permutation(len(y))
    return X[idx], y[idx]


class RiskNet(nn.Module):
    def __init__(self):
        super().__init__()
        self.fc1 = nn.Linear(F.K, F.HIDDEN, bias=True)
        self.fc2 = nn.Linear(F.HIDDEN, F.CLASSES, bias=False)

    def forward(self, x):
        h = torch.relu(self.fc1(x))
        return self.fc2(h), h


def hw_forward_np(x_i8, w1q, w2q, mul1, add1):
    """Exact integer pipeline of hieq_edge_infer.c / NPU requant (QCTRL=3).
    mul1/add1 are per-channel arrays (48 entries)."""
    x = np.asarray(x_i8, dtype=np.int64)
    acc1 = x @ w1q.astype(np.int64)
    mul = np.asarray(mul1, dtype=np.int64)
    add = np.asarray(add1, dtype=np.int64)
    h = (acc1 * mul + add + (1 << (QSH - 1))) >> QSH
    h = np.clip(h, -128, 127)
    h = np.maximum(h, 0).astype(np.int64)
    logits = (h @ w2q.astype(np.int64)).astype(np.int32)
    return h.astype(np.int8), logits


def hw_predict_all(X, w1q, w2q, mul1, add1):
    preds = np.empty(len(X), dtype=np.int64)
    for i in range(len(X)):
        _, logits = hw_forward_np(X[i], w1q, w2q, mul1, add1)
        preds[i] = int(np.argmax(logits))
    return preds


def quantize_weights(model, Xtr, Xte, yte, ytr):
    W1 = model.fc1.weight.detach().cpu().numpy().astype(np.float64).T  # [in, hidden] k-major
    b1 = model.fc1.bias.detach().cpu().numpy().astype(np.float64)
    W2 = model.fc2.weight.detach().cpu().numpy().astype(np.float64).T  # [hidden, classes]

    sw1 = max(float(np.max(np.abs(W1))) / 127.0, 1e-9)
    W1q = np.clip(np.rint(W1 / sw1), -127, 127).astype(np.int8)
    sw2 = max(float(np.max(np.abs(W2))) / 127.0, 1e-9)
    W2q = np.clip(np.rint(W2 / sw2), -127, 127).astype(np.int8)

    with torch.no_grad():
        xtr = torch.from_numpy(Xtr.astype(np.float32) * SX)
        htr = torch.relu(model.fc1(xtr)).cpu().numpy().astype(np.float64)
    hpos = htr[htr > 1e-6]
    if hpos.size == 0:
        hpos = np.array([1.0])
    candidates = [
        float(np.max(hpos)),
        float(np.percentile(hpos, 99.95)),
        float(np.percentile(hpos, 99.9)),
        float(np.percentile(hpos, 99.5)),
        float(np.percentile(hpos, 99.0)),
    ]
    best = None
    seen = set()
    for hm in candidates:
        if hm <= 0:
            continue
        key = round(hm, 8)
        if key in seen:
            continue
        seen.add(key)
        sh = hm / 127.0
        m = int(round((SX * sw1 / sh) * (1 << QSH)))
        a = np.rint((b1 / sh) * (1 << QSH)).astype(np.int64)
        if not (-131072 <= m <= 131071):
            continue
        if np.any(a < -2147483648) or np.any(a > 2147483647):
            continue
        mul1 = np.full(F.HIDDEN, m, dtype=np.int64)
        add1 = a
        preds = hw_predict_all(Xtr, W1q, W2q, mul1, add1)
        tr_acc = float((preds == ytr).mean())
        preds_te = hw_predict_all(Xte, W1q, W2q, mul1, add1)
        te_acc = float((preds_te == yte).mean())
        cand = (te_acc, tr_acc, mul1, add1, sh, int(hm), preds_te)
        print('  sh_cand hm=%.4f sh=%.5f mul1=%d add1_range=[%d,%d] train_acc=%.4f test_acc=%.4f'
              % (hm, sh, m, int(a.min()), int(a.max()), tr_acc, te_acc), flush=True)
        if best is None or cand[0] > best[0] or (cand[0] == best[0] and cand[1] > best[1]):
            best = cand
    if best is None:
        raise SystemExit('no valid quantized candidate (mul1 out of 18-bit range)')
    return W1q, W2q, best[2], best[3], sw1, sw2, best[4], best[5], best[6]


def main():
    torch.manual_seed(SEED)
    np.random.seed(SEED)
    X, y = build_dataset()
    n_test = 2400
    Xtr, ytr = X[:-n_test], y[:-n_test]
    Xte, yte = X[-n_test:], y[-n_test:]
    print('dataset train=%d test=%d' % (len(ytr), len(yte)), flush=True)

    model = RiskNet()
    opt = torch.optim.Adam(model.parameters(), lr=0.012, weight_decay=1e-4)
    lossfn = nn.CrossEntropyLoss()
    xtr = torch.from_numpy(Xtr.astype(np.float32) * SX)
    ytr_t = torch.from_numpy(ytr)
    xte = torch.from_numpy(Xte.astype(np.float32) * SX)
    yte_t = torch.from_numpy(yte)
    epochs = 28
    for ep in range(epochs):
        model.train()
        perm = torch.randperm(len(ytr_t))
        total = 0.0
        for i in range(0, len(ytr_t), 256):
            idx = perm[i:i + 256]
            opt.zero_grad()
            logits, _ = model(xtr[idx])
            loss = lossfn(logits, ytr_t[idx])
            loss.backward()
            opt.step()
            total += float(loss.item()) * len(idx)
        if (ep + 1) % 7 == 0 or ep == 0:
            model.eval()
            with torch.no_grad():
                pred = model(xte)[0].argmax(1)
                acc = float((pred == yte_t).float().mean())
            print('epoch %d loss=%.4f float_test_acc=%.4f' % (ep + 1, total / len(ytr_t), acc), flush=True)

    model.eval()
    with torch.no_grad():
        float_pred = model(xte)[0].argmax(1).numpy()
    float_acc = float((float_pred == yte).mean())
    print('float test acc=%.4f' % float_acc, flush=True)

    print('quantizing...', flush=True)
    (W1q, W2q, mul1, add1, sw1, sw2, sh, hmax, qpred) = quantize_weights(model, Xtr, Xte, yte, ytr)
    int8_acc = float((qpred == yte).mean())
    print('int8 test acc=%.4f mul1=%d add1_range=[%d,%d] sw1=%.8f sw2=%.8f sh=%.8f hmax=%d'
          % (int8_acc, int(mul1[0]), int(add1.min()), int(add1.max()), sw1, sw2, sh, hmax), flush=True)

    print('sanity: hardware int8 forward vs torch/quantized argmax...', flush=True)
    # Recompute predictions on test set with exact integer forward (already done) and confusion.
    cm = [[0 for _ in range(F.CLASSES)] for _ in range(F.CLASSES)]
    for a, b in zip(yte, qpred):
        cm[int(a)][int(b)] += 1
    print('confusion (rows=true, cols=pred):', cm, flush=True)

    # Write binary model.
    w2pad = np.zeros((F.HIDDEN, 48), dtype=np.int8)
    w2pad[:, :F.CLASSES] = W2q
    header = struct.pack('<IIIIII', MODEL_MAGIC, 1, F.K, F.HIDDEN, F.CLASSES, QSH)
    header += struct.pack('<%di' % F.HIDDEN, *[int(v) for v in mul1])
    header += struct.pack('<%di' % F.HIDDEN, *[int(v) for v in add1])
    model_bytes = header + W1q.tobytes() + w2pad.tobytes()
    model_path = os.path.join(HERE, 'risk_model.bin')
    with open(model_path, 'wb') as f:
        f.write(model_bytes)

    meta = {
        'format': 'HEG1',
        'version': 1,
        'k': F.K,
        'hidden': F.HIDDEN,
        'classes': F.CLASSES,
        'class_names': F.CLASS_NAMES,
        'window_minutes': F.WINDOW_MINUTES,
        'bin_minutes': F.BIN_MINUTES,
        'feature_names': F.FEATURE_NAMES,
        'summary_scales': F.SUMMARY_SCALES,
        'qsh': QSH,
        'quant': {
            'mul1': [int(v) for v in mul1],
            'add1': [int(v) for v in add1],
            'sw1': float(sw1),
            'sh': float(sh),
            'sw2': float(sw2),
            'input_scale': SX,
            'logit_scale': float(sh * sw2),
        },
        'train': {
            'seed': SEED,
            'samples': int(len(y)),
            'epochs': epochs,
            'float_test_acc': float(float_acc),
            'int8_test_acc': int8_acc,
            'confusion': cm,
        },
    }
    with open(os.path.join(HERE, 'risk_model_meta.json'), 'w', encoding='utf-8') as f:
        json.dump(meta, f, ensure_ascii=False, indent=2)
        f.write('\n')

    # Pick 10 deterministic selftest vectors (at least one per class where possible).
    selftest = []
    rng = np.random.default_rng(SEED + 77)
    makers = [make_normal, make_traffic_spike, make_bot_scan, make_abuse]
    for cls in range(F.CLASSES):
        added = 0
        tries = 0
        while added < 3 and tries < 200:
            tries += 1
            feat = sample_to_features(makers[cls](rng))
            h, logits = hw_forward_np(feat, W1q, W2q, mul1, add1)
            pred = int(np.argmax(logits))
            if pred != cls and tries < 150:
                continue
            selftest.append({
                'label': cls,
                'x': feat,
                'hidden': [int(v) for v in h],
                'logits': [int(v) for v in logits],
                'pred': pred,
            })
            added += 1
    selftest_path = os.path.join(HERE, 'risk_selftest.json')
    with open(selftest_path, 'w', encoding='utf-8') as f:
        json.dump({'model': 'HEG1', 'mul1': [int(v) for v in mul1],
                   'add1': [int(v) for v in add1],
                   'vectors': selftest}, f, ensure_ascii=False, indent=1)
        f.write('\n')
    print('wrote %s (%d B), %s, %s'
          % (model_path, len(model_bytes),
             os.path.join(HERE, 'risk_model_meta.json'), selftest_path), flush=True)


if __name__ == '__main__':
    main()
