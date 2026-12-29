#!/usr/bin/env python3
"""Stream Deck 8x4 dashboard (final layout).

  Row 0  CPU    UTIL | TEMP | MAX  | CLK | PWR | LOAD | CCD  | CORE
  Row 1  GPU    UTIL | TEMP | MAX  | CLK | PWR | FAN  | VRAM | MEM
  Row 2  SYSTEM TIME | NV1  | NV2  | NV3 | DSK | SWAP | RAM  | MEM
  Row 3  I/O+PSU DOWN| UP   | READ |WRITE| PSU | FAN  | VRM  | 12V

Columns 0-4 of rows 0-1 carry the same metric for CPU and GPU, so the two
blocks read as one table; PSU sits under the two PWR keys (all watts) and the
PSU FAN under the GPU FAN. Row 3 is I/O on the left, power supply on the right.

Key layout (96x96 px):

  +-----------------+
  |#################|  3 px group accent strip (see ACCENTS)
  | LABEL      UNIT |  label top-left, optional unit top-right (right of x=90)
  |      VALUE      |  large value, optically centred
  |      bottom     |  exactly one of: bar | sub-line | sparkline
  +-----------------+

Graphic rules:
  - 4-6 char label on top, large centered value, unit inside the value (45° 66W 3.7G)
  - a unit in the top-right corner only for values that carry no unit of their
    own (B/s rates); it is dropped when it would collide with the label
  - bar only on UTIL/VRAM/RAM/SWAP/FAN %  (bottom zone, priority over the rest)
  - a sub-line carries the total (MEM, DSK), the 5 min load (LOAD) or the
    uptime under the clock (TIME)
  - a sparkline carries the last ~1 min of the keys with a free bottom zone
  - temperatures: green normal -> yellow -> red
  - a key at its crit threshold also gets a dark red background tint
  - LOAD shows the 1 min average large with the 5 min one as a small sub-line,
    colored by load / core count; 12V is colored by its deviation from 12.00 V

Usage:
  deck_stats.py            run the monitor
  deck_stats.py --preview  render the whole deck preview to /tmp/deck_preview

Key presses (while running):
  TIME                     cycle brightness (100% -> 70% -> 25% -> off/paused)
  any key (while off)      wake back to 100% and resume polling
  CPU MAX / GPU MAX        reset that key's rolling peak window

Everything machine-specific is either auto-detected (sensors, fonts, RAPL) or
overridable through the environment:

  DECK_UPDATE_SECONDS  refresh interval, default 1.5
  DECK_SLOW_SECONDS    cache interval for slow sensors in seconds, default 6.0
  DECK_BRIGHTNESS      deck brightness 0-100, default 70
  DECK_PEAK_WINDOW     horizon of the MAX keys in seconds, default 3600
  DECK_GPU_INDEX       GPU index for NVML / nvidia-smi -i, default 0
  DECK_GPU_BACKEND     auto (NVML, nvidia-smi fallback) | nvml | smi, default auto
  DECK_GPU_POWER_MAX   GPU board power limit in W, default 550
  DECK_PSU_POWER_MAX   PSU rated output in W, default 650
"""

import ctypes
import functools
import math
import os
import queue
import signal
import subprocess
import sys
import threading
import time
from collections import defaultdict, deque, namedtuple
from datetime import datetime
from pathlib import Path

import psutil
from PIL import Image, ImageDraw, ImageFont

from StreamDeck.DeviceManager import DeviceManager
from StreamDeck.ImageHelpers import PILHelper

# ---------------- Config -------------


def _env_num(name, default, cast=float, low=None, high=None):
    """Numeric override from the environment, bounded and safe against invalid values."""
    try:
        val = cast(os.environ[name])
    except (KeyError, ValueError):
        return default
    if isinstance(val, float) and not math.isfinite(val):
        return default
    if low is not None and val < low:
        return default
    if high is not None and val > high:
        return default
    return val


UPDATE_SECONDS = _env_num("DECK_UPDATE_SECONDS", 1.5, low=0.1)
SLOW_SENSOR_SECONDS = _env_num("DECK_SLOW_SECONDS", 6.0, low=0.0)
BRIGHTNESS = _env_num("DECK_BRIGHTNESS", 70, int, low=0, high=100)
BRIGHTNESS_LEVELS = (100, 70, 25, 0)
PEAK_WINDOW = _env_num("DECK_PEAK_WINDOW", 3600.0, low=1.0)   # rolling peak horizon (s)
HISTORY_LEN = 40            # samples kept per key (~1 min at 1.5 s)
GPU_INDEX = _env_num("DECK_GPU_INDEX", 0, int, low=0)
GPU_BACKEND = os.environ.get("DECK_GPU_BACKEND", "auto").strip().lower()
if GPU_BACKEND not in ("auto", "nvml", "smi"):
    GPU_BACKEND = "auto"  # auto: NVML first, nvidia-smi fallback; smi: subprocess only
GPU_FAIL_LIMIT = 3
GPU_COOLDOWN_S = 60.0
HWMON_REPROBE_S = 15.0

KEY_W, KEY_H = 96, 96
ROWS, COLS = 4, 8
KEY_CPU_MAX = 0 * COLS + 2
KEY_GPU_MAX = 1 * COLS + 2
KEY_TIME = 2 * COLS + 0


def next_brightness(current: int) -> int:
    """Cycle brightness down through BRIGHTNESS_LEVELS (100 -> 70 -> 25 -> 0 -> 100)."""
    for level in BRIGHTNESS_LEVELS:
        if level < current:
            return level
    return BRIGHTNESS_LEVELS[0]

# Horizontal budget for the big value: 3 px of margin per side. The value is
# centred, the label sits above it, so nothing else competes for this width.
VALUE_MAX_W = KEY_W - 6

# Layout zones inside a key (see the module docstring).
LABEL_XY = (6, 7)           # top-left, under the 4 px accent strip
LABEL_SIZE = 14
UNIT_XY = (90, 15)          # top-right, vertically centred on the label
UNIT_SIZE = 13
VALUE_CY = 46               # vertical centre of the big value
SUB_CY = 82                 # sub-line centre, aligned with bar/sparkline
SUB_SIZE = 14               # sub-line font, shrunk per key if it would not fit
SUB_MAX_W = 84              # sub-line horizontal budget
BAR_BOX = (6, 79, 90, 88)   # bar, bottom zone (84x10 pill)
SPARK_BOX = (6, 72, 90, 90)  # sparkline, bottom zone
SPARK_MIN_SPAN = 0.01        # min window span, as a fraction of the value

# DejaVu Sans (condensed where available) is looked up in the usual per-distro
# locations (see _FONT_DIRS).
_FONT_DIRS = (
    "/usr/share/fonts/TTF",                     # Arch
    "/usr/share/fonts/truetype/dejavu",         # Debian / Ubuntu
    "/usr/share/fonts/dejavu",                  # Fedora
    "/usr/share/fonts/dejavu-sans-fonts",       # openSUSE
    "/usr/local/share/fonts",
    "/usr/share/fonts",
    "/Library/Fonts",                           # macOS
)


def _find_font(filename):
    for d in _FONT_DIRS:
        p = Path(d) / filename
        if p.is_file():
            return str(p)
    return None


# Condensed first: it fits the same string in a larger point size on a 96 px
# key ("28.3G", "412W"), which is what makes the values readable at arm's length.
# Per-distro locations live in _FONT_DIRS.
FONT_BOLD_FILE = (_find_font("DejaVuSansCondensed-Bold.ttf")
                  or _find_font("DejaVuSans-Bold.ttf"))


@functools.lru_cache(maxsize=64)
def font(size: int) -> ImageFont.ImageFont:
    """Cached font handle; falls back to Pillow's default when DejaVu is absent."""
    if FONT_BOLD_FILE:
        try:
            return ImageFont.truetype(FONT_BOLD_FILE, size)
        except OSError:
            pass
    try:
        return ImageFont.load_default(size=size)     # Pillow >= 10.1
    except TypeError:                                # very old Pillow
        return ImageFont.load_default()


COL_BG = (14, 14, 18)
COL_BG_CRIT = (60, 14, 14)      # background tint once a key is in CRIT state
BG_TINT_ALPHA = 0.11            # subtle accent tint on non-critical key backgrounds
COL_TRACK = (42, 42, 53)
COL_TRACK_CRIT = (96, 28, 28)
COL_TITLE = (154, 165, 181)
COL_SUB = (176, 186, 200)
COL_VALUE = (240, 240, 245)
COL_OFF = (96, 96, 108)
COL_OK = (61, 220, 132)
COL_WARN = (255, 179, 64)
COL_CRIT = (255, 82, 82)

# One accent color per group, drawn as a 3 px strip on the top edge of every
# key so the groups stay recognisable at a glance. Deliberately outside the
# green/amber/red family, which is reserved for status.
CPU_ACCENT = (72, 132, 214)        # blue
GPU_ACCENT = (150, 108, 220)       # violet
SYSTEM_ACCENT = (56, 170, 190)     # cyan
GRAY_ACCENT = (128, 128, 138)      # neutral: the clock and the I/O keys
POWER_ACCENT = (240, 120, 190)     # pink: the power-supply half of row 3


# Row 3 holds two groups, so the accent is a per-key table, not a per-row one.
def _accent_map():
    accents = {}
    for col in range(COLS):
        accents[(0, col)] = CPU_ACCENT
        accents[(1, col)] = GPU_ACCENT
        accents[(2, col)] = SYSTEM_ACCENT
        accents[(3, col)] = POWER_ACCENT if col >= 4 else GRAY_ACCENT
    accents[(2, 0)] = GRAY_ACCENT      # TIME is a clock, not a system metric
    return accents


