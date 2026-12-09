"""HWiNFO64 Shared Memory (Global\\HWiNFO_SENS_SM2) reader for per-core temps, clocks & CPU power.

Used automatically as a zero-overhead supplement/fallback when HWiNFO64 is running
with Shared Memory Support enabled — especially helpful on AMD Ryzen CPUs (e.g. 5800H)
where LibreHardwareMonitor only exposes Tctl/Tdie rather than per-core temperatures.
"""

from __future__ import annotations

import ctypes
import re
import struct
from ctypes import wintypes
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple


FILE_MAP_READ = 0x0004
HWINFO_SM_NAMES = ("Global\\HWiNFO_SENS_SM2", "HWiNFO_SENS_SM2")
HWINFO_SIGNATURE = 0x53695748  # 'HWiS' little-endian

# Reading types from HWiNFO SDK
SENSOR_TYPE_TEMP = 1
SENSOR_TYPE_POWER = 5
SENSOR_TYPE_CLOCK = 6

# Packed header: <IIIqIIIIII = 44 bytes
_HEADER_FMT = "<IIIqIIIIII"
_HEADER_SIZE = struct.calcsize(_HEADER_FMT)

# Packed reading prefix + value: <III 128s 128s 16s d = 292 bytes (followed by min/max/avg doubles)
_READING_FMT = "<III128s128s16sd"
_READING_MIN_SIZE = struct.calcsize(_READING_FMT)

# Packed sensor element: <II 128s 128s = 264 bytes
_SENSOR_FMT = "<II128s128s"
_SENSOR_MIN_SIZE = struct.calcsize(_SENSOR_FMT)

_EXCLUDED_CORE_TOKENS = (
    "distance",
    "tjmax",
    "average",
    "avg",
    "max",
    "min",
    "tctl",
    "tdie",
    "package",
    "effective",
    "bus",
    "ring",
    "uncore",
    "soc",
    "l3",
    "vid",
    "core clocks",
)


@dataclass
class HWiNFOMetrics:
    cpu_temp_c: Optional[float] = None
    cpu_power_w: Optional[float] = None
    cpu_avg_clock_mhz: Optional[float] = None
    cpu_max_clock_mhz: Optional[float] = None
    cpu_per_core_clock_mhz: List[float] = field(default_factory=list)
    cpu_per_core_temp_c: List[float] = field(default_factory=list)
    cpu_core_labels: List[str] = field(default_factory=list)


def _decode_cstr(raw: bytes) -> str:
    nul = raw.find(b"\x00")
    if nul != -1:
        raw = raw[:nul]
    for enc in ("utf-8", "cp1252", "latin-1"):
        try:
            return raw.decode(enc).strip()
        except UnicodeDecodeError:
            continue
    return raw.decode("latin-1", errors="replace").strip()


def _is_cpu_sensor(sensor_name: str) -> bool:
    low = sensor_name.lower()
    return any(
        tok in low
        for tok in ("cpu", "ryzen", "intel", "amd", "core ultra", "core i", "xeon", "epyc", "dts", "enhanced")
    ) and not any(tok in low for tok in ("gpu", "geforce", "radeon", "arc ", "nvme", "ssd", "drive"))


def _extract_ordered_cores(items: List[Tuple[str, float]], min_val: float, max_val: float) -> List[Tuple[str, float]]:
    matched: List[Tuple[Tuple[int, int, str], str, float]] = []
    seen_nums: set[Tuple[int, int]] = set()
    for name, val in items:
        if not (min_val < val < max_val):
            continue
        low = name.lower()
        if "core" not in low:
            continue
        if any(tok in low for tok in _EXCLUDED_CORE_TOKENS):
            continue
        m = re.search(r"core\s*#?(\d+)", low) or re.search(r"(\d+)", low)
        if not m:
            continue
        num = int(m.group(1))
        tier = 0 if "p-core" in low else (1 if "e-core" in low else 2)
        key = (tier, num)
        if key in seen_nums:
            continue
        seen_nums.add(key)
        clean_lbl = re.sub(r"\s*\(CCD\d+\)", "", name, flags=re.IGNORECASE).strip()
        clean_lbl = re.sub(r"^cpu\s+", "", clean_lbl, flags=re.IGNORECASE).strip()
        matched.append(((tier, num, low), clean_lbl, round(val, 1)))
    matched.sort(key=lambda x: x[0])
    return [(lbl, val) for _, lbl, val in matched]


