#!/usr/bin/env python3
# npu_perf.py -- PS Linux telemetry for the V4.3 NPU, MicroBlaze, CPU and XADC.
#   --stream : emit one JSON line per sample, prefixed "@PM " (website PerfMon)
#   default  : compact text table, refreshed every interval
# Runs as hieq: /dev/mem is accessed through the setuid helper
# /usr/local/bin/hieq_edge_infer --status when direct /dev/mem is not readable.
import os, mmap, struct, time, json, sys, subprocess

NPU_BASE = 0x43C00000
MBX_BASE = 0x43C10000
SLCR_BASE = 0xF8000000
XADC_BASE = 0xF8007000
HWSTAT = os.environ.get("HIEQ_HWSTAT", "/usr/local/bin/hieq_edge_infer")

interval = 0.5
if "--interval" in sys.argv:
    try:
        interval = max(0.1, float(sys.argv[sys.argv.index("--interval") + 1]))
    except Exception:
        pass
stream = "--stream" in sys.argv

try:
    fd = os.open("/dev/mem", os.O_RDWR | os.O_SYNC)
except PermissionError:
    fd = None
except Exception:
    fd = None
def mp(base):
    if fd is None:
        return None
    try:
        return mmap.mmap(fd, 4096, mmap.MAP_SHARED,
                         mmap.PROT_READ | mmap.PROT_WRITE, offset=base)
    except Exception:
        return None
npu = mp(NPU_BASE)
mbx = mp(MBX_BASE)
slcr = mp(SLCR_BASE)
xadc = mp(XADC_BASE)
helper_ok = [False]

def r(m, off):
    try:
        return struct.unpack_from("<I", m, off)[0]
    except Exception:
        return 0

def w(m, off, v):
    try:
        struct.pack_into("<I", m, off, v & 0xFFFFFFFF)
    except Exception:
        pass

def r64(m, lo, hi):
    while True:
        h0 = r(m, hi); l = r(m, lo); h1 = r(m, hi)
        if h0 == h1:
            return (h0 << 32) | l

def hwstat():
    try:
        out = subprocess.check_output([HWSTAT, "--status"], stderr=subprocess.DEVNULL, timeout=2)
        obj = json.loads(out.decode("utf-8", "replace").strip().splitlines()[-1])
        if isinstance(obj, dict) and obj.get("ok"):
            helper_ok[0] = True
            return obj
    except Exception:
        pass
    helper_ok[0] = False
    return None

if xadc is not None:
    cfg = r(xadc, 0x100)
    if not (cfg & 0x80000000):
        w(xadc, 0x100, cfg | 0x80000000)
        time.sleep(0.02)

def xadc_drain():
    last = None
    for _ in range(8):
        if r(xadc, 0x10C) & 0x0000F000:
            d = r(xadc, 0x114)
            last = (d >> 4) & 0xFFF
            time.sleep(0.0005)
        else:
            break
    return last

def xadc_raw(addr):
    if xadc is None:
        return None
    try:
        cmd = 0x04000000 | ((addr & 0x3FF) << 16)
        # PS-XADC returns the previous command's conversion on the next
        # write: issue twice, discard the first output, take the fresh one.
        xadc_drain()
        w(xadc, 0x110, cmd)
        time.sleep(0.0015)
        xadc_drain()
        w(xadc, 0x110, cmd)
        time.sleep(0.0015)
        for _ in range(50):
            if r(xadc, 0x10C) & 0x0000F000:
                d = r(xadc, 0x114)
                xadc_drain()
                return (d >> 4) & 0xFFF
            time.sleep(0.0005)
    except Exception:
        pass
    return None

def iio_num(name):
    try:
        with open('/sys/bus/iio/devices/iio:device0/' + name) as f:
            return float(f.read().strip())
    except Exception:
        return None

def iio_xadc():
    t = None
    raw = iio_num('in_temp0_raw')
    if raw is not None:
        scale = iio_num('in_temp0_scale')
        off = iio_num('in_temp0_offset')
        if scale is not None and off is not None:
            tv = (raw + off) * scale / 1000.0
        else:
            tv = raw * 503.975 / 4096.0 - 273.15
        if -50.0 < tv < 150.0:
            t = tv
    vs = {}
    for name, attr in (('vint', 'in_voltage0_vccint'),
                       ('vaux', 'in_voltage1_vccaux'),
                       ('vbram', 'in_voltage2_vccbram')):
        raw = iio_num(attr + '_raw')
        if raw is None:
            continue
        scale = iio_num(attr + '_scale')
        v = raw * scale / 1000.0 if scale is not None else raw * 3.0 / 4096.0
        if 0.3 < v < 3.0:
            vs[name] = v
    return t, vs

def cpu_times():
    try:
        p = open("/proc/stat").readline().split()
        return [int(x) for x in p[1:9]]
    except Exception:
        return None

def cpu_pct(prev, cur):
    if prev is None or cur is None:
        return 0.0
    d = [c - p for c, p in zip(cur, prev)]
    tot = sum(d)
    if tot <= 0:
        return 0.0
    return max(0.0, min(100.0, 100.0 * (tot - d[3] - d[4]) / tot))

