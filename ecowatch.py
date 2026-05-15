"""
EcoWatch — Real-time Power & Carbon Footprint Monitor
======================================================
Standalone desktop widget for Windows / macOS / Linux.

DATA SOURCES (priority order):
  1. LibreHardwareMonitor HTTP API  — run LHM, enable Options→Remote Web Server (port 8085)
  2. psutil                         — CPU %, memory, temps, battery
  3. WMI                            — Windows battery / CPU fallback
  4. Estimation model               — derived from CPU % + device profile

QUICKEST SETUP FOR REAL POWER DATA:
  1. Download LibreHardwareMonitor:
     https://github.com/LibreHardwareMonitor/LibreHardwareMonitor/releases
  2. Run it, then: Options → Remote Web Server → check "Run" (port 8085)
  3. Launch EcoWatch — it auto-detects LHM.

REQUIRED:
    pip install psutil

OPTIONAL:
    pip install wmi    # richer Windows battery info
"""

import sys
import os
import time
import threading
import json
import tkinter as tk
from tkinter import ttk, messagebox
from datetime import datetime
from collections import deque
import platform
import urllib.request

# ── Paths ──────────────────────────────────────────────────────────────
HOME_DIR   = os.path.expanduser("~")
DATA_FILE  = os.path.join(HOME_DIR, ".ecowatch_lifetime.json")
PREFS_FILE = os.path.join(HOME_DIR, ".ecowatch_prefs.json")

# ── Optional imports ───────────────────────────────────────────────────
try:
    import psutil
    HAS_PSUTIL = True
except ImportError:
    HAS_PSUTIL = False

try:
    import wmi as _wmi_mod
    HAS_WMI = True
except ImportError:
    HAS_WMI = False

# ── GPU data sources ───────────────────────────────────────────────────
# pynvml: NVIDIA Python bindings (pip install pynvml)
HAS_PYNVML = False
try:
    import pynvml
    pynvml.nvmlInit()
    HAS_PYNVML = True
except Exception:
    pass

# nvidia-smi: ships with every NVIDIA driver — no install needed
import subprocess as _sp
HAS_NVIDIASMI = False
try:
    _r = _sp.run(
        ['nvidia-smi', '--query-gpu=name', '--format=csv,noheader'],
        capture_output=True, text=True, timeout=3)
    if _r.returncode == 0 and _r.stdout.strip():
        HAS_NVIDIASMI = True
except Exception:
    pass

# AMD via rocm-smi (Linux) or WMI video controller (Windows fallback)
HAS_ROCMSMI = False
try:
    _r = _sp.run(['rocm-smi', '--showuse'], capture_output=True, text=True, timeout=3)
    if _r.returncode == 0:
        HAS_ROCMSMI = True
except Exception:
    pass

def _read_nvidia_smi():
    """
    Query nvidia-smi for per-GPU: name, load%, power W, temp C, mem used/total MB.
    Returns a list of dicts, one per GPU.
    """
    fields = 'index,name,utilization.gpu,power.draw,temperature.gpu,memory.used,memory.total,fan.speed'
    try:
        r = _sp.run(
            ['nvidia-smi',
             f'--query-gpu={fields}',
             '--format=csv,noheader,nounits'],
            capture_output=True, text=True, timeout=3)
        if r.returncode != 0:
            return []
        gpus = []
        for line in r.stdout.strip().splitlines():
            parts = [p.strip() for p in line.split(',')]
            if len(parts) < 8:
                continue
            def fv(s):
                try: return float(s)
                except: return 0.0
            gpus.append({
                'index':    int(fv(parts[0])),
                'name':     parts[1],
                'load_pct': fv(parts[2]),
                'power_w':  fv(parts[3]),
                'temp_c':   fv(parts[4]),
                'mem_used': fv(parts[5]),
                'mem_total':fv(parts[6]),
                'fan_pct':  fv(parts[7]) if parts[7] not in ('N/A','[N/A]') else 0.0,
            })
        return gpus
    except Exception:
        return []

def _read_pynvml():
    """Read GPU data via pynvml (faster than subprocess, same data)."""
    gpus = []
    try:
        count = pynvml.nvmlDeviceGetCount()
        for i in range(count):
            h = pynvml.nvmlDeviceGetHandleByIndex(i)
            name    = pynvml.nvmlDeviceGetName(h)
            if isinstance(name, bytes): name = name.decode()
            util    = pynvml.nvmlDeviceGetUtilizationRates(h)
            temp    = pynvml.nvmlDeviceGetTemperature(h, pynvml.NVML_TEMPERATURE_GPU)
            mem     = pynvml.nvmlDeviceGetMemoryInfo(h)
            try:
                power = pynvml.nvmlDeviceGetPowerUsage(h) / 1000.0  # mW → W
            except Exception:
                power = 0.0
            try:
                fan = pynvml.nvmlDeviceGetFanSpeed(h)
            except Exception:
                fan = 0.0
            gpus.append({
                'index':    i,
                'name':     name,
                'load_pct': float(util.gpu),
                'power_w':  power,
                'temp_c':   float(temp),
                'mem_used': mem.used / 1e6,
                'mem_total':mem.total / 1e6,
                'fan_pct':  float(fan),
            })
    except Exception:
        pass
    return gpus

def _read_rocm_smi():
    """Basic AMD GPU load via rocm-smi (Linux)."""
    gpus = []
    try:
        r = _sp.run(['rocm-smi', '--showuse', '--showtemp', '--showpower', '--csv'],
                    capture_output=True, text=True, timeout=3)
        for i, line in enumerate(r.stdout.strip().splitlines()[1:]):
            parts = [p.strip() for p in line.split(',')]
            def fv(s):
                try: return float(s.replace('%','').strip())
                except: return 0.0
            if len(parts) >= 3:
                gpus.append({
                    'index': i, 'name': f'AMD GPU {i}',
                    'load_pct': fv(parts[1]) if len(parts) > 1 else 0.0,
                    'power_w':  fv(parts[2]) if len(parts) > 2 else 0.0,
                    'temp_c':   fv(parts[3]) if len(parts) > 3 else 0.0,
                    'mem_used': 0.0, 'mem_total': 0.0, 'fan_pct': 0.0,
                })
    except Exception:
        pass
    return gpus