ACCENTS = _accent_map()

# Power thresholds are derived from the machine's own limits (see env vars).
GPU_POWER_MAX = _env_num("DECK_GPU_POWER_MAX", 550.0, low=1.0)
PSU_POWER_MAX = _env_num("DECK_PSU_POWER_MAX", 650.0, low=1.0)
GPU_W_WARN, GPU_W_CRIT = GPU_POWER_MAX * 0.65, GPU_POWER_MAX * 0.90
PSU_W_WARN, PSU_W_CRIT = PSU_POWER_MAX * 0.70, PSU_POWER_MAX * 0.92

# LOAD has no absolute thresholds: one process queueing is "full" on a 2-core
# box and nothing on a 32-thread one, so it is normalised by the core count.
CPU_COUNT = psutil.cpu_count() or 1
LOAD_WARN_RATIO, LOAD_CRIT_RATIO = 0.70, 1.00

# 12 V rail: deviation from nominal, in percent (ATX tolerance is +-5 %).
RAIL12_NOMINAL = 12.0
RAIL12_WARN_PCT, RAIL12_CRIT_PCT = 5.0, 8.0

SECTOR = 512        # bytes per sector in /proc/diskstats


# ---------------- Sensors ----------------

def _hwmon_dirs():
    """(chip name, path) for every readable hwmon device."""
    out = []
    for p in sorted(Path("/sys/class/hwmon").glob("hwmon*")):
        try:
            out.append(((p / "name").read_text().strip(), p))
        except OSError:          # device vanished or unreadable: skip it
            continue
    return out


def find_hwmon(*names: str):
    """First hwmon matching any of the given chip names, in priority order."""
    devices = _hwmon_dirs()
    for name in names:
        for chip, path in devices:
            if chip == name:
                return path
    return None


def find_hwmons(name: str) -> list:
    """Every hwmon matching the chip name (e.g. all NVMe drives)."""
    return [p for chip, p in _hwmon_dirs() if chip == name]


def hwmon_name(hwmon_dir):
    if hwmon_dir is None:
        return None
    try:
        return (hwmon_dir / "name").read_text().strip()
    except OSError:
        return None


def hwmon_value(hwmon_dir, attr: str):
    """Raw integer value, or None when the sensor/attribute is missing."""
    if hwmon_dir is None or attr is None:
        return None
    try:
        return int((hwmon_dir / attr).read_text())
    except (OSError, ValueError):
        return None


def find_hwmon_attr(hwmon_dir, *labels: str, fallback=None):
    """Find tempN_input matching any of the given tempN_label names."""
    if hwmon_dir is None:
        return fallback
    by_label = {}
    for p in sorted(hwmon_dir.glob("temp*_label")):
        try:
            label = p.read_text().strip()
        except OSError:
            continue
        by_label.setdefault(label, p.name.replace("_label", "_input"))
    for label in labels:
        if label in by_label:
            return by_label[label]
    return fallback


def hwmon_scaled(hwmon_dir, attr: str, divisor: float):
    """Value in engineering units (millidegrees -> degC, microwatt -> W).

    Returns None when the sensor is unavailable, so the key renders '--'
    instead of a misleading 0.
    """
    value = hwmon_value(hwmon_dir, attr)
    return None if value is None else value / divisor


def find_rapl():
    """(energy_uj path, wrap-around range) of the first CPU package domain."""
    for p in sorted(Path("/sys/class/powercap").glob("intel-rapl:*")):
        try:
            if not (p / "name").read_text().strip().startswith("package"):
                continue
            energy = p / "energy_uj"
            if not energy.exists():
                continue
            rng = p / "max_energy_range_uj"
            return energy, (int(rng.read_text()) if rng.exists() else None)
        except (OSError, ValueError):
            continue
    return None, None


def hwmon_controller(hwmon_dir):
    """Device behind a hwmon entry (e.g. 'nvme1'), when the kernel exposes it."""
    if hwmon_dir is None:
        return None
    try:
        return (hwmon_dir / "device").resolve().name
    except OSError:
        return None


def nvme_hwmons() -> list:
    """NVMe hwmon devices ordered by controller number (nvme0, nvme1, ...).

    hwmonN numbering is assigned at probe time and can change between boots, so
    sorting by it would silently swap which drive sits behind NV1/NV2/NV3.
    """
    found = []
    for hwmon in find_hwmons("nvme"):
        controller = hwmon_controller(hwmon) or ""
        index = controller[4:] if controller.startswith("nvme") else ""
        known = index.isdigit()
        found.append((not known, int(index) if known else 0, str(hwmon), hwmon))
    found.sort(key=lambda item: item[:3])
    return [hwmon for *_, hwmon in found]


CPUTEMP = None
CPU_TEMP_ATTR = "temp1_input"
CCD1_TEMP_ATTR = None
CCD2_TEMP_ATTR = None
NVMES = []
CORSAIR = None
RAPL = None
RAPL_RANGE = None


def discover_sensors():
    """Detect CPU, NVMe, PSU hwmon paths and RAPL energy counter."""
    global CPUTEMP, CPU_TEMP_ATTR, CCD1_TEMP_ATTR, CCD2_TEMP_ATTR, NVMES, CORSAIR, RAPL, RAPL_RANGE
    # CPU temperature chip: AMD exposes k10temp, Intel coretemp.
    CPUTEMP = find_hwmon("k10temp", "coretemp")
    CPU_TEMP_ATTR = find_hwmon_attr(
        CPUTEMP, "Tctl", "Tdie", "Package id 0", fallback="temp1_input")
    CCD1_TEMP_ATTR = find_hwmon_attr(CPUTEMP, "Tccd1")
    CCD2_TEMP_ATTR = find_hwmon_attr(CPUTEMP, "Tccd2")
    NVMES = nvme_hwmons()
    CORSAIR = find_hwmon("corsairpsu", "corsair-psu")
    RAPL, RAPL_RANGE = find_rapl()


discover_sensors()


def _core_max():
    """Load of the busiest logical CPU, in percent, or None.

    psutil keeps a separate baseline for percpu=True, so this is one call per
    tick (see run(), which calibrates both). One saturated thread is normal, so
    the key is amber from 90 % and deliberately never red.
    """
    try:
        per_cpu = psutil.cpu_percent(percpu=True)
    except Exception:
        return None
    return max(per_cpu) if per_cpu else None


def _f(x):
    """float() for one nvidia-smi field, None when the field is unavailable.

    Even with csv,noheader,nounits nvidia-smi prints fields it cannot read in
    brackets: [N/A], [Not Supported], [Unknown Platform]... Anything that does
    not parse is treated as missing, so only its own key goes blank instead of
    taking the whole GPU block down with it.
    """
    try:
        return float(x)
    except ValueError:
        return None