def meminfo():
    out = {}
    try:
        for line in open("/proc/meminfo"):
            k, v = line.split(":", 1)
            out[k] = int(v.split()[0]) * 1024
    except Exception:
        pass
    return out

def cpu_mhz():
    try:
        return float(open("/sys/devices/system/cpu/cpu0/cpufreq/scaling_cur_freq").read().strip()) / 1000.0
    except Exception:
        try:
            for line in open("/proc/cpuinfo"):
                if line.lower().startswith("bogomips"):
                    return float(line.split(":", 1)[1]) * 2.0
        except Exception:
            pass
    return 0.0

def loadavg():
    try:
        return list(os.getloadavg())
    except Exception:
        return [0.0, 0.0, 0.0]

def uptime():
    try:
        return float(open("/proc/uptime").read().split()[0])
    except Exception:
        return 0.0

def snap():
    if fd is not None and npu is not None and mbx is not None:
        cyc = r(npu, 0x140); mac = r(npu, 0x144)
        leg = (cyc == 0xDEADBEEF or mac == 0xDEADBEEF)
        if leg:
            cyc = r(npu, 0x028); mac = r(npu, 0x024); op = r64(npu, 0x01C, 0x020)
        else:
            op = r64(npu, 0x148, 0x14C)
        return {
            "leg": leg, "cyc": cyc, "mac": mac, "op": op, "st": r(npu, 0x008),
            "kst": r(npu, 0x014), "stall": r(npu, 0x018),
            "run": r(npu, 0x034), "wc": r(npu, 0x064),
            "hb": r(mbx, 0x08), "ack": r(mbx, 0x04), "tel": r(mbx, 0x0C),
            "prog": r(mbx, 0x10), "last": r(mbx, 0x14), "magic": r(mbx, 0x18),
            "npuid": r(mbx, 0x1C), "head": r(mbx, 0x20), "tail": r(mbx, 0x24),
            "mst": r(mbx, 0x28), "busy": r(mbx, 0x2C), "total": r(mbx, 0x30),
            "jobs": r(mbx, 0x34),
            "f0": r(slcr, 0x170) if slcr else 0,
            "f1": r(slcr, 0x180) if slcr else 0,
            "thr1": r(slcr, 0x188) if slcr else 0,
            "pll": r(slcr, 0x10C) if slcr else 0,
            "iopll": r(slcr, 0x108) if slcr else 0,
        }
    h = hwstat()
    if not h:
        return {
            "leg": False, "cyc": 0, "mac": 0, "op": 0, "st": 0,
            "kst": 0, "stall": 0, "run": 0, "wc": 0,
            "hb": 0, "ack": 0, "tel": 0, "prog": 0, "last": 0, "magic": 0,
            "npuid": 0, "head": 0, "tail": 0, "mst": 0, "busy": 0, "total": 0,
            "jobs": 0, "f0": 0, "f1": 0, "thr1": 0, "pll": 0, "iopll": 0,
        }
    n = h.get("npu") or {}
    m = h.get("mb") or {}
    s = h.get("slcr") or {}
    cyc = int(n.get("perf_cycle") or 0)
    mac = int(n.get("perf_mac") or 0)
    leg = (cyc == 0xDEADBEEF or mac == 0xDEADBEEF)
    if leg:
        cyc = int(n.get("legacy_cyc") or 0)
        mac = int(n.get("legacy_mac") or 0)
        op = (int(n.get("legacy_op_hi") or 0) << 32) | int(n.get("legacy_op_lo") or 0)
    else:
        op = (int(n.get("perf_op_hi") or 0) << 32) | int(n.get("perf_op_lo") or 0)
    return {
        "leg": leg, "cyc": cyc, "mac": mac, "op": op,
        "st": int(n.get("status") or 0), "kst": int(n.get("kstep") or 0),
        "stall": int(n.get("stall") or 0), "run": int(n.get("run") or 0),
        "wc": int(n.get("wc") or 0),
        "hb": int(m.get("hb") or 0), "ack": int(m.get("ack") or 0),
        "tel": int(m.get("tel") or 0), "prog": int(m.get("prog") or 0),
        "last": int(m.get("last") or 0), "magic": int(m.get("magic") or 0),
        "npuid": int(m.get("npuid") or 0), "head": int(m.get("head") or 0),
        "tail": int(m.get("tail") or 0), "mst": int(m.get("status") or 0),
        "busy": int(m.get("busy") or 0), "total": int(m.get("total") or 0),
        "jobs": int(m.get("jobs") or 0),
        "f0": int(s.get("f0") or 0), "f1": int(s.get("f1") or 0),
        "thr1": int(s.get("thr1") or 0), "pll": int(s.get("pll") or 0),
        "iopll": int(s.get("iopll") or 0),
    }