def read_all_gpus():
    """
    Returns list of GPU dicts from the best available source.
    Each dict: index, name, load_pct, power_w, temp_c, mem_used, mem_total, fan_pct
    """
    if HAS_PYNVML:
        gpus = _read_pynvml()
        if gpus: return gpus
    if HAS_NVIDIASMI:
        gpus = _read_nvidia_smi()
        if gpus: return gpus
    if HAS_ROCMSMI:
        gpus = _read_rocm_smi()
        if gpus: return gpus
    return []

# Detect GPU source label
if HAS_PYNVML:
    GPU_SOURCE = 'pynvml'
elif HAS_NVIDIASMI:
    GPU_SOURCE = 'nvidia-smi'
elif HAS_ROCMSMI:
    GPU_SOURCE = 'rocm-smi'
else:
    GPU_SOURCE = 'none'

# ── LibreHardwareMonitor HTTP API ──────────────────────────────────────
LHM_HTTP_URL = "http://localhost:8085/data.json"
HAS_LHM_HTTP = False

def _probe_lhm():
    global HAS_LHM_HTTP
    try:
        resp = urllib.request.urlopen(LHM_HTTP_URL, timeout=1)
        data = json.loads(resp.read().decode())
        if "Children" in data:
            HAS_LHM_HTTP = True
    except Exception:
        pass

_probe_lhm()

def _lhm_fetch():
    out = {}
    try:
        resp = urllib.request.urlopen(LHM_HTTP_URL, timeout=1)
        root = json.loads(resp.read().decode())
    except Exception:
        return out

    def parse_float(s):
        try:
            return float(str(s).replace(",", ".").split(" ")[0])
        except Exception:
            return None

    def walk(node, ancestry=""):
        name  = node.get("Text", "").lower()
        val_s = node.get("Value", "")
        stype = node.get("SensorType", "").lower()
        path  = ancestry + "/" + name
        v = parse_float(val_s)
        if v is not None and v > 0:
            pl = path.lower()
            if "cpu" in pl and "power" in stype and ("package" in name or "total" in name):
                out.setdefault("cpu_power_w", v)
            if "cpu" in pl and "load" in stype and ("total" in name or "cpu load" == name):
                out.setdefault("cpu_load_pct", v)
            if "cpu" in pl and "temperature" in stype and ("package" in name or "tdie" in name or "tctl" in name):
                out.setdefault("cpu_temp_c", v)
            if "gpu" in pl and "power" in stype and v < 600:
                out["gpu_power_w"] = out.get("gpu_power_w", 0) + v
            if "gpu" in pl and "load" in stype and "core" in name:
                out.setdefault("gpu_load_pct", v)
            if "gpu" in pl and "temperature" in stype and "core" in name and v < 120:
                out.setdefault("gpu_temp_c", v)
            if "battery" in pl and "level" in stype and "charge" in name and v <= 100:
                out.setdefault("battery_pct", v)
            if "battery" in pl and "power" in stype and v < 200:
                out.setdefault("battery_power_w", v)
        for child in node.get("Children", []):
            walk(child, path)

    walk(root)
    return out

# ── Presets ────────────────────────────────────────────────────────────
GRID_PRESETS = {
    "US Average":   0.233,
    "New England":  0.145,
    "California":   0.198,
    "Texas":        0.391,
    "UK":           0.233,
    "France":       0.082,
    "Germany":      0.350,
    "Norway":       0.029,
    "Australia":    0.475,
    "India":        0.490,
    "Poland":       0.708,
    "Canada":       0.130,
    "Brazil":       0.074,
    "China":        0.581,
}

DEVICE_PRESETS = {
    "Laptop (avg)":  {"tdp": 35,  "idle_w": 8,  "max_w": 65},
    "Ultrabook":     {"tdp": 15,  "idle_w": 5,  "max_w": 28},
    "Workstation":   {"tdp": 65,  "idle_w": 25, "max_w": 150},
    "Desktop (avg)": {"tdp": 120, "idle_w": 40, "max_w": 250},
    "Gaming PC":     {"tdp": 300, "idle_w": 80, "max_w": 550},
    "Mac mini":      {"tdp": 25,  "idle_w": 6,  "max_w": 45},
    "Mac Studio":    {"tdp": 45,  "idle_w": 10, "max_w": 90},
    "iMac":          {"tdp": 60,  "idle_w": 18, "max_w": 95},
    "Server (1U)":   {"tdp": 200, "idle_w": 60, "max_w": 400},
}

# ── Colours ────────────────────────────────────────────────────────────
C = {
    "bg":     "#0a0c12",
    "bg2":    "#10131c",
    "bg3":    "#181c28",
    "border": "#1f2433",
    "text":   "#dde1ed",
    "muted":  "#555e78",
    "green":  "#4ade80",
    "amber":  "#fbbf24",
    "blue":   "#60a5fa",
    "coral":  "#f87171",
    "purple": "#a78bfa",
    "teal":   "#2dd4bf",
}

_sys = platform.system()
FONT_MONO    = ("Courier New", 10)
FONT_MONO_LG = ("Courier New", 18, "bold")
FONT_MONO_SM = ("Courier New", 8)
FONT_SANS    = ("Segoe UI", 9)    if _sys == "Windows" else \
               ("SF Pro Text", 9) if _sys == "Darwin"  else \
               ("DejaVu Sans", 9)
FONT_SANS_SM   = (FONT_SANS[0], 8)
FONT_SANS_BOLD = (FONT_SANS[0], 9, "bold")


# ══════════════════════════════════════════════════════════════════════
#  Settings persistence
# ══════════════════════════════════════════════════════════════════════
_PREFS_DEFAULTS = {
    "grid_key":   "US Average",
    "device_key": "Laptop (avg)",
    "opacity":    88,
    "pos_x":      -1,
    "pos_y":      -1,
}

def load_prefs():
    try:
        with open(PREFS_FILE) as f:
            stored = json.load(f)
        prefs = dict(_PREFS_DEFAULTS)
        prefs.update({k: stored[k] for k in _PREFS_DEFAULTS if k in stored})
        return prefs
    except Exception:
        return dict(_PREFS_DEFAULTS)

def save_prefs(prefs: dict):
    try:
        with open(PREFS_FILE, "w") as f:
            json.dump(prefs, f, indent=2)
    except Exception as e:
        print(f"[EcoWatch] prefs save error: {e}")