def gpu_read_smi():
    """GPU data from nvidia-smi (one subprocess per tick, ~11 ms measured).

    Fallback route only: the primary read is NVML via ctypes (see Nvml).
    Only the individual fields are forgiving: a read that genuinely failed
    (timeout, binary missing, non-zero exit, short row) still raises into the
    except below and returns None, which is the right signal to blank every GPU
    key.
    """
    try:
        res = subprocess.run(
            ["nvidia-smi", "-i", str(GPU_INDEX),
             "--query-gpu=temperature.gpu,utilization.gpu,fan.speed,"
             "power.draw,memory.used,memory.total,clocks.gr",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=3,
        )
        if res.returncode != 0:
            err = (res.stderr or res.stdout or "").strip().splitlines()
            raise RuntimeError(err[0] if err else f"exit {res.returncode}")
        lines = [ln for ln in res.stdout.splitlines() if ln.strip()]
        if not lines:
            raise RuntimeError("empty output")
        t, u, f, p, mu, mt, clk = (x.strip() for x in lines[0].split(","))
        clk_mhz = _f(clk)
        return {
            "temp": _f(t), "util": _f(u), "fan": _f(f),
            "power": _f(p), "mem_used": _f(mu), "mem_total": _f(mt),
            "clk": None if clk_mhz is None else clk_mhz / 1000.0,  # MHz -> GHz
        }
    except Exception as e:
        print(f"[gpu] nvidia-smi read error: {e}", file=sys.stderr)
        return None


# ---------------- NVML via ctypes (no dependency) ----------------
# Same libnvidia-ml.so nvidia-smi links, loaded in-process: ~0.5 ms per read
# instead of a fork/exec per tick. Validated against nvidia-smi by
# experiments/nvml_ab.py (value parity within tolerance, RSS +~26 MB once
# mapped). nvidia-smi stays as the fallback route.

class NvmlError(Exception):
    """A field NVML cannot provide: the same thing [N/A] means from nvidia-smi."""


class NvmlFatal(Exception):
    """NVML itself is broken (driver not loaded, handle gone): use nvidia-smi."""


NVML_OK = 0
NVML_ERROR_NOT_SUPPORTED = 3
NVML_ERROR_NO_PERMISSION = 8
NVML_ERROR_NOT_FOUND = 11
NVML_FATAL = {1, 9, 13, 14, 999}          # uninitialized, driver not loaded,
#                                          insuring, power, unknown
NVML_TEMPERATURE_GPU = 0
NVML_CLOCK_GRAPHICS = 0


class NvmlUtil(ctypes.Structure):
    _fields_ = [("gpu", ctypes.c_uint), ("memory", ctypes.c_uint)]


class NvmlMemory(ctypes.Structure):
    """nvmlMemory_t: the order is total, free, used (not total/used/free).

    Getting it wrong is silent: "used" then holds the free bytes, which on a
    busy GPU reads as a couple of hundred MB instead of tens of gigabytes.
    """
    _fields_ = [("total", ctypes.c_ulonglong), ("free", ctypes.c_ulonglong),
                ("used", ctypes.c_ulonglong)]


class NvmlMemoryV2(ctypes.Structure):
    """nvmlMemory_v2_t: version, total, reserved, free, used.

    nvidia-smi's memory.used excludes the memory the driver reserves for
    itself, which the legacy v1 "used" field counts: on this driver the two
    differ by a constant 438 MiB. v2's "used" is the number nvidia-smi prints.
    """
    _fields_ = [("version", ctypes.c_uint), ("total", ctypes.c_ulonglong),
                ("reserved", ctypes.c_ulonglong), ("free", ctypes.c_ulonglong),
                ("used", ctypes.c_ulonglong)]


NVML_MEMORY_V2 = 0x02000028          # (2 << 24) | sizeof(nvmlMemory_v2_t)


class Nvml:
    """The handful of libnvidia-ml entry points the GPU row needs.

    Init happens once, outside the update loop; every read after that is a
    plain function call into the already-mapped library.
    """

    def __init__(self, index: int = 0):
        self.index = index
        self.handle = None
        self.lib = None
        self.mem_v2 = None

    def open(self):
        self.lib = ctypes.CDLL("libnvidia-ml.so.1")
        for name, argtypes in (
            ("nvmlInit_v2", []),
            ("nvmlDeviceGetHandleByIndex_v2", [ctypes.c_uint,
                                               ctypes.POINTER(ctypes.c_void_p)]),
            ("nvmlDeviceGetTemperature", [ctypes.c_void_p, ctypes.c_int,
                                          ctypes.POINTER(ctypes.c_uint)]),
            ("nvmlDeviceGetUtilizationRates", [ctypes.c_void_p,
                                               ctypes.POINTER(NvmlUtil)]),
            ("nvmlDeviceGetFanSpeed", [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint)]),
            ("nvmlDeviceGetPowerUsage", [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint)]),
            ("nvmlDeviceGetMemoryInfo", [ctypes.c_void_p,
                                         ctypes.POINTER(NvmlMemory)]),
            ("nvmlDeviceGetClockInfo", [ctypes.c_void_p, ctypes.c_int,
                                        ctypes.POINTER(ctypes.c_uint)]),
            ("nvmlShutdown", []),
        ):
            try:
                fn = getattr(self.lib, name)
            except AttributeError:
                raise NvmlFatal(f"{name} missing") from None
            fn.argtypes = argtypes
            fn.restype = ctypes.c_int
        # v2 reports the same memory.used nvidia-smi prints; older drivers
        # only have v1, whose used counts the driver's reserved memory too
        self.mem_v2 = None
        try:
            fn2 = self.lib.nvmlDeviceGetMemoryInfo_v2
        except AttributeError:
            pass
        else:
            fn2.argtypes = [ctypes.c_void_p, ctypes.POINTER(NvmlMemoryV2)]
            fn2.restype = ctypes.c_int
            self.mem_v2 = fn2
        self._check(self.lib.nvmlInit_v2())
        h = ctypes.c_void_p()
        self._check(self.lib.nvmlDeviceGetHandleByIndex_v2(self.index,
                                                           ctypes.byref(h)))
        self.handle = h
        self.read()                      # first call warms the driver path

    def close(self):
        try:
            self.lib.nvmlShutdown()
        except Exception:
            pass

    def _check(self, rc):
        if rc == NVML_OK:
            return
        if rc in (NVML_ERROR_NOT_SUPPORTED, NVML_ERROR_NO_PERMISSION,
                  NVML_ERROR_NOT_FOUND):
            raise NvmlError(f"nvml rc={rc}")
        raise NvmlFatal(f"nvml rc={rc}")

    def read(self) -> dict:
        """Same keys/units as gpu_read_smi; missing field -> None."""
        out = ctypes.c_uint()

        def field(fn, *extra):
            try:
                self._check(fn(self.handle, *extra, ctypes.byref(out)))
                return out.value
            except NvmlError:
                return None

        temp = field(self.lib.nvmlDeviceGetTemperature, NVML_TEMPERATURE_GPU)
        util = NvmlUtil()
        try:
            self._check(self.lib.nvmlDeviceGetUtilizationRates(self.handle,
                                                               ctypes.byref(util)))
            gpu_util = util.gpu
        except NvmlError:
            gpu_util = None
        fan = field(self.lib.nvmlDeviceGetFanSpeed)
        power = field(self.lib.nvmlDeviceGetPowerUsage)          # mW
        mem = NvmlMemoryV2() if self.mem_v2 else NvmlMemory()
        try:
            if self.mem_v2:
                mem.version = NVML_MEMORY_V2
                self._check(self.mem_v2(self.handle, ctypes.byref(mem)))
            else:
                self._check(self.lib.nvmlDeviceGetMemoryInfo(self.handle,
                                                             ctypes.byref(mem)))
            used, total = mem.used, mem.total
        except NvmlError:
            used = total = None
        clk = field(self.lib.nvmlDeviceGetClockInfo, NVML_CLOCK_GRAPHICS)

        return {
            "temp": None if temp is None else float(temp),
            "util": None if gpu_util is None else float(gpu_util),
            "fan": None if fan is None else float(fan),
            # nvidia-smi prints watts with its own rounding: keep the same scale
            "power": None if power is None else power / 1000.0,
            # nvidia-smi reports MiB, NVML bytes
            "mem_used": None if used is None else used / 1024 ** 2,
            "mem_total": None if total is None else total / 1024 ** 2,
            "clk": None if clk is None else clk / 1000.0,        # MHz -> GHz
        }


class GpuSource:
    """NVML when it works, nvidia-smi when it does not, without per-tick churn.

    Persistent failures back off: after GPU_FAIL_LIMIT consecutive errors a
    route is parked for GPU_COOLDOWN_S and probed once, instead of being
    retried (and failing) on every tick. So a broken NVML never turns into
    "failed NVML call + subprocess" every 1.5 s, and a missing nvidia-smi
    binary never spawns a process every tick either.
    """

    def __init__(self, nvml=None, smi=gpu_read_smi, fail_limit=GPU_FAIL_LIMIT,
                 cooldown=GPU_COOLDOWN_S, log=None, now=time.monotonic):
        self.nvml, self.smi = nvml, smi
        self.fail_limit, self.cooldown = fail_limit, cooldown
        self.log = log or (lambda m: print(m, file=sys.stderr))
        self.now = now
        self.nvml_fails = self.smi_fails = 0
        self.park_nvml_until = self.park_smi_until = -math.inf
        self.spawns = 0

    def read(self):
        t = self.now()
        if self.nvml is not None and t >= self.park_nvml_until:
            try:
                value = self.nvml.read()
                self.nvml_fails = 0
                return value
            except (NvmlFatal, OSError) as e:
                self.nvml_fails += 1
                if self.nvml_fails >= self.fail_limit:
                    self.park_nvml_until = t + self.cooldown
                    self.nvml_fails = 0
                    self.log(f"[gpu] NVML failed {self.fail_limit}x, "
                             f"using nvidia-smi for {self.cooldown:.0f}s: {e}")
        if self.smi is None or t < self.park_smi_until:
            return None
        try:
            self.spawns += 1
            value = self.smi()
            if value is None:
                raise RuntimeError("nvidia-smi returned nothing")
            self.smi_fails = 0
            return value
        except Exception as e:
            self.smi_fails += 1
            if self.smi_fails >= self.fail_limit:
                self.park_smi_until = t + self.cooldown
                self.smi_fails = 0
                self.log(f"[gpu] nvidia-smi failed {self.fail_limit}x, "
                         f"no retry for {self.cooldown:.0f}s: {e}")
            return None


_GPU_SOURCE = None
_GPU_SOURCE_T = -math.inf     # last NVML-open attempt (monotonic)


def _get_gpu_source():
    """Build the GpuSource once; retry a failed NVML open once per cooldown."""
    global _GPU_SOURCE, _GPU_SOURCE_T
    if _GPU_SOURCE is not None and (_GPU_SOURCE.nvml is not None
                                   or GPU_BACKEND == "smi"):
        return _GPU_SOURCE
    now = time.monotonic()
    if now - _GPU_SOURCE_T < GPU_COOLDOWN_S:
        return _GPU_SOURCE or GpuSource(nvml=None, smi=None if GPU_BACKEND == "nvml" else gpu_read_smi)
    _GPU_SOURCE_T = now
    nvml = None
    if GPU_BACKEND != "smi":
        try:
            nvml = Nvml(GPU_INDEX)
            nvml.open()
        except Exception as e:
            print(f"[gpu] NVML unavailable ({e}); using nvidia-smi", file=sys.stderr)
            nvml = None
    _GPU_SOURCE = GpuSource(nvml=nvml,
                            smi=None if GPU_BACKEND == "nvml" else gpu_read_smi)
    return _GPU_SOURCE


def gpu_read():
    """GPU data: NVML via ctypes when available, nvidia-smi as fallback.

    Returns the same dict as gpu_read_smi (None blanks every GPU key), so
    callers never see which route answered."""
    try:
        return _get_gpu_source().read()
    except Exception as e:
        print(f"[gpu] read error: {e}", file=sys.stderr)
        return None


