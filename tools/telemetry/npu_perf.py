#!/usr/bin/env python3
# npu_perf.py -- PS Linux telemetry for the P2 NPU2 (32x64 INT8), VPU1,
# HDMA (AXI DMA), CPU and XADC.
#   --stream : emit one JSON line per sample, prefixed "@PM " (website PerfMon)
#   default  : compact text table, refreshed every interval
# Runs as hieq: /dev/mem is accessed through the setuid helper
# /usr/local/bin/hieq_edge_infer --status when direct /dev/mem is not readable.
import os, mmap, struct, time, json, sys, subprocess

NPU_BASE = 0x43C20000
DMA_BASE = 0x43C30000          # HDMA CSR (VPU1 CSRs are NPU_BASE + 0x800)
SLCR_BASE = 0xF8000000
XADC_BASE = 0xF8007000
HWSTAT = os.environ.get("HIEQ_HWSTAT", "/usr/local/bin/hieq_edge_infer")
NPU_HZ = 200.0e6               # fixed PL clock for NPU/VPU/DMA
DMA_HZ = 200.0e6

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
dma = mp(DMA_BASE)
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
    """Current P2 hardware snapshot: NPU2, VPU1 (NPU+0x800), HDMA."""
    if fd is not None and npu is not None and dma is not None:
        return {
            "npu_ok": True,
            "nid": r(npu, 0x000), "st": r(npu, 0x00C),
            "irq": r(npu, 0x010), "err": r(npu, 0x018),
            "jobs": r(npu, 0x028), "cyc": r(npu, 0x030),
            "feed": r(npu, 0x034),
            "ab": r(npu, 0x038), "wb": r(npu, 0x03C), "cb": r(npu, 0x040),
            "rb": r(npu, 0x044), "wr": r(npu, 0x048),
            "di": r(npu, 0x054), "dc": r(npu, 0x058),
            "vid": r(npu, 0x800), "vst": r(npu, 0x808),
            "virq": r(npu, 0x80C), "vcyc": r(npu, 0x830),
            "vin": r(npu, 0x834), "vout": r(npu, 0x838),
            "vjobs": r(npu, 0x83C), "verr": r(npu, 0x840),
            "did": r(dma, 0x000), "dgs": r(dma, 0x00C),
            "dirq": r(dma, 0x010),
            "ds0": r(dma, 0x024), "ds1": r(dma, 0x044),
            "dl0": r(dma, 0x030), "dl1": r(dma, 0x050),
            "dd0": r(dma, 0x034), "dd1": r(dma, 0x054),
            "dc0": r(dma, 0x038), "dc1": r(dma, 0x058),
            "f0": r(slcr, 0x170) if slcr else 0,
            "f1": r(slcr, 0x180) if slcr else 0,
            "thr1": r(slcr, 0x188) if slcr else 0,
            "pll": r(slcr, 0x10C) if slcr else 0,
            "iopll": r(slcr, 0x108) if slcr else 0,
        }
    # Non-root fallback: ask the setuid helper for the P2 identity/status.
    obj = hwstat()
    if obj:
        return {
            "npu_ok": True, "nid": int(obj.get("npu_id") or 0),
            "st": int(obj.get("status") or 0), "irq": 0,
            "err": int(obj.get("err") or 0), "jobs": 0,
            "cyc": 0, "feed": 0, "ab": 0, "wb": 0, "cb": 0,
            "rb": 0, "wr": 0, "di": 0, "dc": 0,
            "vid": int(obj.get("vpu_id") or 0),
            "vst": int(obj.get("vpu_status") or 0), "virq": 0,
            "vcyc": 0, "vin": 0, "vout": 0, "vjobs": 0, "verr": 0,
            "did": int(obj.get("dma_id") or 0),
            "dgs": int(obj.get("dma_gstatus") or 0), "dirq": 0, "ds0": 0, "ds1": 0,
            "dl0": 0, "dl1": 0, "dd0": 0, "dd1": 0, "dc0": 0, "dc1": 0,
            "f0": 0, "f1": 0, "thr1": 0, "pll": 0, "iopll": 0,
        }
    return {
        "npu_ok": False, "nid": 0, "st": 0, "irq": 0, "err": 0, "jobs": 0,
        "cyc": 0, "feed": 0, "ab": 0, "wb": 0, "cb": 0, "rb": 0, "wr": 0,
        "di": 0, "dc": 0, "vid": 0, "vst": 0, "virq": 0, "vcyc": 0,
        "vin": 0, "vout": 0, "vjobs": 0, "verr": 0,
        "did": 0, "dgs": 0, "dirq": 0, "ds0": 0, "ds1": 0,
        "dl0": 0, "dl1": 0, "dd0": 0, "dd1": 0, "dc0": 0, "dc1": 0,
        "f0": 0, "f1": 0, "thr1": 0, "pll": 0, "iopll": 0,
    }