# ══════════════════════════════════════════════════════════════════════
#  Hardware Monitor
# ══════════════════════════════════════════════════════════════════════
class HardwareMonitor:
    def __init__(self):
        self.lock  = threading.Lock()
        self._data = {}
        if HAS_PSUTIL:
            psutil.cpu_percent(interval=None)

    def read(self):
        with self.lock:
            return dict(self._data)

    def update(self):
        data = {}
        if HAS_LHM_HTTP:
            data.update(_lhm_fetch())
        if HAS_PSUTIL:
            data.update(self._read_psutil(data))
        if HAS_WMI and _sys == "Windows":
            data.update(self._read_wmi(data))
        # GPU — always attempt; sources auto-fallback
        data.update(self._read_gpu(data))
        data["ts"] = time.time()
        with self.lock:
            self._data = data

    def _read_gpu(self, existing):
        """
        Reads all GPUs and stores:
          gpu_list          — list of per-GPU dicts (full detail)
          gpu_load_pct      — primary GPU load %  (for bar/estimator)
          gpu_power_w       — primary GPU watts
          gpu_temp_c        — primary GPU temp
          gpu_mem_used_mb   — primary GPU VRAM used
          gpu_mem_total_mb  — primary GPU VRAM total
          gpu_count         — number of GPUs found
        LHM already filled gpu_load_pct / gpu_power_w / gpu_temp_c if running —
        we only fill what's still missing.
        """
        d = {}
        try:
            gpus = read_all_gpus()
            if not gpus:
                return d
            d['gpu_list']  = gpus
            d['gpu_count'] = len(gpus)
            # Primary GPU = index 0 (highest load if multiple)
            primary = max(gpus, key=lambda g: g['load_pct'])
            if 'gpu_load_pct' not in existing:
                d['gpu_load_pct']  = primary['load_pct']
            if 'gpu_power_w' not in existing:
                d['gpu_power_w']   = primary['power_w']
            if 'gpu_temp_c' not in existing:
                d['gpu_temp_c']    = primary['temp_c']
            d['gpu_mem_used_mb']  = primary['mem_used']
            d['gpu_mem_total_mb'] = primary['mem_total']
            d['gpu_fan_pct']      = primary['fan_pct']
            d['gpu_name']         = primary['name']
        except Exception as e:
            print(f'[GPU] {e}')
        return d

    def _read_psutil(self, existing):
        d = {}
        try:
            if "cpu_load_pct" not in existing:
                d["cpu_load_pct"] = psutil.cpu_percent(interval=0.2)
            mem = psutil.virtual_memory()
            d["mem_pct"]      = mem.percent
            d["mem_total_gb"] = mem.total / 1e9
            freq = psutil.cpu_freq()
            d["cpu_freq_mhz"] = freq.current if freq else 0
            if hasattr(psutil, "sensors_temperatures"):
                try:
                    temps = psutil.sensors_temperatures()
                    for key in ("coretemp", "cpu_thermal", "k10temp", "zenpower"):
                        if key in temps and temps[key]:
                            highs = [t.current for t in temps[key] if t.current]
                            if highs and "cpu_temp_c" not in existing:
                                d["cpu_temp_c"] = max(highs)
                            break
                except Exception:
                    pass
            if hasattr(psutil, "sensors_battery"):
                bat = psutil.sensors_battery()
                if bat:
                    d["battery_pct"]      = bat.percent
                    d["battery_charging"] = bat.power_plugged
        except Exception as e:
            print(f"[psutil] {e}")
        return d

    def _read_wmi(self, existing):
        d = {}
        try:
            w = _wmi_mod.WMI(namespace="root/cimv2")
            for bat in w.Win32_Battery():
                if "battery_pct" not in existing:
                    d["battery_pct"] = bat.EstimatedChargeRemaining
                d["battery_charging"] = (bat.BatteryStatus == 2)
            if "cpu_load_pct" not in existing:
                for cpu in w.Win32_Processor():
                    d["cpu_load_pct"] = cpu.LoadPercentage
        except Exception as e:
            print(f"[WMI] {e}")
        return d


# ══════════════════════════════════════════════════════════════════════
#  Power Estimator
# ══════════════════════════════════════════════════════════════════════
class PowerEstimator:
    def __init__(self, profile: dict):
        self.profile = profile

    def estimate(self, hw: dict) -> dict:
        cpu_load = hw.get("cpu_load_pct", 0) / 100.0
        gpu_load = hw.get("gpu_load_pct", 0) / 100.0
        mem_pct  = hw.get("mem_pct", 50) / 100.0

        if "cpu_power_w" in hw:
            cpu_w  = hw["cpu_power_w"]
            gpu_w  = hw.get("gpu_power_w", 0)
            rest_w = self.profile["idle_w"] * 0.4 + mem_pct * 5
            return {"total_w": cpu_w + gpu_w + rest_w,
                    "cpu_w": cpu_w, "gpu_w": gpu_w, "rest_w": rest_w,
                    "source": "LHM sensors"}

        if "battery_power_w" in hw:
            total_w = hw["battery_power_w"]
            cpu_w   = total_w * (0.35 + 0.45 * cpu_load)
            gpu_w   = total_w * (0.10 + 0.30 * gpu_load)
            rest_w  = max(0, total_w - cpu_w - gpu_w)
            return {"total_w": total_w, "cpu_w": cpu_w, "gpu_w": gpu_w,
                    "rest_w": rest_w, "source": "Battery sensor"}

        p      = self.profile
        cpu_w  = p["idle_w"] * 0.25 + p["tdp"] * (cpu_load ** 0.8)
        gpu_w  = 0
        if "gpu_load_pct" in hw:
            gt  = max(0, p["max_w"] - p["tdp"] - p["idle_w"])
            gpu_w = gt * 0.10 + gt * 0.90 * (gpu_load ** 0.85)
        mem_w  = hw.get("mem_total_gb", 8) * 0.2 + mem_pct * 2
        rest_w = (5 if p["max_w"] < 100 else 15) + 3 + mem_w
        total_w = max(p["idle_w"] * 0.8, min(cpu_w + gpu_w + rest_w, p["max_w"]))
        return {"total_w": total_w, "cpu_w": cpu_w, "gpu_w": gpu_w,
                "rest_w": rest_w,
                "source": "psutil estimate" if HAS_PSUTIL else "fallback model"}