def _loadavg():
    """1 and 5 minute load averages, best effort."""
    try:
        with open("/proc/loadavg") as f:
            return [float(x) for x in f.read().split()[:2]]
    except (OSError, ValueError):
        return [None, None]


def _is_physical_iface(iface: str) -> bool:
    """True when the network interface is backed by a kernel device."""
    return Path("/sys/class/net", iface, "device").exists()


def _net_io():
    """Total rx/tx bytes from /proc/net/dev (physical NICs preferred)."""
    phys_rx = phys_tx = 0
    all_rx = all_tx = 0
    has_phys = False
    try:
        with open("/proc/net/dev") as f:
            for line in f:
                if ":" not in line:
                    continue
                iface, data = line.split(":", 1)
                iface = iface.strip()
                if iface == "lo":
                    continue
                fields = data.split()
                rx_b, tx_b = int(fields[0]), int(fields[8])
                all_rx += rx_b
                all_tx += tx_b
                if _is_physical_iface(iface):
                    has_phys = True
                    phys_rx += rx_b
                    phys_tx += tx_b
    except (OSError, ValueError, IndexError):
        return None, None
    return (phys_rx, phys_tx) if has_phys else (all_rx, all_tx)


def _disk_io():
    """Total bytes read/written, whole block devices only.

    Partitions are skipped on purpose: /proc/diskstats reports them next to
    their parent disk with overlapping counters, so summing both would double
    the rate. A real disk has a /sys/block/<dev> entry, a partition does not.
    """
    read = write = 0
    try:
        with open("/proc/diskstats") as f:
            for line in f:
                parts = line.split()
                if len(parts) < 10:
                    continue
                dev = parts[2]
                if not dev.startswith(("sd", "nvme", "vd", "hd", "mmcblk")):
                    continue
                if not Path("/sys/block", dev).exists():
                    continue                     # partition, already counted
                read += int(parts[5]) * SECTOR
                write += int(parts[9]) * SECTOR
    except (OSError, ValueError, IndexError):
        return None, None
    return read, write


# All per-core cpufreq counters, globbed once: the set does not change while
# the machine runs, and globbing every tick would cost more than the reads.
CPU_FREQ_FILES = sorted(
    Path("/sys/devices/system/cpu").glob("cpu[0-9]*/cpufreq/scaling_cur_freq"))


def _disk_usage(path: str = "/"):
    """(bytes free for the user, filesystem size) of a mount point.

    f_bavail, not f_bfree: the reserve root keeps for itself is not space a
    dashboard should advertise as available.
    """
    try:
        st = os.statvfs(path)
    except OSError:
        return None, None
    return st.f_bavail * st.f_frsize, st.f_blocks * st.f_frsize


class Sample(dict):
    """Sample dictionary supporting lazy on-demand readers for unused sensors.

    Unused sensors (such as psu_fan_rpm) stay wired and readable via s[key] or
    s.get(key) without paying their sysfs/USB polling cost on every tick.
    """

    def __init__(self, data, lazy=None):
        super().__init__(data)
        self._lazy = dict(lazy) if lazy else {}

    def __missing__(self, key):
        if key in self._lazy:
            val = self._lazy.pop(key)()
            self[key] = val
            return val
        raise KeyError(key)

    def get(self, key, default=None):
        if key in self or key in self._lazy:
            return self[key]
        return default


class App:
    """Keeps state between samples (peaks, rates, RAPL)."""

    def __init__(self):
        self.st = {
            "peaks": {},
            "rapl": None, "rapl_t": None,
        }
        # (row, col) -> recent numeric values, for the sparklines
        self.history = defaultdict(lambda: deque(maxlen=HISTORY_LEN))
        self._slow_cache = {}
        self._gpu_fails = 0
        self._gpu_park_until = -math.inf
        self._lost_hwmons = set()
        self._hwmon_probe_t = -math.inf

    # --- data sources ---

    def _cached(self, key, t_now, ttl, reader):
        """Return a cached sensor reading until ttl seconds have elapsed."""
        if ttl > 0 and key in self._slow_cache:
            cached_t, cached_val = self._slow_cache[key]
            if (t_now - cached_t) < ttl:
                return cached_val
        val = reader()
        self._slow_cache[key] = (t_now, val)
        return val

    def _read_gpu(self, t_now):
        """Read GPU telemetry with backoff when the GPU read persistently fails."""
        if t_now < self._gpu_park_until:
            return None
        gpu = gpu_read()
        if gpu is not None:
            self._gpu_fails = 0
            return gpu
        self._gpu_fails += 1
        if self._gpu_fails >= GPU_FAIL_LIMIT:
            self._gpu_park_until = t_now + GPU_COOLDOWN_S
            self._gpu_fails = 0
            print(f"[gpu] GPU read failed {GPU_FAIL_LIMIT}x, "
                  f"pausing checks for {GPU_COOLDOWN_S:.0f}s", file=sys.stderr)
        return None

    def _refresh_hwmons(self, t_now):
        """Re-probe hwmon sysfs paths if a previously detected device vanished."""
        global CPUTEMP, CPU_TEMP_ATTR, CCD1_TEMP_ATTR, CCD2_TEMP_ATTR, NVMES, CORSAIR
        newly_lost = set()
        if CPUTEMP is not None and not CPUTEMP.is_dir():
            newly_lost.add("cpu")
        if any(not n.is_dir() for n in NVMES):
            newly_lost.add("nvme")
        if CORSAIR is not None and hwmon_name(CORSAIR) not in ("corsairpsu", "corsair-psu"):
            newly_lost.add("psu")

        fresh = newly_lost - self._lost_hwmons
        self._lost_hwmons |= newly_lost
        if not self._lost_hwmons:
            return
        if not fresh and (t_now - self._hwmon_probe_t) < HWMON_REPROBE_S:
            return
        self._hwmon_probe_t = t_now

        if "cpu" in self._lost_hwmons:
            cpu = find_hwmon("k10temp", "coretemp")
            if cpu is not None:
                CPUTEMP = cpu
                CPU_TEMP_ATTR = find_hwmon_attr(
                    CPUTEMP, "Tctl", "Tdie", "Package id 0", fallback="temp1_input")
                CCD1_TEMP_ATTR = find_hwmon_attr(CPUTEMP, "Tccd1")
                CCD2_TEMP_ATTR = find_hwmon_attr(CPUTEMP, "Tccd2")
                self._lost_hwmons.discard("cpu")
                print(f"[hwmon] re-detected cpu_temp: {cpu.name}", file=sys.stderr)
        if "nvme" in self._lost_hwmons:
            nvmes = nvme_hwmons()
            if nvmes:
                NVMES = nvmes
                self._slow_cache.pop("nvme_temps", None)
                self._lost_hwmons.discard("nvme")
                print(f"[hwmon] re-detected nvme: {len(nvmes)} drive(s)", file=sys.stderr)
        if "psu" in self._lost_hwmons:
            psu = find_hwmon("corsairpsu", "corsair-psu")
            if psu is not None:
                CORSAIR = psu
                for k in ("psu_vrm", "psu_fan_pct", "rail12"):
                    self._slow_cache.pop(k, None)
                self._lost_hwmons.discard("psu")
                print(f"[hwmon] re-detected psu: {psu.name}", file=sys.stderr)

    def sample(self):
        t = time.monotonic()
        self._refresh_hwmons(t)
        ttl = SLOW_SENSOR_SECONDS
        disk_free, disk_total = self._cached(
            "disk_usage", t, ttl, _disk_usage)
        s = {
            "t": t,
            "cpu_pct": psutil.cpu_percent(None),
            "cpu_core_max": _core_max(),
            "cpu_temp": hwmon_scaled(CPUTEMP, CPU_TEMP_ATTR, 1000),
            "ccd1_temp": hwmon_scaled(CPUTEMP, CCD1_TEMP_ATTR, 1000),
            "ccd2_temp": hwmon_scaled(CPUTEMP, CCD2_TEMP_ATTR, 1000),
            "cpu_clk": self._cpu_clk(),
            "gpu": self._read_gpu(t),
            # one slot per drive, None when that drive is not reporting: keeps
            # every temperature aligned with its controller instead of shifting
            # the whole list when a sensor goes away
            "nvme_temps": self._cached(
                "nvme_temps", t, ttl,
                lambda: [hwmon_scaled(n, "temp1_input", 1000) for n in NVMES]),
            "psu_w": hwmon_scaled(CORSAIR, "power1_input", 1e6),
            "psu_vrm": self._cached(
                "psu_vrm", t, ttl,
                lambda: hwmon_scaled(CORSAIR, "temp1_input", 1000)),
            "psu_fan_pct": self._cached(
                "psu_fan_pct", t, ttl,
                lambda: hwmon_scaled(CORSAIR, "pwm1", 2.55)),  # 0-255 -> %
            "rail12": self._cached(
                "rail12", t, ttl,
                lambda: hwmon_scaled(CORSAIR, "in1_input", 1000)),
            "ram": psutil.virtual_memory(),
            "swap": psutil.swap_memory(),
            "load": _loadavg(),
            "disk_free": disk_free,
            "disk_total": disk_total,
        }
        s["net_rx"], s["net_tx"] = _net_io()
        s["disk_r"], s["disk_w"] = _disk_io()
        return Sample(s, lazy={
            # Avoid a ~2 ms USB control transfer every tick while no key shows RPM.
            "psu_fan_rpm": lambda: hwmon_value(CORSAIR, "fan1_input"),
        })

    @staticmethod
    def _cpu_clk():
        """Highest current core clock, in GHz.

        Reading only cpu0 reported the core that happened to run the sampler and
        missed boost on the others; the max over all cores is what "CLK" means
        on a dashboard. Unreadable counters are skipped, None if none is left.
        """
        best = None
        for path in CPU_FREQ_FILES:
            try:
                khz = int(path.read_text())
            except (OSError, ValueError):
                continue
            if best is None or khz > best:
                best = khz
        return None if best is None else best / 1e6      # kHz -> GHz

    def cpu_pwr(self, s):
        """CPU package power from RAPL.

        On the warm-up tick (when RAPL reads a baseline for the first time),
        returns None rather than mixing in the fallback metric. Fallback when
        RAPL is missing or unreadable: PSU total minus GPU draw (clamped to
        >= 0).
        """
        e = None
        if RAPL is not None:
            try:
                e = int(RAPL.read_text())
            except (OSError, ValueError):
                e = None

        t = s["t"]
        prev, prev_t = self.st["rapl"], self.st["rapl_t"]
        self.st["rapl"], self.st["rapl_t"] = e, t

        if e is not None:
            if prev is None or prev_t is None:
                return None
            de, dt = e - prev, t - prev_t
            if de < 0 and RAPL_RANGE:        # counter wrap-around
                de += RAPL_RANGE
            if dt > 0 and de >= 0:
                return de / dt / 1e6         # uJ -> W
            return None

        psu = s.get("psu_w")
        gpu = (s.get("gpu") or {}).get("power")
        if psu is not None and gpu is not None:
            return max(0.0, psu - gpu)
        return None

    def peak(self, key, value, t_now):
        """Rolling peak over the last PEAK_WINDOW seconds.

        Samples older than the horizon are dropped, so a single hot spike does
        not pin the MAX key forever.
        """
        window = self.st["peaks"].setdefault(key, deque())
        cutoff = t_now - PEAK_WINDOW
        while window and window[0][0] < cutoff:
            window.popleft()
        if value is not None:
            window.append((t_now, value))
        return max((v for _, v in window), default=None)

    def reset_peak(self, key):
        """Clear the rolling peak history for one key (e.g. 'cpu' or 'gpu')."""
        self.st["peaks"].pop(key, None)

    def reset_baselines(self):
        """Drop differential baselines after a pause so rates/RAPL do not spike."""
        self.st["rapl"] = None
        self.st["rapl_t"] = None
        for k in ("net_rx", "net_tx", "disk_r", "disk_w"):
            self.st.pop(k, None)
        self._slow_cache.clear()

    def rate(self, key, value_now, t_now):
        """Rate from a cumulative counter (bytes/s)."""
        if value_now is None:
            return None
        prev = self.st.get(key)
        self.st[key] = (value_now, t_now)
        if prev is None:
            return None
        delta = value_now - prev[0]
        if delta < 0:
            return None
        dt = t_now - prev[1]
        return delta / dt if dt > 0 else 0.0