def dma_speed_mbs(done, cyc):
    if not cyc or cyc <= 0:
        return 0.0
    return (done * DMA_HZ / cyc) / 1e6

prev = snap(); pt = time.monotonic(); prev_cpu = cpu_times()
last_temp = last_vint = last_vaux = last_vbram = None
busy_acc = 0.0; poll_tot = 0.0; tick_prev = time.monotonic()
while True:
    time.sleep(0.05)
    now = time.monotonic()
    tick_dt = max(0.0, now - tick_prev); tick_prev = now
    if npu is not None:
        # NPU stat_cycles resets on every batch start, so integrate the live
        # busy flag at 20 Hz over the output interval for a real duty cycle.
        poll_tot += tick_dt
        if r(npu, 0x00C) & 1:
            busy_acc += tick_dt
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
    if s["npu_ok"] and poll_tot > 0:
        nutil = min(100.0, 100.0 * busy_acc / poll_tot)
        freq = NPU_HZ / 1e6
        tops = (NPU_HZ * (nutil / 100.0)) * (32.0 * 64.0 * 2.0) / 1e12
    else:
        freq = NPU_HZ / 1e6 if s["npu_ok"] else 0.0
        nutil = 0.0; tops = 0.0
    busy_acc = 0.0; poll_tot = 0.0
    v_online = (s["vid"] == 0x56505531)
    d_online = (s["did"] == 0x48444D41)
    rec = {
        "hw": 1 if s["npu_ok"] else 0,
        "leg": 0,
        "nid": s["nid"],
        "pl": round(freq, 3), "nu": round(nutil, 3), "to": round(tops, 4),
        "st": s["st"], "ws": s["st"] & 1,
        "irq": s["irq"], "err": s["err"], "jobs": s["jobs"],
        "cyc": s["cyc"], "feed": s["feed"],
        "ab": s["ab"], "wb": s["wb"], "cb": s["cb"],
        "rb": s["rb"], "wr": s["wr"],
        "di": s["di"], "dc": s["dc"],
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
        "vid": s["vid"], "vst": s["vst"], "virq": s["virq"],
        "vcyc": s["vcyc"], "vin": s["vin"], "vout": s["vout"],
        "vjobs": s["vjobs"], "verr": s["verr"], "von": 1 if v_online else 0,
        "did": s["did"], "dgs": s["dgs"], "dirq": s["dirq"],
        "ds0": s["ds0"], "ds1": s["ds1"],
        "dl0": s["dl0"], "dl1": s["dl1"],
        "dd0": s["dd0"], "dd1": s["dd1"],
        "dc0": s["dc0"], "dc1": s["dc1"],
        "dsp0": round(dma_speed_mbs(s["dd0"], s["dc0"]), 1),
        "dsp1": round(dma_speed_mbs(s["dd1"], s["dc1"]), 1),
        "don": 1 if d_online else 0,
    }
    if stream:
        print("@PM " + json.dumps(rec, separators=(",", ":")), flush=True)
    else:
        print("NPU %5.1f%% @ %5.0fMHz %6.3f TOPS | VPU %s jobs %d | DMA %s H2D %5.1f D2H %5.1f MB/s | CPU %4.1f%% %4.0fMHz MEM %4.1f%% TEMP %sC | %s" % (
            nutil, freq, tops,
            ("on" if v_online else "off"), s["vjobs"],
            ("on" if d_online else "off"),
            rec["dsp0"], rec["dsp1"],
            cpup, cpu_mhz(), memp,
            ("%.1f" % last_temp) if last_temp is not None else " -- ",
            time.strftime("%H:%M:%S")), flush=True)
    prev = s; pt = now