# ══════════════════════════════════════════════════════════════════════
#  Lifetime Store
# ══════════════════════════════════════════════════════════════════════
class LifetimeStore:
    @staticmethod
    def _blank():
        return {"total_sec": 0.0, "total_wh": 0.0, "total_co2_g": 0.0,
                "sessions": 0, "w_sum": 0.0, "w_samples": 0,
                "first_seen": datetime.now().isoformat()}

    def __init__(self):
        self.path = DATA_FILE
        self.data = self._load()

    def _load(self):
        try:
            with open(self.path) as f:
                d = json.load(f)
            if "total_sec" in d:
                return d
        except Exception:
            pass
        return LifetimeStore._blank()

    def save(self):
        try:
            with open(self.path, "w") as f:
                json.dump(self.data, f, indent=2)
        except Exception as e:
            print(f"[LifetimeStore] {e}")

    def accrue(self, dt_sec, power_w, co2_g_s):
        d = self.data
        d["total_sec"]   += dt_sec
        d["total_wh"]    += power_w * dt_sec / 3600
        d["total_co2_g"] += co2_g_s * dt_sec
        d["w_sum"]       += power_w
        d["w_samples"]   += 1

    def reset(self):
        self.data = LifetimeStore._blank()
        self.save()

    @property
    def avg_w(self):
        n = self.data["w_samples"]
        return self.data["w_sum"] / n if n else 0.0

    def co2_equiv(self):
        g = self.data["total_co2_g"]
        if g < 5:    return f"≈ breathing for {g/0.2:.0f} min"
        if g < 100:  return f"≈ charging a phone {g/5:.1f}×"
        if g < 2000: return f"≈ {g/170:.2f} km driven by car"
        return             f"≈ {g/1000:.2f} kg CO₂  ({g/170:.1f} km by car)"