# ---------------- Widgets ----------------
# (row, column, label, kind, getter(App, sample)->value, warn, crit)
# kind: pct=bar+%, temp, temppair, peak, w, ghz, gb, v, rpm, loadpair, clock, rate

APP = App()

# Set by the SIGTERM/SIGINT handler; checked by the render loop.
_STOP = False
_STOP_EVENT = threading.Event()
_WAKE_EVENT = threading.Event()

def _nvme_temp(s, index):
    """Temperature of the index-th NVMe drive, None when it has no reading."""
    temps = s["nvme_temps"]
    return temps[index] if len(temps) > index else None


WIDGETS = [
    # --- Row 0: CPU ---
    (0, 0, "UTIL", "pct",  lambda a, s: s["cpu_pct"], 60, 85),
    (0, 1, "TEMP", "temp", lambda a, s: s["cpu_temp"], 75, 90),
    (0, 2, "MAX",  "peak", lambda a, s: a.peak("cpu", s["cpu_temp"], s["t"]),
     75, 90),
    (0, 3, "CLK",  "ghz",  lambda a, s: s["cpu_clk"], 0, 0),
    (0, 4, "PWR",  "w",    lambda a, s: a.cpu_pwr(s), 0, 0),
    (0, 5, "LOAD", "loadpair", lambda a, s: tuple(s["load"]), 0, 0),
    (0, 6, "CCD", "temppair", lambda a, s: (s["ccd1_temp"], s["ccd2_temp"]), 75, 90),
    (0, 7, "CORE", "pct", lambda a, s: s["cpu_core_max"], 90, 101),
    # --- Row 1: GPU ---
    (1, 0, "UTIL", "pct",  lambda a, s: (s["gpu"] or {}).get("util"), 60, 85),
    (1, 1, "TEMP", "temp", lambda a, s: (s["gpu"] or {}).get("temp"), 75, 85),
    (1, 2, "MAX",  "peak", lambda a, s: a.peak(
        "gpu", (s["gpu"] or {}).get("temp"), s["t"]), 75, 85),
    (1, 3, "CLK",  "ghz",  lambda a, s: (s["gpu"] or {}).get("clk"), 0, 0),
    (1, 4, "PWR",  "w",    lambda a, s: (s["gpu"] or {}).get("power"),
     GPU_W_WARN, GPU_W_CRIT),
    (1, 5, "FAN",  "pct",  lambda a, s: (s["gpu"] or {}).get("fan"), 70, 90),
    (1, 6, "VRAM", "pct",  lambda a, s: (
        (s["gpu"]["mem_used"] / s["gpu"]["mem_total"] * 100)
        if (s["gpu"] and s["gpu"].get("mem_used") is not None
            and s["gpu"].get("mem_total")) else None), 75, 90),
    (1, 7, "MEM",  "gb",   lambda a, s: (
        (s["gpu"]["mem_used"] / 1024)
        if s["gpu"] and s["gpu"].get("mem_used") is not None else None), 0, 0),
    # --- Row 2: System ---
    (2, 0, "TIME", "clock", lambda a, s: (
        datetime.now().strftime("%H:%M"),
        time.time() - psutil.boot_time()), 0, 0),
    (2, 1, "NV1",  "temp", lambda a, s: _nvme_temp(s, 0), 70, 80),
    (2, 2, "NV2",  "temp", lambda a, s: _nvme_temp(s, 1), 70, 80),
    (2, 3, "NV3",  "temp", lambda a, s: _nvme_temp(s, 2), 70, 80),
    (2, 4, "DSK",  "gb",   lambda a, s: (
        None if s["disk_free"] is None else s["disk_free"] / 1024 ** 3), 0, 0),
    (2, 5, "SWAP", "pct",  lambda a, s: s["swap"].percent, 50, 80),
    (2, 6, "RAM",  "pct",  lambda a, s: s["ram"].percent, 70, 90),
    (2, 7, "MEM",  "gb",   lambda a, s: s["ram"].used / 1024 ** 3, 0, 0),
    # --- Row 3: I/O (0-3), power supply (4-7) ---
    (3, 0, "DOWN",  "rate", lambda a, s: a.rate(
        "net_rx", s["net_rx"], s["t"]), 0, 0),
    (3, 1, "UP",    "rate", lambda a, s: a.rate(
        "net_tx", s["net_tx"], s["t"]), 0, 0),
    (3, 2, "READ",  "rate", lambda a, s: a.rate(
        "disk_r", s["disk_r"], s["t"]), 0, 0),
    (3, 3, "WRITE", "rate", lambda a, s: a.rate(
        "disk_w", s["disk_w"], s["t"]), 0, 0),
    (3, 4, "PSU",   "w",    lambda a, s: s["psu_w"], PSU_W_WARN, PSU_W_CRIT),
    (3, 5, "FAN",   "pct",  lambda a, s: s["psu_fan_pct"], 70, 90),
    (3, 6, "VRM",   "temp", lambda a, s: s["psu_vrm"], 55, 65),
    (3, 7, "12V",   "v",    lambda a, s: s["rail12"], 0, 0),
]

# Per-key data that is not part of the WIDGETS tuple, keyed by (row, col).

# Keys that get a sparkline in the bottom zone. Keys with a bar or a sub-line
# are excluded by construction: the bottom zone holds exactly one thing.
HISTORY_KEYS = {
    (0, 1),     # CPU TEMP
    (0, 4),     # CPU PWR
    (1, 1),     # GPU TEMP
    (1, 4),     # GPU PWR
    (3, 4),     # PSU
    (3, 0),     # DOWN
    (3, 1),     # UP
    (3, 2),     # READ
    (3, 3),     # WRITE
}

# Top-right unit, drawn in COL_TITLE at size 11 when it fits next to the label.
UNITS = {
    (3, 0): "B/s",      # DOWN
    (3, 1): "B/s",      # UP
    (3, 2): "B/s",      # READ
    (3, 3): "B/s",      # WRITE
}

# Bottom-zone sub-line: callable(App, sample) -> str | None. None means "draw
# nothing", which is also the answer for a missing sensor (never a fake total).
SUBS = {
    # GPU MEM: used / total VRAM, both from the same GPU sample
    (1, 7): lambda a, s: (
        f"/{s['gpu']['mem_total'] / 1024:.0f}G"
        if s["gpu"] and s["gpu"].get("mem_total") else None),
    # RAM MEM: used / total system RAM, from the psutil virtual_memory sample
    (2, 7): lambda a, s: (
        f"/{s['ram'].total / 1024 ** 3:.0f}G"
        if getattr(s["ram"], "total", None) else None),
    # DSK: free / total on the root filesystem, one statvfs per tick
    (2, 4): lambda a, s: (
        (f"/{s['disk_total'] / 1024 ** 4:.1f}T"
         if s["disk_total"] >= 1024 ** 4
         else f"/{s['disk_total'] / 1024 ** 3:.0f}G")
        if s.get("disk_total") else None),
}