def parse_hwinfo_shared_mem(raw: bytes) -> Optional[HWiNFOMetrics]:
    """Parse raw bytes from HWiNFO_SENS_SM2 shared memory into HWiNFOMetrics."""
    if len(raw) < _HEADER_SIZE:
        return None
    sig, _ver, _rev, _poll, off_sens, sz_sens, num_sens, off_read, sz_read, num_read = struct.unpack_from(
        _HEADER_FMT, raw, 0
    )
    if sig != HWINFO_SIGNATURE:
        return None
    if num_read == 0 or sz_read < _READING_MIN_SIZE:
        return HWiNFOMetrics()

    # Map sensor index -> sensor name
    sensor_names: Dict[int, str] = {}
    if sz_sens >= _SENSOR_MIN_SIZE and off_sens > 0:
        for i in range(num_sens):
            pos = off_sens + i * sz_sens
            if pos + _SENSOR_MIN_SIZE > len(raw):
                break
            _sid, _sinst, name_orig, name_user = struct.unpack_from(_SENSOR_FMT, raw, pos)
            sname = _decode_cstr(name_user) or _decode_cstr(name_orig)
            sensor_names[i] = sname

    cpu_temp_items: List[Tuple[str, float]] = []
    cpu_clock_items: List[Tuple[str, float]] = []
    cpu_pkg_temps: Dict[str, float] = {}
    cpu_powers: Dict[str, float] = {}

    for i in range(num_read):
        pos = off_read + i * sz_read
        if pos + _READING_MIN_SIZE > len(raw):
            break
        rtype, s_idx, _rid, lbl_orig, lbl_user, _unit, val = struct.unpack_from(_READING_FMT, raw, pos)
        sname = sensor_names.get(s_idx, "")
        if sname and not _is_cpu_sensor(sname):
            continue
        label = _decode_cstr(lbl_user) or _decode_cstr(lbl_orig)
        if not label:
            continue

        if rtype == SENSOR_TYPE_TEMP and 5.0 < val < 130.0:
            cpu_pkg_temps[label] = float(val)
            cpu_temp_items.append((label, float(val)))
        elif rtype == SENSOR_TYPE_CLOCK and 100.0 < val < 10000.0:
            cpu_clock_items.append((label, float(val)))
        elif rtype == SENSOR_TYPE_POWER and 0.0 < val < 600.0:
            cpu_powers[label] = float(val)

    out = HWiNFOMetrics()

    # Per-core temperatures & clocks
    core_temps = _extract_ordered_cores(cpu_temp_items, 5.0, 130.0)
    if core_temps:
        out.cpu_per_core_temp_c = [v for _, v in core_temps]
        out.cpu_core_labels = [lbl for lbl, _ in core_temps]

    core_clocks = _extract_ordered_cores(cpu_clock_items, 100.0, 10000.0)
    if core_clocks:
        clks = [v for _, v in core_clocks]
        out.cpu_per_core_clock_mhz = clks
        out.cpu_avg_clock_mhz = round(sum(clks) / len(clks), 1)
        out.cpu_max_clock_mhz = round(max(clks), 1)
        if not out.cpu_core_labels:
            out.cpu_core_labels = [lbl for lbl, _ in core_clocks]

    # Headline CPU temp
    for pref in ("cpu (tctl/tdie)", "core (tctl/tdie)", "tctl/tdie", "cpu package", "core max", "ccd1 (tdie)", "package"):
        for k, v in cpu_pkg_temps.items():
            if pref in k.lower():
                out.cpu_temp_c = round(v, 1)
                break
        if out.cpu_temp_c is not None:
            break
    if out.cpu_temp_c is None and out.cpu_per_core_temp_c:
        out.cpu_temp_c = round(max(out.cpu_per_core_temp_c), 1)

    # Headline CPU power
    for pref in ("cpu package power", "cpu package", "cpu ppt", "package power", "cpu core power", "total cpu power"):
        for k, v in cpu_powers.items():
            if pref in k.lower():
                out.cpu_power_w = round(v, 1)
                break
        if out.cpu_power_w is not None:
            break

    return out


class HWiNFOCollector:
    """Reads HWiNFO64 Shared Memory when HWiNFO64 is running with Shared Memory Support enabled."""

    def __init__(self) -> None:
        self.active: bool = False
        self.detail: str = "HWiNFO shared memory not detected"
        self._last_metrics: HWiNFOMetrics = HWiNFOMetrics()
        self._kernel32 = None
        if hasattr(ctypes, "windll"):
            k32 = ctypes.windll.kernel32
            k32.OpenFileMappingW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
            k32.OpenFileMappingW.restype = wintypes.HANDLE
            k32.MapViewOfFile.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, ctypes.c_size_t]
            k32.MapViewOfFile.restype = ctypes.c_void_p
            k32.UnmapViewOfFile.argtypes = [ctypes.c_void_p]
            k32.UnmapViewOfFile.restype = wintypes.BOOL
            k32.CloseHandle.argtypes = [wintypes.HANDLE]
            k32.CloseHandle.restype = wintypes.BOOL
            self._kernel32 = k32

    def collect(self) -> HWiNFOMetrics:
        if self._kernel32 is None:
            self.active = False
            return self._last_metrics

        k32 = self._kernel32
        handle = None
        for name in HWINFO_SM_NAMES:
            handle = k32.OpenFileMappingW(FILE_MAP_READ, False, name)
            if handle:
                break

        if not handle:
            self.active = False
            self._last_metrics = HWiNFOMetrics()
            self.detail = "HWiNFO shared memory not open"
            return self._last_metrics

        view = None
        try:
            view = k32.MapViewOfFile(handle, FILE_MAP_READ, 0, 0, 0)
            if not view:
                self.active = False
                return self._last_metrics

            hdr_bytes = ctypes.string_at(view, _HEADER_SIZE)
            sig, _v, _r, _p, off_s, sz_s, num_s, off_r, sz_r, num_r = struct.unpack_from(_HEADER_FMT, hdr_bytes, 0)
            if sig != HWINFO_SIGNATURE:
                self.active = False
                return self._last_metrics

            total_bytes = max(_HEADER_SIZE, off_s + sz_s * num_s, off_r + sz_r * num_r)
            if total_bytes > 8 * 1024 * 1024:
                self.active = False
                return self._last_metrics

            raw = ctypes.string_at(view, total_bytes)
            parsed = parse_hwinfo_shared_mem(raw)
            if parsed is None:
                self.active = False
                return self._last_metrics

            self.active = True
            self._last_metrics = parsed
            self.detail = f"HWiNFO64 ({len(parsed.cpu_per_core_temp_c)} core temps)"
            return parsed
        except Exception:
            self.active = False
            return self._last_metrics
        finally:
            if view:
                k32.UnmapViewOfFile(view)
            if handle:
                k32.CloseHandle(handle)

    @property
    def last_metrics(self) -> HWiNFOMetrics:
        return self._last_metrics