# ══════════════════════════════════════════════════════════════════════
#  Custom Opacity Slider
#  The track renders a real transparency gradient (checkerboard on the
#  left fading into a solid green fill on the right) so the slider
#  visually shows what each opacity level looks like.
# ══════════════════════════════════════════════════════════════════════
class OpacitySlider(tk.Canvas):
    H     = 18
    THUMB = 12

    def __init__(self, parent, value=88, callback=None, **kw):
        super().__init__(parent, height=self.H, highlightthickness=0,
                         bg=C["bg"], **kw)
        self._val      = max(20, min(98, int(value)))
        self._cb       = callback
        self._dragging = False
        self.bind("<Configure>",       lambda e: self._redraw())
        self.bind("<ButtonPress-1>",   self._on_press)
        self.bind("<B1-Motion>",       self._on_drag)
        self.bind("<ButtonRelease-1>", self._on_release)

    @property
    def value(self):
        return self._val

    def set(self, v):
        self._val = max(20, min(98, int(v)))
        self._redraw()

    # fraction 0..1 within the 20..98 range
    def _frac(self):
        return (self._val - 20) / 78.0

    def _redraw(self):
        self.delete("all")
        W = self.winfo_width()
        if W < 4:
            return
        H   = self.H
        pad = self.THUMB // 2 + 2
        tw  = W - pad * 2          # usable track pixels

        # ── background: checkerboard (left=transparent) → solid (right) ──
        sq = 4                     # checker square size
        ty = H // 2               # track centre y
        t0 = ty - 3               # track top
        t1 = ty + 3               # track bottom

        # draw checker squares across full track area
        for xi in range(0, tw, sq):
            for yi_idx in range(2):
                shade = "#222638" if (xi // sq + yi_idx) % 2 == 0 else "#161929"
                self.create_rectangle(
                    pad + xi,       t0 + yi_idx * sq,
                    pad + xi + sq,  t0 + (yi_idx + 1) * sq,
                    fill=shade, outline="")

        # overlay a gradient strip: left = very dark (transparent look),
        # right = solid widget background colour
        steps = max(1, tw)
        for xi in range(steps):
            frac = xi / steps
            # alpha blended: from near-black to the widget bg
            r = int(0x0a + frac * (0x4a - 0x0a))   # 10 → 74
            g = int(0x0c + frac * (0xde - 0x0c))   # 12 → 222
            b = int(0x12 + frac * (0x80 - 0x12))   # 18 → 128
            self.create_line(pad + xi, t0, pad + xi, t1,
                             fill=f"#{r:02x}{g:02x}{b:02x}")

        # ── filled portion (bright green up to thumb) ──────────────────
        fill_x = pad + int(tw * self._frac())
        if fill_x > pad:
            # draw green fill with slight opacity gradient
            for xi in range(0, fill_x - pad):
                frac = xi / max(1, tw)
                r = int(0x1a + frac * (0x4a - 0x1a))
                g = int(0x8a + frac * (0xde - 0x8a))
                b = int(0x40 + frac * (0x60 - 0x40))
                self.create_line(pad + xi, t0, pad + xi, t1,
                                 fill=f"#{r:02x}{g:02x}{b:02x}")

        # ── track border ──────────────────────────────────────────────
        self.create_rectangle(pad, t0, pad + tw, t1,
                              outline=C["border"], fill="")

        # ── thumb ──────────────────────────────────────────────────────
        tx   = pad + int(tw * self._frac())
        half = self.THUMB // 2
        self.create_oval(tx - half, ty - half,
                         tx + half, ty + half,
                         fill=C["text"], outline=C["border"], width=1,
                         tags="thumb")

        # ── percentage label inside thumb ──────────────────────────────
        self.create_text(tx, ty, text=f"{self._val}",
                         font=("Courier New", 6), fill=C["bg"],
                         tags="thumb_lbl")

    def _x_to_val(self, x):
        W   = self.winfo_width()
        pad = self.THUMB // 2 + 2
        tw  = W - pad * 2
        frac = max(0.0, min(1.0, (x - pad) / max(1, tw)))
        return int(20 + frac * 78)

    def _on_press(self, e):
        self._dragging = True
        self._update(e.x)

    def _on_drag(self, e):
        if self._dragging:
            self._update(e.x)

    def _on_release(self, e):
        self._dragging = False

    def _update(self, x):
        self._val = self._x_to_val(x)
        self._redraw()
        if self._cb:
            self._cb(self._val)


# ══════════════════════════════════════════════════════════════════════
#  Main Application
# ══════════════════════════════════════════════════════════════════════
class EcoWatchApp:
    WIDGET_W    = 330
    TICK_MS     = 1000
    HW_INTERVAL = 1.5

    def __init__(self):
        self.root  = tk.Tk()
        self.prefs = load_prefs()

        # Restore saved settings
        self.grid_key    = self.prefs["grid_key"]
        self.device_key  = self.prefs["device_key"]
        self.device_prof = DEVICE_PRESETS.get(
            self.device_key, DEVICE_PRESETS["Laptop (avg)"])
        self._alpha      = self.prefs["opacity"]   # int 20–98

        self._setup_window()

        self.monitor   = HardwareMonitor()
        self.estimator = PowerEstimator(self.device_prof)
        self.store     = LifetimeStore()
        self.store.data["sessions"] = self.store.data.get("sessions", 0) + 1
        self.store.save()

        self.session_wh    = 0.0
        self.session_co2_g = 0.0
        self.last_tick_t   = time.time()
        self.spark_data    = deque([0.0] * 60, maxlen=60)

        self._tab           = "current"
        self._settings_open = False
        self._minimized     = False
        self._drag_x        = 0
        self._drag_y        = 0
        self._tick_count    = 0

        self._build_ui()
        self._start_hw_thread()
        self._tick()

    # ── Window ────────────────────────────────────────────────────────
    def _setup_window(self):
        self.root.title("EcoWatch")
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", True)
        self.root.attributes("-alpha", self._alpha / 100)
        self.root.configure(bg=C["bg"])
        self.root.resizable(False, False)

        self.root.update_idletasks()
        sw = self.root.winfo_screenwidth()
        px = self.prefs["pos_x"]
        py = self.prefs["pos_y"]
        if px < 0 or py < 0:
            px = sw - self.WIDGET_W - 60
            py = 60
        self.root.geometry(f"+{px}+{py}")

    def _save_window_pos(self):
        self.prefs["pos_x"] = self.root.winfo_x()
        self.prefs["pos_y"] = self.root.winfo_y()

    # ── UI build ──────────────────────────────────────────────────────
    def _build_ui(self):
        self.main_frame = tk.Frame(self.root, bg=C["bg"],
                                   highlightbackground=C["border"],
                                   highlightthickness=1)
        self.main_frame.pack(fill=tk.BOTH, expand=True)
        self._build_titlebar()
        self._build_body()

    def _build_titlebar(self):
        tb = tk.Frame(self.main_frame, bg=C["bg2"], height=38)
        tb.pack(fill=tk.X)
        tb.pack_propagate(False)
        self._titlebar = tb

        left = tk.Frame(tb, bg=C["bg2"])
        left.pack(side=tk.LEFT, padx=(12, 0))

        self._dot = tk.Canvas(left, width=8, height=8, bg=C["bg2"],
                              highlightthickness=0)
        self._dot.pack(side=tk.LEFT, pady=14)
        self._dot.create_oval(1, 1, 7, 7, fill=C["green"], outline="", tags="dot")

        tk.Label(left, text="ECOWATCH", font=("Courier New", 8),
                 fg=C["muted"], bg=C["bg2"]).pack(side=tk.LEFT, padx=(6, 0))

        self._src_lbl = tk.Label(tb, text="", font=FONT_SANS_SM,
                                 fg=C["muted"], bg=C["bg2"])
        self._src_lbl.pack(side=tk.RIGHT, padx=(0, 8))

        for sym, cmd in [("×", self._on_close),
                          ("–", self._toggle_minimize),
                          ("⚙", self._toggle_settings)]:
            b = tk.Label(tb, text=sym, font=(FONT_SANS[0], 11),
                         fg=C["muted"], bg=C["bg2"], cursor="hand2",
                         padx=6, pady=8)
            b.pack(side=tk.RIGHT)
            b.bind("<Enter>",    lambda e, w=b: w.config(fg=C["text"]))
            b.bind("<Leave>",    lambda e, w=b: w.config(fg=C["muted"]))
            b.bind("<Button-1>", lambda e, f=cmd: f())

        for widget in (tb, left):
            widget.bind("<ButtonPress-1>", self._drag_start)
            widget.bind("<B1-Motion>",     self._drag_motion)

    def _build_body(self):
        self._body = tk.Frame(self.main_frame, bg=C["bg"])
        self._body.pack(fill=tk.BOTH, padx=10, pady=(6, 10))
        self._build_settings_panel()
        self._build_tabs()
        self._build_current_panel()
        self._build_lifetime_panel()
        self._build_opacity_row()
        self._show_tab("current")

    def _build_settings_panel(self):
        self._settings_frame = tk.Frame(self._body, bg=C["bg"])

        tk.Label(self._settings_frame, text="GRID CARBON INTENSITY",
                 font=FONT_SANS_SM, fg=C["muted"], bg=C["bg"]).grid(
                 row=0, column=0, sticky="w", pady=(4, 2))

        self._grid_var = tk.StringVar(value=self.grid_key)
        grid_cb = ttk.Combobox(self._settings_frame, textvariable=self._grid_var,
                               values=list(GRID_PRESETS.keys()),
                               state="readonly", width=26)
        grid_cb.grid(row=1, column=0, sticky="ew", pady=(0, 8))
        grid_cb.bind("<<ComboboxSelected>>", self._on_grid_change)

        tk.Label(self._settings_frame, text="DEVICE TYPE",
                 font=FONT_SANS_SM, fg=C["muted"], bg=C["bg"]).grid(
                 row=2, column=0, sticky="w", pady=(0, 2))

        self._device_var = tk.StringVar(value=self.device_key)
        dev_cb = ttk.Combobox(self._settings_frame, textvariable=self._device_var,
                              values=list(DEVICE_PRESETS.keys()),
                              state="readonly", width=26)
        dev_cb.grid(row=3, column=0, sticky="ew", pady=(0, 8))
        dev_cb.bind("<<ComboboxSelected>>", self._on_device_change)

        # Data source status
        src_box = tk.Frame(self._settings_frame, bg=C["bg3"], padx=8, pady=6)
        src_box.grid(row=4, column=0, sticky="ew", pady=(0, 8))

        def src_row(label, state):
            color = {"active": C["green"], "warn": C["amber"],
                     "inactive": C["muted"]}[state]
            sym   = {"active": "●", "warn": "⚠", "inactive": "○"}[state]
            tk.Label(src_box, text=f"{sym}  {label}", font=FONT_SANS_SM,
                     fg=color, bg=C["bg3"]).pack(anchor="w")

        if HAS_LHM_HTTP:
            src_row("LHM web server :8085", "active")
        else:
            src_row("LHM not connected", "inactive")
            tk.Label(src_box, text="  Run LHM → Options → Remote Web Server",
                     font=FONT_SANS_SM, fg=C["muted"], bg=C["bg3"],
                     wraplength=260, justify=tk.LEFT).pack(anchor="w")

        src_row("psutil",        "active"   if HAS_PSUTIL  else "warn")
        src_row("WMI (Windows)", "active"   if HAS_WMI     else "inactive")

        # GPU source row
        gpu_labels = {"pynvml": "NVIDIA GPU (pynvml)",
                      "nvidia-smi": "NVIDIA GPU (nvidia-smi)",
                      "rocm-smi":   "AMD GPU (rocm-smi)",
                      "none":        "GPU: not detected"}
        gpu_state  = "active" if GPU_SOURCE != "none" else "inactive"
        src_row(gpu_labels.get(GPU_SOURCE, GPU_SOURCE), gpu_state)
        if GPU_SOURCE == "none":
            tk.Label(src_box,
                     text="  NVIDIA: driver already includes nvidia-smi\n  AMD: install ROCm drivers",
                     font=FONT_SANS_SM, fg=C["muted"], bg=C["bg3"],
                     wraplength=260, justify=tk.LEFT).pack(anchor="w")

        if not HAS_PSUTIL:
            tk.Label(src_box, text="  ➜  pip install psutil",
                     font=FONT_SANS_SM, fg=C["amber"], bg=C["bg3"]).pack(anchor="w")

        tk.Button(self._settings_frame, text="↺  Reset lifetime data",
                  font=FONT_SANS, fg=C["coral"], bg=C["bg3"],
                  activeforeground=C["text"], activebackground=C["bg2"],
                  relief=tk.FLAT, cursor="hand2",
                  command=self._reset_lifetime).grid(
                  row=5, column=0, sticky="ew", pady=(4, 4))

    def _build_tabs(self):
        self._tab_frame = tk.Frame(self._body, bg=C["bg3"])
        self._tab_frame.pack(fill=tk.X, pady=(0, 8))
        self._tab_btns = {}
        for label, key in [("Current", "current"), ("Lifetime", "lifetime")]:
            b = tk.Label(self._tab_frame, text=label, font=FONT_SANS_BOLD,
                         fg=C["muted"], bg=C["bg3"], cursor="hand2",
                         padx=12, pady=5)
            b.pack(side=tk.LEFT, expand=True, fill=tk.X)
            b.bind("<Button-1>", lambda e, k=key: self._show_tab(k))
            self._tab_btns[key] = b

    def _build_current_panel(self):
        self._current_frame = tk.Frame(self._body, bg=C["bg"])

        grid = tk.Frame(self._current_frame, bg=C["bg"])
        grid.pack(fill=tk.X, pady=(0, 8))
        self._stat_labels = {}
        stats = [
            ("total_w",     "POWER DRAW",    "Watts",     C["green"]),
            ("co2_rate",    "CO₂ RATE",      "g / hour",  C["amber"]),
            ("session_wh",  "SESSION ENERGY","Wh",        C["blue"]),
            ("session_co2", "SESSION CO₂",   "grams CO₂", C["coral"]),
        ]
        for i, (key, label, unit, color) in enumerate(stats):
            r, c = divmod(i, 2)
            card = tk.Frame(grid, bg=C["bg3"], padx=10, pady=8)
            card.grid(row=r, column=c, padx=(0, 4 if c == 0 else 0),
                      pady=(0, 4), sticky="nsew")
            grid.columnconfigure(c, weight=1)
            tk.Label(card, text=label, font=FONT_SANS_SM,
                     fg=C["muted"], bg=C["bg3"]).pack(anchor="w")
            vl = tk.Label(card, text="—", font=FONT_MONO_LG,
                          fg=color, bg=C["bg3"])
            vl.pack(anchor="w")
            tk.Label(card, text=unit, font=FONT_SANS_SM,
                     fg=C["muted"], bg=C["bg3"]).pack(anchor="w")
            self._stat_labels[key] = vl

        self._bars = {}
        for key, label, color in [
            ("cpu_load",  "CPU Load",         C["green"]),
            ("gpu_load",  "GPU Load",         C["purple"]),
            ("gpu_vram",  "GPU VRAM",         C["teal"]),
            ("mem_load",  "Memory",           C["blue"]),
            ("pwr_load",  "Power vs Dev Max", C["amber"]),
        ]:
            row = tk.Frame(self._current_frame, bg=C["bg"])
            row.pack(fill=tk.X, pady=(0, 5))
            head = tk.Frame(row, bg=C["bg"])
            head.pack(fill=tk.X)
            tk.Label(head, text=label, font=FONT_SANS_SM,
                     fg=C["muted"], bg=C["bg"]).pack(side=tk.LEFT)
            pct = tk.Label(head, text="—", font=FONT_SANS_SM,
                           fg=color, bg=C["bg"])
            pct.pack(side=tk.RIGHT)
            track = tk.Canvas(row, height=5, bg=C["bg3"], highlightthickness=0)
            track.pack(fill=tk.X)
            fill = track.create_rectangle(0, 0, 0, 5, fill=color, outline="")
            self._bars[key] = (track, fill, pct)

        sf = tk.Frame(self._current_frame, bg=C["bg3"], padx=10, pady=8)
        sf.pack(fill=tk.X, pady=(4, 0))
        tk.Label(sf, text="POWER (W) — 60 SECONDS", font=FONT_SANS_SM,
                 fg=C["muted"], bg=C["bg3"]).pack(anchor="w")
        self._spark_canvas = tk.Canvas(sf, width=self.WIDGET_W - 40,
                                       height=48, bg=C["bg3"],
                                       highlightthickness=0)
        self._spark_canvas.pack(fill=tk.X)

        detail = tk.Frame(self._current_frame, bg=C["bg"])
        detail.pack(fill=tk.X, pady=(6, 0))
        self._cpu_temp_lbl = tk.Label(detail, text="CPU: —",
                                      font=FONT_SANS_SM, fg=C["muted"], bg=C["bg"])
        self._cpu_temp_lbl.pack(side=tk.LEFT)
        self._gpu_temp_lbl = tk.Label(detail, text="",
                                      font=FONT_SANS_SM, fg=C["muted"], bg=C["bg"])
        self._gpu_temp_lbl.pack(side=tk.LEFT, padx=(8, 0))
        self._bat_lbl = tk.Label(detail, text="",
                                 font=FONT_SANS_SM, fg=C["muted"], bg=C["bg"])
        self._bat_lbl.pack(side=tk.RIGHT)

    def _build_lifetime_panel(self):
        self._lifetime_frame = tk.Frame(self._body, bg=C["bg"])
        self._lt_labels = {}
        for key, label, color in [
            ("lt_time",     "Time tracked",    C["blue"]),
            ("lt_energy",   "Energy consumed", C["green"]),
            ("lt_co2",      "CO₂ emitted",     C["amber"]),
            ("lt_avg_w",    "Avg power draw",  C["text"]),
            ("lt_sessions", "Sessions",        C["text"]),
        ]:
            row = tk.Frame(self._lifetime_frame, bg=C["bg"])
            row.pack(fill=tk.X, pady=3)
            tk.Frame(row, bg=C["border"], height=1).pack(fill=tk.X, side=tk.BOTTOM)
            tk.Label(row, text=label, font=FONT_SANS,
                     fg=C["muted"], bg=C["bg"]).pack(side=tk.LEFT)
            val = tk.Label(row, text="—", font=FONT_MONO,
                           fg=color, bg=C["bg"])
            val.pack(side=tk.RIGHT)
            self._lt_labels[key] = val

        equiv_box = tk.Frame(self._lifetime_frame, bg=C["bg3"], padx=10, pady=8)
        equiv_box.pack(fill=tk.X, pady=(10, 0))
        tk.Label(equiv_box, text="🌿", font=(FONT_SANS[0], 14),
                 bg=C["bg3"]).pack(side=tk.LEFT, padx=(0, 8))
        self._equiv_lbl = tk.Label(equiv_box, text="",
                                   font=FONT_SANS, fg=C["amber"], bg=C["bg3"],
                                   wraplength=220, justify=tk.LEFT)
        self._equiv_lbl.pack(side=tk.LEFT)

    def _build_opacity_row(self):
        tk.Frame(self._body, bg=C["border"], height=1).pack(fill=tk.X, pady=(10, 4))

        row = tk.Frame(self._body, bg=C["bg"])
        row.pack(fill=tk.X)

        tk.Label(row, text="OPACITY", font=FONT_SANS_SM,
                 fg=C["muted"], bg=C["bg"]).pack(side=tk.LEFT)

        self._alpha_val_lbl = tk.Label(row, text=f"{self._alpha}%",
                                       font=FONT_MONO_SM, fg=C["muted"], bg=C["bg"])
        self._alpha_val_lbl.pack(side=tk.RIGHT)

        self._opacity_slider = OpacitySlider(
            row, value=self._alpha,
            callback=self._on_alpha)
        self._opacity_slider.pack(side=tk.LEFT, fill=tk.X, expand=True,
                                  padx=(8, 8))

    # ── Tab switching ──────────────────────────────────────────────────
    def _show_tab(self, key):
        self._tab = key
        for k, b in self._tab_btns.items():
            b.config(fg=C["text"] if k == key else C["muted"],
                     bg=C["bg2"] if k == key else C["bg3"])
        self._current_frame.pack_forget()
        self._lifetime_frame.pack_forget()
        if key == "current":
            self._current_frame.pack(fill=tk.BOTH)
        else:
            self._lifetime_frame.pack(fill=tk.BOTH)
            self._update_lifetime_ui()

    # ── Settings toggle ────────────────────────────────────────────────
    def _toggle_settings(self):
        self._settings_open = not self._settings_open
        if self._settings_open:
            self._tab_frame.pack_forget()
            self._current_frame.pack_forget()
            self._lifetime_frame.pack_forget()
            self._settings_frame.pack(fill=tk.BOTH)
        else:
            self._settings_frame.pack_forget()
            self._tab_frame.pack(fill=tk.X, pady=(0, 8))
            self._show_tab(self._tab)

    # ── Minimize ───────────────────────────────────────────────────────
    def _toggle_minimize(self):
        self._minimized = not self._minimized
        if self._minimized:
            self._body.pack_forget()
        else:
            self._body.pack(fill=tk.BOTH, padx=10, pady=(6, 10))

    # ── Drag ───────────────────────────────────────────────────────────
    def _drag_start(self, e):
        self._drag_x = e.x_root - self.root.winfo_x()
        self._drag_y = e.y_root - self.root.winfo_y()

    def _drag_motion(self, e):
        self.root.geometry(f"+{e.x_root - self._drag_x}+{e.y_root - self._drag_y}")

    # ── Callbacks ──────────────────────────────────────────────────────
    def _on_alpha(self, val):
        self._alpha = int(val)
        self.root.attributes("-alpha", self._alpha / 100)
        self._alpha_val_lbl.config(text=f"{self._alpha}%")
        # saved on close so disk writes don't happen every drag pixel

    def _on_grid_change(self, e=None):
        self.grid_key          = self._grid_var.get()
        self.prefs["grid_key"] = self.grid_key
        save_prefs(self.prefs)

    def _on_device_change(self, e=None):
        self.device_key          = self._device_var.get()
        self.device_prof         = DEVICE_PRESETS[self.device_key]
        self.estimator           = PowerEstimator(self.device_prof)
        self.prefs["device_key"] = self.device_key
        save_prefs(self.prefs)

    def _reset_lifetime(self):
        if messagebox.askyesno("Reset", "Reset all lifetime data?"):
            self.store.reset()
            self.session_wh    = 0.0
            self.session_co2_g = 0.0
            self._update_lifetime_ui()

    def _on_close(self):
        self._save_window_pos()
        self.prefs["opacity"] = self._alpha
        save_prefs(self.prefs)
        self.store.save()
        self.root.destroy()

    # ── Hardware thread ────────────────────────────────────────────────
    def _start_hw_thread(self):
        def loop():
            while True:
                try:
                    self.monitor.update()
                except Exception as e:
                    print(f"[HW thread] {e}")
                time.sleep(self.HW_INTERVAL)
        threading.Thread(target=loop, daemon=True).start()

    # ── Main tick ──────────────────────────────────────────────────────
    def _tick(self):
        now = time.time()
        dt  = now - self.last_tick_t
        self.last_tick_t = now

        hw  = self.monitor.read()
        est = self.estimator.estimate(hw)
        pw  = est["total_w"]

        co2_g_s = pw * GRID_PRESETS.get(self.grid_key, 0.233) * 1000 / 3600

        self.session_wh    += pw * dt / 3600
        self.session_co2_g += co2_g_s * dt
        self.store.accrue(dt, pw, co2_g_s)
        self.spark_data.append(pw)

        self._tick_count += 1
        if self._tick_count % 30 == 0:
            self.store.save()

        if not self._settings_open:
            self._update_stats(est, co2_g_s)
            self._update_bars(hw, est)
            self._update_sparkline()
            self._update_detail(hw)
            if self._tab == "lifetime":
                self._update_lifetime_ui()

        gpu_src = f" | GPU:{GPU_SOURCE}" if GPU_SOURCE != "none" else ""
        self._src_lbl.config(text=est["source"] + gpu_src)
        self._pulse_dot()
        self.root.after(self.TICK_MS, self._tick)

    # ── UI updaters ────────────────────────────────────────────────────
    def _update_stats(self, est, co2_g_s):
        pw = est["total_w"]
        self._stat_labels["total_w"].config(text=f"{pw:.1f}")
        self._stat_labels["co2_rate"].config(text=f"{co2_g_s * 3600:.1f}")
        wh = self.session_wh
        self._stat_labels["session_wh"].config(
            text=f"{wh*1000:.2f} m" if wh < 1 else f"{wh:.3f}")
        co2 = self.session_co2_g
        self._stat_labels["session_co2"].config(
            text=f"{co2*1000:.2f} m" if co2 < 1 else f"{co2:.2f}")

    def _update_bars(self, hw, est):
        # GPU VRAM %
        vram_used  = hw.get("gpu_mem_used_mb",  0)
        vram_total = hw.get("gpu_mem_total_mb", 0)
        vram_pct   = (vram_used / vram_total * 100) if vram_total > 0 else 0
        bars = {
            "cpu_load": hw.get("cpu_load_pct", 0),
            "gpu_load": hw.get("gpu_load_pct", 0),
            "gpu_vram": vram_pct,
            "mem_load": hw.get("mem_pct",      0),
            "pwr_load": min(100, est["total_w"] /
                            max(1, self.device_prof["max_w"]) * 100),
        }
        for key, pct in bars.items():
            track, fill, lbl = self._bars[key]
            track.update_idletasks()
            w = track.winfo_width() or (self.WIDGET_W - 40)
            track.coords(fill, 0, 0, int(w * pct / 100), 5)
            lbl.config(text=f"{pct:.0f}%")

    def _update_sparkline(self):
        c = self._spark_canvas
        c.update_idletasks()
        W    = c.winfo_width() or (self.WIDGET_W - 40)
        H    = 48
        c.delete("spark")
        data = list(self.spark_data)
        if len(data) < 2:
            return
        mn  = min(data) * 0.85
        mx  = max(data) * 1.15 or 1
        rng = mx - mn or 1
        pts = [(int(i / (len(data)-1) * W),
                int(H - ((v - mn) / rng) * H * 0.9 - H * 0.05))
               for i, v in enumerate(data)]
        flat = [coord for p in pts for coord in p]
        if len(flat) >= 4:
            c.create_line(*flat, fill=C["green"], width=1.5,
                          smooth=True, tags="spark")
        lx, ly = pts[-1]
        c.create_oval(lx-3, ly-3, lx+3, ly+3,
                      fill=C["green"], outline="", tags="spark")
        c.create_text(2, H-2, text=f"{mn:.0f}W", anchor="sw",
                      font=FONT_SANS_SM, fill=C["muted"], tags="spark")
        c.create_text(W-2, 4, text=f"{mx:.0f}W", anchor="ne",
                      font=FONT_SANS_SM, fill=C["muted"], tags="spark")

    def _update_detail(self, hw):
        ct   = hw.get("cpu_temp_c")
        gt   = hw.get("gpu_temp_c")
        gp   = hw.get("gpu_power_w")
        gfan = hw.get("gpu_fan_pct")
        gvt  = hw.get("gpu_mem_total_mb", 0)
        gvu  = hw.get("gpu_mem_used_mb",  0)
        bp   = hw.get("battery_pct")
        bc   = hw.get("battery_charging")
        self._cpu_temp_lbl.config(text=f"CPU {ct:.0f}°C" if ct else "CPU: —")

        if gt or gp:
            gpu_txt = "  GPU"
            if gt:   gpu_txt += f" {gt:.0f}°C"
            if gp:   gpu_txt += f" {gp:.0f}W"
            if gfan and gfan > 0: gpu_txt += f" Fan:{gfan:.0f}%"
            if gvt > 0: gpu_txt += f" VRAM:{gvu/1024:.1f}/{gvt/1024:.1f}GB"
            self._gpu_temp_lbl.config(text=gpu_txt)
        else:
            self._gpu_temp_lbl.config(text="")

        if bp is not None:
            self._bat_lbl.config(text=f"{'⚡' if bc else '🔋'} {bp:.0f}%")
        else:
            self._bat_lbl.config(text="")

    def _update_lifetime_ui(self):
        d = self.store.data
        def ft(s):
            if s < 60:    return f"{s:.0f} s"
            if s < 3600:  return f"{s/60:.1f} min"
            if s < 86400: return f"{s/3600:.2f} hr"
            return              f"{s/86400:.2f} days"
        def fe(wh):
            if wh < 1:    return f"{wh*1000:.1f} mWh"
            if wh < 1000: return f"{wh:.2f} Wh"
            return              f"{wh/1000:.3f} kWh"
        def fc(g):
            return f"{g:.1f} g" if g < 1000 else f"{g/1000:.2f} kg"
        self._lt_labels["lt_time"].config(text=ft(d["total_sec"]))
        self._lt_labels["lt_energy"].config(text=fe(d["total_wh"]))
        self._lt_labels["lt_co2"].config(text=fc(d["total_co2_g"]))
        self._lt_labels["lt_avg_w"].config(text=f"{self.store.avg_w:.1f} W")
        self._lt_labels["lt_sessions"].config(text=str(d["sessions"]))
        self._equiv_lbl.config(text=self.store.co2_equiv())

    def _pulse_dot(self):
        state = getattr(self, "_dot_state", 0)
        self._dot_state = 1 - state
        self._dot.itemconfig("dot",
                             fill=C["green"] if state == 0 else "#2a6e41")

    def run(self):
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.mainloop()


# ══════════════════════════════════════════════════════════════════════
#  Entry point
# ══════════════════════════════════════════════════════════════════════
if __name__ == "__main__":
    if not HAS_PSUTIL:
        _r = tk.Tk()
        _r.withdraw()
        messagebox.showerror(
            "EcoWatch — Missing dependency",
            "psutil is required.\n\nInstall it with:\n    pip install psutil\n\n"
            "Then re-launch EcoWatch.")
        _r.destroy()
        sys.exit(1)

    EcoWatchApp().run()