def _check_layout(widgets, per_key_tables):
    """Fail loudly if the deck layout is not exactly the 8x4 grid.

    A duplicated or missing (row, col) silently leaves a key stale or dark, and
    a per-key dict pointing at a cell that no longer exists fails just as
    quietly - both are cheap to catch here and expensive to notice on the deck.
    """
    grid = {(row, col) for row in range(4) for col in range(COLS)}
    cells = [(row, col) for row, col, *_ in widgets]
    dupes = sorted({c for c in cells if cells.count(c) > 1})
    if dupes or set(cells) != grid:
        raise RuntimeError(
            f"WIDGETS must cover the 4x{COLS} grid exactly once: "
            f"duplicates={dupes}, missing={sorted(grid - set(cells))}")
    for name, table in per_key_tables.items():
        stray = sorted(set(table) - grid)
        if stray:
            raise RuntimeError(
                f"{name} points at cells outside the grid: {stray}")


_check_layout(WIDGETS, {"HISTORY_KEYS": HISTORY_KEYS, "UNITS": UNITS,
                        "SUBS": SUBS})


def print_layout():
    """Four lines of eight labels in grid order (used by --preview)."""
    by_cell = {(w[0], w[1]): w[2] for w in WIDGETS}
    for row in range(4):
        labels = (f"{by_cell[(row, c)]:<6s}" for c in range(COLS))
        print("  " + "".join(labels).rstrip())


# ---------------- Formatting ----------------

def fmt_rate(bps):
    if bps is None or bps < 0:
        return "--"
    if bps >= 1e9:
        return f"{bps / 1e9:.1f}G"
    if bps >= 1e6:
        return f"{bps / 1e6:.1f}M"
    if bps >= 1e3:
        return f"{bps / 1e3:.0f}K"
    return f"{bps:.0f}"


def fmt_uptime(sec):
    """Uptime for the TIME sub-line: 'up 3d 04h', 'up 4h 07m', 'up 12m'."""
    if sec is None:
        return None
    d, r = divmod(int(sec), 86400)
    h, r = divmod(r, 3600)
    m = r // 60
    if d:
        return f"up {d}d {h:02d}h"
    if h:
        return f"up {h}h {m:02d}m"
    return f"up {m}m"


def key_color(v, warn, crit):
    if v is None:
        return COL_OFF
    if v >= crit:
        return COL_CRIT
    if v >= warn:
        return COL_WARN
    return COL_OK


def ratio_color(ratio, warn, crit):
    """key_color() for a normalised ratio, with fixed non-zero thresholds."""
    if ratio is None:
        return COL_OFF
    return key_color(ratio, warn, crit)


def load_color(value):
    """LOAD color from load / core count (warn >= 70 %, crit >= 100 %)."""
    if value is None:
        return COL_OFF
    return ratio_color(value / CPU_COUNT, LOAD_WARN_RATIO, LOAD_CRIT_RATIO)


def rail_color(value):
    """12 V color from the relative deviation from 12.00 V."""
    if value is None:
        return COL_OFF
    dev_pct = abs(value - RAIL12_NOMINAL) / RAIL12_NOMINAL * 100.0
    return ratio_color(dev_pct, RAIL12_WARN_PCT, RAIL12_CRIT_PCT)


def resolve_sub(row, col, s):
    """Sub-line for one key, or None when it has none / the data is missing."""
    fn = SUBS.get((row, col))
    if fn is None:
        return None
    try:
        return fn(APP, s)
    except Exception:
        return None


def spark_points(values, box=SPARK_BOX, min_span=None, floor=None):
    """Polyline points for a sparkline, scaled min-max inside box."""
    x0, y0, x1, y1 = box
    lo, hi = min(values), max(values)
    if floor is not None:
        lo = min(lo, floor)
    # Minimum span guard: a flat window must render as a flat line in the
    # middle of the zone instead of magnifying sensor noise to full height.
    guard = max(abs(hi), abs(lo), 1.0) * SPARK_MIN_SPAN
    if min_span is not None:
        guard = max(guard, min_span)
    if hi - lo < guard:
        if floor is not None:
            hi = lo + guard
        else:
            mid = (hi + lo) / 2
            lo, hi = mid - guard / 2, mid + guard / 2
    span = hi - lo
    step = (x1 - x0) / (len(values) - 1)
    return [(x0 + i * step, y1 - (v - lo) / span * (y1 - y0))
            for i, v in enumerate(values)]


def _spark_params(kind, cell):
    """(min_span, floor) scaling parameters for a sparkline key."""
    if kind in ("temp", "peak"):
        return (5.0, None)
    if kind == "w":
        if cell == (3, 4):
            return (PSU_POWER_MAX * 0.10, None)
        if cell == (1, 4):
            return (GPU_POWER_MAX * 0.10, None)
        return (25.0, None)
    if kind == "rate":
        return (1024.0, 0.0)
    return (None, None)


def _blend(c1, c2, alpha: float):
    """Linear RGB blend from c1 toward c2 by alpha in [0, 1]."""
    return tuple(int(c1[i] + (c2[i] - c1[i]) * alpha) for i in range(3))


@functools.lru_cache(maxsize=4)
def _bar_mask(w: int, h: int, radius: int) -> Image.Image:
    """2x supersampled rounded-pill alpha mask for crisp progress bars."""
    m = Image.new("L", (w * 2, h * 2), 0)
    ImageDraw.Draw(m).rounded_rectangle(
        (0, 0, w * 2 - 1, h * 2 - 1), radius=radius * 2, fill=255)
    return m.resize((w, h), Image.LANCZOS)


def _draw_bar(img: Image.Image, ratio: float, color, track_color):
    """Draw an antialiased pill progress bar inside BAR_BOX."""
    x0, y0, x1, y1 = BAR_BOX
    bar_w, bar_h = x1 - x0, y1 - y0 + 1
    strip = Image.new("RGB", (bar_w, bar_h), track_color)
    fill_w = int(round(bar_w * ratio))
    if ratio > 0 and fill_w < 2:
        fill_w = 2
    if fill_w > 0:
        sd = ImageDraw.Draw(strip)
        if fill_w >= 8:
            sd.rounded_rectangle((0, 0, fill_w - 1, bar_h - 1),
                                 radius=4, fill=color)
        else:
            sd.rectangle((0, 0, fill_w - 1, bar_h - 1), fill=color)
    img.paste(strip, (x0, y0), _bar_mask(bar_w, bar_h, 4))
    strip.close()


def _draw_sparkline(img: Image.Image, values, color, bg, min_span=None, floor=None):
    """Draw a 2x supersampled sparkline with soft area fill and end dot."""
    x0, y0, x1, y1 = SPARK_BOX
    w, h = x1 - x0, y1 - y0
    hi = Image.new("RGB", (w * 2, h * 2), bg)
    hd = ImageDraw.Draw(hi)
    pts = spark_points(values, box=(2, 3, w * 2 - 4, h * 2 - 3),
                       min_span=min_span, floor=floor)
    poly = [(pts[0][0], h * 2 - 1)] + pts + [(pts[-1][0], h * 2 - 1)]
    hd.polygon(poly, fill=_blend(bg, color, 0.22))
    hd.line(pts, fill=color, width=4, joint="curve")
    ex, ey = pts[-1]
    hd.ellipse((ex - 3.5, ey - 3.5, ex + 3.5, ey + 3.5), fill=color)
    lo = hi.resize((w, h), Image.LANCZOS)
    img.paste(lo, (x0, y0))
    lo.close()
    hi.close()