prev = snap(); pt = time.monotonic(); prev_cpu = cpu_times()
last_temp = last_vint = last_vaux = last_vbram = None
while True:
    time.sleep(0.05)
    now = time.monotonic()
    if now - pt < interval:
        continue
    s = snap()
    ct = cpu_times()
    cpup = cpu_pct(prev_cpu, ct)
    prev_cpu = ct
    mi = meminfo()
    mtot = mi.get("MemTotal", 0); mav = mi.get("MemAvailable", 0)
    mused = max(0, mtot - mav)
    memp = 100.0 * mused / mtot if mtot else 0.0
    if xadc is not None:
        tr = xadc_raw(0); vir = xadc_raw(1); var = xadc_raw(2); vbr = xadc_raw(6)
        if tr is not None and tr >= 1000:
            last_temp = tr * 503.975 / 4096.0 - 273.15
        if vir is not None: last_vint = vir * 3.0 / 4096.0
        if var is not None: last_vaux = var * 3.0 / 4096.0
        if vbr is not None: last_vbram = vbr * 3.0 / 4096.0
    else:
        st, vs = iio_xadc()
        if st is not None: last_temp = st
        if 'vint' in vs: last_vint = vs['vint']
        if 'vaux' in vs: last_vaux = vs['vaux']
        if 'vbram' in vs: last_vbram = vs['vbram']
    la = loadavg(); up = uptime()
    dt = max(1e-6, now - pt)
    dcyc = (s["cyc"] - prev["cyc"]) & 0xFFFFFFFF
    dmac = (s["mac"] - prev["mac"]) & 0xFFFFFFFF
    dop = (s["op"] - prev["op"]) & 0xFFFFFFFFFFFFFFFF
    dh = (s["hb"] - prev["hb"]) & 0xFFFFFFFF
    dbu = (s["busy"] - prev["busy"]) & 0xFFFFFFFF
    dto = (s["total"] - prev["total"]) & 0xFFFFFFFF
    if s.get("leg"):
        # V4.2 legacy regs: 0x028 resets on every GEMM start, so freq/tops
        # cannot be measured; use last-run MAC active / run wall cycles for
        # a single-GEMM instantaneous utilization estimate.
        freq = 0.0; tops = 0.0
        run = s["run"]
        nutil = min(100.0, 100.0 * s["mac"] / run) if run else 0.0
    else:
        freq = (dcyc / dt) / 1e6 if dcyc else 0.0
        nutil = (100.0 * dmac / dcyc) if dcyc else 0.0
        if nutil > 100.0: nutil = 100.0
        tops = (2.0 * dop / dt) / 1e12
    mbutil = (100.0 * dbu / dto) if dto else -1.0
    if mbutil > 100.0: mbutil = 100.0
    rec = {
        "hw": 1 if (fd is not None or helper_ok[0]) else 0,
        "leg": 1 if s.get("leg") else 0,
        "pl": round(freq, 3), "nu": round(nutil, 3), "to": round(tops, 4),
        "st": s["st"], "ws": s["st"] & 1,
        "kst": s["kst"], "stall": s["stall"], "run": s["run"],
        "op": s["op"], "cyc": s["cyc"], "mac": s["mac"], "wc": s["wc"],
        "mo": 1 if s["magic"] == 0x4D420003 else 0,
        "mf": round(freq, 3),
        "mu": round(mbutil, 3) if mbutil >= 0 else -1,
        "mh": round(dh / dt, 1),
        "mst": s["mst"], "mprog": s["prog"], "mhead": s["head"],
        "mtail": s["tail"], "mack": s["ack"], "mlast": s["last"],
        "mjobs": s["jobs"], "mbcy": s["busy"], "mtcy": s["total"],
        "f0": s["f0"], "f1": s["f1"], "thr1": s["thr1"],
        "pll": s["pll"], "iopll": s["iopll"],
        "cpu": round(cpup, 1), "cpuf": round(cpu_mhz(), 1),
        "mem": round(memp, 1), "memu": round(mused / 1048576.0, 1),
        "memt": round(mtot / 1048576.0, 1),
        "temp": round(last_temp, 2) if last_temp is not None else None,
        "vint": round(last_vint, 3) if last_vint is not None else None,
        "vaux": round(last_vaux, 3) if last_vaux is not None else None,
        "vbram": round(last_vbram, 3) if last_vbram is not None else None,
        "l1": round(la[0], 2), "l5": round(la[1], 2), "l15": round(la[2], 2),
        "up": int(up),
    }
    if stream:
        print("@PM " + json.dumps(rec, separators=(",", ":")), flush=True)
    else:
        print("NPU %6.2f MHz util %5.1f%% %7.3f TOPS | MB %s util %s hb %5.1f/s | CPU %4.1f%% %4.0fMHz MEM %4.1f%% TEMP %sC | %s" % (
            freq, nutil, tops,
            "on" if rec["mo"] else "off",
            ("%5.1f%%" % mbutil) if mbutil >= 0 else "  n/a",
            dh / dt, cpup, cpu_mhz(), memp,
            ("%.1f" % last_temp) if last_temp is not None else " -- ",
            time.strftime("%H:%M:%S")), flush=True)
    prev = s; pt = now