def render_key(label, kind, value, warn=0, crit=0, cell=None, unit=None,
               sub=None, history=None) -> Image.Image:
    """Render a 96x96 key following the graphic rules.

    cell/unit/sub/history come from the per-key dicts (ACCENTS, UNITS, SUBS,
    App.history) and are all optional: without them the key falls back to the
    plain label + value layout.
    """
    size_max = 40
    suffix = ""
    temppair_rows = None
    if value is None:
        text, ratio, color = "--", None, COL_OFF
    elif kind == "temppair":
        t1, t2 = value
        ratio = None
        if t1 is None and t2 is None:
            text, color = "--", COL_OFF
        elif t2 is None:
            # Single-CCD fallback: keep the centered single-temperature layout.
            text, color = f"{t1:.0f}°", key_color(t1, warn, crit)
        else:
            c1 = key_color(t1, warn, crit)
            c2 = key_color(t2, warn, crit)
            color = COL_CRIT if (c1 == COL_CRIT or c2 == COL_CRIT) else COL_VALUE
            temppair_rows = (
                ("C1", "--" if t1 is None else f"{t1:.0f}°", c1, 44),
                ("C2", "--" if t2 is None else f"{t2:.0f}°", c2, 74),
            )
    elif kind == "clock":
        # (HH:MM, uptime seconds): the clock leads, the uptime goes underneath
        clock, up_sec = value
        text = clock
        if sub is None:
            sub = fmt_uptime(up_sec)      # same bottom-zone path as SUBS
        ratio, color = None, COL_VALUE
    elif kind == "loadpair":
        # (1 min, 5 min): the 1 min value leads, the 5 min one goes underneath
        load1, load5 = value
        text = "--" if load1 is None else f"{load1:.2f}"
        if sub is None and load5 is not None:
            sub = f"5m {load5:.2f}"       # same bottom-zone path as SUBS
        ratio, color = None, load_color(load1)
        size_max = 36          # two decimals: a little smaller than "412W"
    else:
        ratio = None
        color = COL_VALUE
        if kind == "pct":
            text, suffix = f"{value:.0f}", "%"
            ratio = max(0.0, min(1.0, value / 100.0))
            color = key_color(value, warn, crit)
        elif kind in ("temp", "peak"):
            text = f"{value:.0f}°"
            color = key_color(value, warn, crit)
        elif kind == "w":
            text, suffix = f"{value:.0f}", "W"
            # crit == 0 means "no thresholds" (key_color would return CRIT)
            color = key_color(value, warn, crit) if crit else COL_VALUE
        elif kind == "ghz":
            text, suffix = f"{value:.1f}", "G"
        elif kind == "gb":
            text = f"{value:.0f}" if value >= 100 else f"{value:.1f}"
            suffix = "G"
        elif kind == "v":
            text, suffix = f"{value:.1f}", "V"
            color = rail_color(value)
        elif kind == "rpm":
            text = f"{value:.0f}"
        elif kind == "rate":
            s = fmt_rate(value)
            if s.endswith(("K", "M", "G")):
                text, suffix = s[:-1], s[-1]
            else:
                text = s
        else:
            text = f"{value}"

    # Vertical centre of the value.
    cy = VALUE_CY

    # A key that reached its critical threshold gets a dark red background so
    # the state is visible from across the room, not just from the glyph color.
    accent = ACCENTS.get(cell)
    if color == COL_CRIT:
        bg = COL_BG_CRIT
    elif accent is not None:
        bg = _blend(COL_BG, accent, BG_TINT_ALPHA)
    else:
        bg = COL_BG

    img = Image.new("RGB", (KEY_W, KEY_H), bg)
    d = ImageDraw.Draw(img)
    if accent is not None:
        strip = COL_CRIT if bg == COL_BG_CRIT else accent
        d.rectangle((0, 0, KEY_W - 1, 2), fill=strip)
        d.line((0, 3, KEY_W - 1, 3), fill=_blend(bg, strip, 0.35))
    if bg == COL_BG_CRIT:
        d.rectangle((0, 0, KEY_W - 1, KEY_H - 1),
                    outline=_blend(COL_BG_CRIT, COL_CRIT, 0.45))

    f_label = font(LABEL_SIZE)
    d.text(LABEL_XY, label, font=f_label, fill=COL_TITLE)

    # Top-right unit, dropped for this key only when the label would collide.
    if unit:
        f_unit = font(UNIT_SIZE)
        gap = 4
        room = UNIT_XY[0] - LABEL_XY[0] - d.textlength(label, font=f_label)
        if d.textlength(unit, font=f_unit) + gap <= room:
            d.text(UNIT_XY, unit, font=f_unit, fill=COL_TITLE, anchor="rm")

    if temppair_rows is not None:
        f_tag = font(14)
        max_row_w = 90 - 8
        for tag, val_text, val_color, row_y in temppair_rows:
            tag_w = d.textlength(tag, font=f_tag)
            size = 30
            while size > 18:
                f_val = font(size)
                if tag_w + 4 + d.textlength(val_text, font=f_val) <= max_row_w:
                    break
                size -= 2
            else:
                f_val = font(size)
            d.text((8, row_y), tag, font=f_tag, fill=COL_TITLE, anchor="lm")
            d.text((90, row_y), val_text, font=f_val, fill=val_color, anchor="rm")
    elif suffix:
        size = size_max
        while size > 20:
            f_val = font(size)
            f_suf = font(max(14, int(round(size * 0.66))))
            w_main = d.textlength(text, font=f_val)
            w_suf = d.textlength(suffix, font=f_suf)
            if w_main + 1 + w_suf <= VALUE_MAX_W:
                break
            size -= 2
        else:
            f_val = font(size)
            f_suf = font(max(14, int(round(size * 0.66))))
            w_main = d.textlength(text, font=f_val)
            w_suf = d.textlength(suffix, font=f_suf)
        _, top, _, bot = f_val.getbbox(text, anchor="ls")
        by = cy - (top + bot) / 2.0
        x0 = (KEY_W - (w_main + 1 + w_suf)) / 2.0
        d.text((x0, by), text, font=f_val, fill=color, anchor="ls")
        d.text((x0 + w_main + 1, by), suffix, font=f_suf,
               fill=_blend(bg, color, 0.78), anchor="ls")
    else:
        size = size_max
        while size > 20 and d.textlength(text, font=font(size)) > VALUE_MAX_W:
            size -= 2
        f_val = font(size)
        # anchor="mm" pins the optical centre, so keys where the font had to
        # shrink ("12.06") line up with the ones that did not ("45").
        if text.endswith("°"):
            w_all = d.textlength(text, font=f_val)
            w_deg = d.textlength("°", font=f_val)
            cx = min(KEY_W / 2 + w_deg / 2.0, KEY_W - 3 - w_all / 2.0)
        else:
            cx = KEY_W / 2
        d.text((cx, cy), text, font=f_val, fill=color, anchor="mm")

    if temppair_rows is None:
        if ratio is not None:  # bar only on UTIL/VRAM/RAM/FAN
            if bg == COL_BG_CRIT:
                track_color = COL_TRACK_CRIT
            elif accent is not None:
                track_color = _blend(COL_TRACK, accent, 0.14)
            else:
                track_color = COL_TRACK
            _draw_bar(img, ratio, color, track_color)
        elif sub:              # bottom zone: bar wins, then the sub-line
            size_sub = SUB_SIZE
            while (size_sub > 9
                   and d.textlength(sub, font=font(size_sub)) > SUB_MAX_W):
                size_sub -= 1          # e.g. 'up 999d 23h': shrink this key only
            d.text((KEY_W / 2, SUB_CY), sub, font=font(size_sub), fill=COL_SUB,
                   anchor="mm")
        elif history is not None and len(history) > 1:
            spark_color = COL_TITLE if color == COL_VALUE else color
            min_span, floor = _spark_params(kind, cell)
            _draw_sparkline(img, history, spark_color, bg,
                            min_span=min_span, floor=floor)

    return img


# ---------------- Main app ----------------

def push_key(deck, pushed, key, native):
    """Send one frame unless the key already shows exactly these bytes.

    The comparison happens on the encoded frame, not on the sensor value: an
    unchanged value can still need a new picture (the sparkline advancing, a
    value crossing its warn threshold and flipping colour), and comparing the
    bytes we are about to send covers every case for free.

    Returns True when the frame went out. The cache is written only after a
    successful write: if the HID call fails, the frame stays owed to the key.
    """
    if pushed.get(key) == native:
        return False
    deck.set_key_image(key, native)
    pushed[key] = native
    return True


def run(deck):
    """One connection cycle: the frame cache lives here and starts empty.

    run() is re-entered by main() after every error or unplug, and it resets
    the device on entry, so the keys come back blank and must be repainted
    even when their values never changed. A cache shared between cycles would
    skip those "unchanged" frames and leave the keys dark forever.

    Skipping the identical frames is what the USB push costs: ~27 ms for all
    32 keys, ~4.5 ms measured when only the changed ones are sent.
    """
    brightness = BRIGHTNESS
    deck.reset()
    deck.set_brightness(brightness)
    print(f"Connected: {deck.deck_type()} (serial {deck.get_serial_number()})")
    psutil.cpu_percent(None)  # calibrate the first sample
    psutil.cpu_percent(None, percpu=True)  # separate baseline for CORE

    if not _STOP:
        _STOP_EVENT.clear()
        _WAKE_EVENT.clear()

    events = queue.SimpleQueue()

    def on_key(_deck, key, pressed):
        if pressed:
            events.put(key)
            _WAKE_EVENT.set()

    if hasattr(deck, "set_key_callback"):
        deck.set_key_callback(on_key)

    pushed = {}                                 # key -> frame on the key now
    rendered = {}                               # key -> last rendered input spec
    next_tick = time.monotonic()
    try:
        while not _STOP:
            while True:
                try:
                    key = events.get_nowait()
                except queue.Empty:
                    break
                if brightness == 0:
                    brightness = next_brightness(0)
                    deck.set_brightness(brightness)
                    APP.reset_baselines()
                    psutil.cpu_percent(None)
                    psutil.cpu_percent(None, percpu=True)
                    next_tick = time.monotonic()
                    print(f"Brightness: {brightness}%")
                elif key == KEY_TIME:
                    brightness = next_brightness(brightness)
                    deck.set_brightness(brightness)
                    state = "paused" if brightness == 0 else f"{brightness}%"
                    print(f"Brightness: {state}")
                elif key == KEY_CPU_MAX:
                    APP.reset_peak("cpu")
                    print("Reset peak: CPU MAX")
                elif key == KEY_GPU_MAX:
                    APP.reset_peak("gpu")
                    print("Reset peak: GPU MAX")

            if brightness == 0:
                _WAKE_EVENT.clear()
                if not _STOP and events.empty():
                    _WAKE_EVENT.wait(3.0)
                if not _STOP and not deck.is_open():
                    raise IOError("Stream Deck disconnected")
                continue

            s = APP.sample()
            for row, col, label, kind, getter, warn, crit in WIDGETS:
                try:
                    value = getter(APP, s)
                except Exception as e:
                    print(f"[{label}] {e}", file=sys.stderr)
                    value = None
                history = None
                if (row, col) in HISTORY_KEYS:
                    if isinstance(value, (int, float)):
                        APP.history[(row, col)].append(float(value))
                    history = APP.history[(row, col)]
                unit = UNITS.get((row, col))
                sub = resolve_sub(row, col, s)
                key = row * COLS + col
                spec_val = ((value[0], fmt_uptime(value[1]))
                            if kind == "clock" and value is not None else value)
                spec = (label, kind, spec_val, warn, crit, unit, sub,
                        tuple(history) if history else None)
                if key in pushed and rendered.get(key) == spec:
                    continue
                img = render_key(label, kind, value, warn, crit,
                                 cell=(row, col),
                                 unit=unit,
                                 sub=sub,
                                 history=history)
                try:
                    native = PILHelper.to_native_key_format(deck, img)
                finally:
                    img.close()
                try:
                    push_key(deck, pushed, key, native)
                    rendered[key] = spec
                except Exception as e:
                    print(f"[deck] set_key_image({key}): {e}", file=sys.stderr)
                    raise

            # fixed-rate loop: sleep the remainder instead of drifting
            next_tick += UPDATE_SECONDS
            delay = next_tick - time.monotonic()
            if delay < 0:                    # fell behind: resync, no bursts
                next_tick = time.monotonic()
                delay = 0
            _WAKE_EVENT.clear()
            if not _STOP and events.empty() and delay > 0:
                _WAKE_EVENT.wait(delay)
                if not events.empty():
                    next_tick = time.monotonic()
    finally:
        if hasattr(deck, "set_key_callback"):
            try:
                deck.set_key_callback(None)
            except Exception:
                pass
        # leaving the keys lit on stale numbers looks like a live dashboard
        try:
            deck.reset()
            deck.set_brightness(0)
        except Exception:
            pass


def _graceful_sigterm(signum, frame):
    """Request a clean shutdown: the main loop exits and blanks the deck."""
    global _STOP
    _STOP = True
    _STOP_EVENT.set()
    _WAKE_EVENT.set()


def _shutdown(deck, code: int = 0):
    """Blank the keys and leave without running hidapi's atexit hook.

    The streamdeck library registers hid_exit() with atexit; calling it from
    Python's normal shutdown races the libusb event thread and aborts the
    process (usbi_mutex_destroy assertion). We therefore reset the deck, flush
    the streams and skip interpreter teardown with os._exit().
    """
    if deck is not None:
        try:
            deck.reset()
            deck.set_brightness(0)
        except Exception:
            pass
    try:
        sys.stdout.flush()
        sys.stderr.flush()
    except Exception:
        pass
    os._exit(code)


def pick_deck(decks):
    """Return the first attached Stream Deck matching the 4x8 XL layout."""
    for d in decks:
        try:
            if d.key_layout() == (ROWS, COLS):
                return d
        except Exception:
            continue
    return None


def main():
    manager = DeviceManager()
    print("Sensors:", {
        "cpu_temp": hwmon_name(CPUTEMP),
        "nvme": [hwmon_controller(h) or h.name for h in NVMES],
        "psu": hwmon_name(CORSAIR),
        "rapl": RAPL is not None,
    })
    signal.signal(signal.SIGTERM, _graceful_sigterm)
    signal.signal(signal.SIGINT, _graceful_sigterm)

    deck = None
    while not _STOP:
        try:
            decks = manager.enumerate()
            deck = pick_deck(decks)
            if deck is None:
                if decks:
                    seen = ", ".join(
                        f"{d.deck_type()} {d.key_layout()}" for d in decks)
                    print(f"No {ROWS}x{COLS} Stream Deck found (saw: {seen}), "
                          "retrying in 3s...")
                else:
                    print("No Stream Deck found, retrying in 3s...")
                _STOP_EVENT.wait(3)
                continue
            if not deck.is_open():
                deck.open()
            run(deck)                     # returns once _STOP is set
            deck = None                   # run()'s finally already blanked it
        except Exception as e:
            print(f"Error: {type(e).__name__}: {e}", file=sys.stderr)
            if deck is not None:
                try:
                    deck.close()
                except Exception:
                    pass
            deck = None
            _STOP_EVENT.wait(3)

    _shutdown(deck)


def render_mockup(key_images: list) -> Image.Image:
    """Compose the key icons into a device mockup (product-shot style)."""
    scale = 2
    k = KEY_W * scale          # 192px key
    gap, margin, radius = 18, 38, 16
    cols, rows = COLS, len(key_images) // COLS
    body_w = cols * k + (cols - 1) * gap + 2 * margin
    body_h = rows * k + (rows - 1) * gap + 2 * margin
    pad = 50                    # outer padding for the shot
    canvas = Image.new("RGB", (body_w + 2 * pad, body_h + 2 * pad), (8, 8, 12))
    d = ImageDraw.Draw(canvas)

    # device body with vertical gradient
    top, bottom = (32, 32, 40), (16, 16, 22)
    for y in range(body_h):
        t = y / max(1, body_h - 1)
        col = tuple(int(top[i] + (bottom[i] - top[i]) * t) for i in range(3))
        d.line([(pad, pad + y), (pad + body_w, pad + y)], fill=col)
    d.rounded_rectangle([pad, pad, pad + body_w, pad + body_h], radius=radius,
                        outline=(70, 70, 82), width=2)

    # keys with rounded corners
    mask = Image.new("L", (k, k), 0)
    ImageDraw.Draw(mask).rounded_rectangle([0, 0, k - 1, k - 1], radius=12, fill=255)
    for i, img in enumerate(key_images):
        row, col = divmod(i, COLS)
        x = pad + margin + col * (k + gap)
        y = pad + margin + row * (k + gap)
        canvas.paste(img.resize((k, k), Image.LANCZOS), (x, y), mask)
        d.rounded_rectangle([x, y, x + k, y + k], radius=12, outline=(0, 0, 0), width=2)
    return canvas


def demo_history(value, phase, n=HISTORY_LEN):
    """Fixed synthetic window that ends on `value`, for the preview only.

    Deterministic on purpose: the preview image must be reproducible, and no
    sensor may be read from preview().
    """
    base = float(value)
    amp = abs(base) * 0.15 or 1.0
    pts = [base + amp * math.sin((i + phase) / 4.0) for i in range(n - 1)]
    pts.append(base)                 # last sample = the value on screen
    return pts


def preview():
    """Render the whole 8x4 deck preview (grid + device mockup) to /tmp/deck_preview.

    Values are simulated on purpose: the preview is reproducible on any machine.
    """
    out = Path("/tmp/deck_preview")
    out.mkdir(exist_ok=True)
    print("Layout:")
    print_layout()
    ram = namedtuple("Ram", "percent used total")
    swap = namedtuple("Swap", "percent")
    s = {
        "t": time.monotonic(),
        "cpu_pct": 57, "cpu_core_max": 93, "cpu_temp": 61.2, "ccd1_temp": 49.0,
        "ccd2_temp": 46.0,
        "cpu_clk": 5.24,
        "gpu": {"temp": 68.0, "util": 94, "fan": 55, "power": 412.0,
                "mem_used": 28950.0, "mem_total": 32607.0, "clk": 2.86},
        "nvme_temps": [41.0, 35.0, 29.0],
        "psu_w": 510.0, "psu_vrm": 47.0,
        "psu_fan_pct": 34, "psu_fan_rpm": 368, "rail12": 12.06,
        "ram": ram(percent=46, used=12.4 * 1024 ** 3, total=32 * 1024 ** 3),
        "load": [0.76, 0.55], "swap": swap(percent=12),
        "net_rx": 0, "net_tx": 0, "disk_r": 0, "disk_w": 0,
        "disk_free": 842.1 * 1024 ** 3, "disk_total": 1863 * 1024 ** 3,
    }
    APP.st["peaks"].clear()
    APP.st["net_rx"] = (0, s["t"])
    APP.st["net_tx"] = (0, s["t"])
    APP.st["disk_r"] = (0, s["t"])
    APP.st["disk_w"] = (0, s["t"])
    APP.history.clear()

    key_imgs = []
    grid = Image.new("RGB", (COLS * KEY_W, 4 * KEY_H), (0, 0, 0))
    for row, col, label, kind, getter, warn, crit in WIDGETS:
        if (row, col) == (0, 4):
            value = s["psu_w"] - s["gpu"]["power"]
        elif kind == "rate":
            value = 1.2e6 if "DOWN" in label or "READ" in label else 45e3
        elif kind == "clock":
            value = ("08:45", 3 * 86400 + 4 * 3600)
        else:
            value = getter(APP, s)
        history = None
        if (row, col) in HISTORY_KEYS and isinstance(value, (int, float)):
            APP.history[(row, col)].extend(
                demo_history(value, row * COLS + col))
            history = APP.history[(row, col)]
        img = render_key(label, kind, value, warn, crit, cell=(row, col),
                         unit=UNITS.get((row, col)),
                         sub=resolve_sub(row, col, s),
                         history=history)
        key_imgs.append(img)
        grid.paste(img, (col * KEY_W, row * KEY_H))
        print(f"  ({row},{col}) {label:6s} {kind:5s} -> {value}")
    grid.save(out / "deck_preview.png")
    render_mockup(key_imgs).save(out / "deck_mockup.png")
    print(f"\nPreview grid:     {out}/deck_preview.png")
    print(f"Device mockup:    {out}/deck_mockup.png")


if __name__ == "__main__":
    if "--preview" in sys.argv:
        preview()
    else:
        main()
