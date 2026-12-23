"""HWiNFO64 Shared Memory (Global\\HWiNFO_SENS_SM2) reader for per-core temps, clocks & CPU power.

Used automatically as a zero-overhead supplement/fallback when HWiNFO64 is running
with Shared Memory Support enabled — especially helpful on AMD Ryzen CPUs (e.g. 5800H)
where LibreHardwareMonitor only exposes Tctl/Tdie rather than per-core temperatures.
"""

from __future__ import annotations

import ctypes
import re
import struct
import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

from ._shm import FILE_MAP_READ, create_shm_kernel32, get_mapped_region_size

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

_CORE_NUM_RE = re.compile(r"core\s*#?(\d+)", re.IGNORECASE)
_ANY_NUM_RE = re.compile(r"(\d+)")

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

_CPU_INCLUDE_TOKENS = (
    "cpu",
    "ryzen",
    "intel",
    "amd",
    "core ultra",
    "core i",
    "xeon",
    "epyc",
    "dts",
)

_CPU_EXCLUDE_TOKENS = (
    "gpu",
    "geforce",
    "radeon",
    "arc ",
    "nvme",
    "ssd",
    "drive",
    "motherboard",
    "mainboard",
    "chipset",
    "vrm",
    "dimm",
    "ddr",
    "ram",
    "fan",
    "wifi",
    "nic",
    "network",
)


@dataclass
class HWiNFOMetrics:
    cpu_temp_c: Optional[float] = None
    cpu_power_w: Optional[float] = None
    cpu_avg_clock_mhz: Optional[float] = None
    cpu_max_clock_mhz: Optional[float] = None
    cpu_per_core_clock_mhz: List[Optional[float]] = field(default_factory=list)
    cpu_per_core_temp_c: List[Optional[float]] = field(default_factory=list)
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
    if any(tok in low for tok in _CPU_EXCLUDE_TOKENS):
        return False
    return any(tok in low for tok in _CPU_INCLUDE_TOKENS)


def _extract_ordered_cores_keyed(
    items: List[Tuple[str, float]], min_val: float, max_val: float
) -> Dict[Tuple[int, int], Tuple[str, float]]:
    """Return mapping (tier, core_num) -> (clean_label, value) for individual core sensors."""
    result: Dict[Tuple[int, int], Tuple[str, float]] = {}
    for name, val in items:
        if not (min_val < val < max_val):
            continue
        low = name.lower()
        if "core" not in low:
            continue
        if any(tok in low for tok in _EXCLUDED_CORE_TOKENS):
            continue
        m = _CORE_NUM_RE.search(low) or _ANY_NUM_RE.search(low)
        if not m:
            continue
        num = int(m.group(1))
        tier = 0 if "p-core" in low else (1 if "e-core" in low else 2)
        key = (tier, num)
        if key in result:
            continue
        clean_lbl = re.sub(r"\s*\(CCD\d+\)", "", name, flags=re.IGNORECASE).strip()
        clean_lbl = re.sub(r"^cpu\s+", "", clean_lbl, flags=re.IGNORECASE).strip()
        result[key] = (clean_lbl, round(val, 1))
    return result


def parse_hwinfo_shared_mem(raw: bytes) -> Optional[HWiNFOMetrics]:
    """Parse raw bytes from HWiNFO_SENS_SM2 shared memory into aligned HWiNFOMetrics."""
    if len(raw) < _HEADER_SIZE:
        return None
    sig, _ver, _rev, _poll, off_sens, sz_sens, num_sens, off_read, sz_read, num_read = struct.unpack_from(
        _HEADER_FMT, raw, 0
    )
    if sig != HWINFO_SIGNATURE:
        return None
    if num_read == 0 or sz_read < _READING_MIN_SIZE or off_read < _HEADER_SIZE:
        return HWiNFOMetrics()

    # Map sensor index -> sensor name (require valid table if num_sens > 0)
    sensor_names: Dict[int, str] = {}
    if num_sens > 0:
        if sz_sens < _SENSOR_MIN_SIZE or off_sens < _HEADER_SIZE:
            return HWiNFOMetrics()
        for i in range(num_sens):
            pos = off_sens + i * sz_sens
            if pos + _SENSOR_MIN_SIZE > len(raw):
                break
            _sid, _sinst, name_orig, name_user = struct.unpack_from(_SENSOR_FMT, raw, pos)
            sensor_names[i] = _decode_cstr(name_user) or _decode_cstr(name_orig)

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
        if not sname or not _is_cpu_sensor(sname):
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

    # Align per-core temperatures and clocks by (tier, core_num) key
    core_temps = _extract_ordered_cores_keyed(cpu_temp_items, 5.0, 130.0)
    core_clocks = _extract_ordered_cores_keyed(cpu_clock_items, 100.0, 10000.0)
    all_keys = sorted(set(core_temps.keys()) | set(core_clocks.keys()))

    if all_keys:
        def _clean_lbl(k: Tuple[int, int]) -> str:
            if k in core_temps:
                return core_temps[k][0]
            return re.sub(r"\s+clock$", "", core_clocks[k][0], flags=re.IGNORECASE).strip()

        out.cpu_core_labels = [_clean_lbl(k) for k in all_keys]
        if core_clocks:
            out.cpu_per_core_clock_mhz = [core_clocks[k][1] if k in core_clocks else None for k in all_keys]
            valid_clks = [v for v in out.cpu_per_core_clock_mhz if v is not None]
            if valid_clks:
                out.cpu_avg_clock_mhz = round(sum(valid_clks) / len(valid_clks), 1)
                out.cpu_max_clock_mhz = round(max(valid_clks), 1)
        if core_temps:
            out.cpu_per_core_temp_c = [core_temps[k][1] if k in core_temps else None for k in all_keys]

    # Headline CPU temp
    for pref in ("cpu (tctl/tdie)", "core (tctl/tdie)", "tctl/tdie", "cpu package", "core max", "ccd1 (tdie)", "package"):
        for k, v in cpu_pkg_temps.items():
            if pref in k.lower():
                out.cpu_temp_c = round(v, 1)
                break
        if out.cpu_temp_c is not None:
            break
    if out.cpu_temp_c is None:
        valid_tmps = [v for v in out.cpu_per_core_temp_c if v is not None]
        if valid_tmps:
            out.cpu_temp_c = round(max(valid_tmps), 1)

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
    """Reads HWiNFO64 Shared Memory using a cached handle/view when HWiNFO64 is running."""

    def __init__(self) -> None:
        self.active: bool = False
        self.detail: str = "HWiNFO shared memory not detected"
        self._last_metrics: HWiNFOMetrics = HWiNFOMetrics()
        self._kernel32 = create_shm_kernel32()
        self._handle = None
        self._view: Optional[int] = None
        self._region_size: int = 0
        self._last_poll_stamp: Optional[Tuple[int, int, int]] = None
        self._last_probe_ts: float = 0.0
        self._probe_interval_sec: float = 0.0

    def _close_mapping(self) -> None:
        k32 = self._kernel32
        if k32 is not None:
            if self._view:
                try:
                    k32.UnmapViewOfFile(self._view)
                except Exception:
                    pass
            if self._handle:
                try:
                    k32.CloseHandle(self._handle)
                except Exception:
                    pass
        self._view = None
        self._handle = None
        self._region_size = 0
        self._last_poll_stamp = None

    def _ensure_mapping(self) -> bool:
        k32 = self._kernel32
        if k32 is None:
            return False
        if self._handle and self._view:
            return True

        handle = None
        for name in HWINFO_SM_NAMES:
            handle = k32.OpenFileMappingW(FILE_MAP_READ, False, name)
            if handle:
                break
        if not handle:
            return False

        view = k32.MapViewOfFile(handle, FILE_MAP_READ, 0, 0, 0)
        if not view:
            k32.CloseHandle(handle)
            return False
        region_sz = get_mapped_region_size(k32, view)
        if region_sz < _HEADER_SIZE:
            k32.UnmapViewOfFile(view)
            k32.CloseHandle(handle)
            return False

        self._handle = handle
        self._view = view
        self._region_size = region_sz
        return True

    def collect(self) -> HWiNFOMetrics:
        if self._kernel32 is None:
            self.active = False
            return self._last_metrics

        now_mono = time.monotonic()
        if not self.active and self._probe_interval_sec > 0.0:
            if (now_mono - self._last_probe_ts) < self._probe_interval_sec:
                return self._last_metrics

        if not self._ensure_mapping() or not self._view:
            self.active = False
            self._last_metrics = HWiNFOMetrics()
            self.detail = "HWiNFO shared memory not open"
            self._last_probe_ts = now_mono
            self._probe_interval_sec = 2.0 if self._probe_interval_sec <= 0.0 else min(10.0, self._probe_interval_sec * 2.0)
            return self._last_metrics

        try:
            view = self._view
            hdr_bytes = ctypes.string_at(view, _HEADER_SIZE)
            sig, _v, _r, poll_time, off_s, sz_s, num_s, off_r, sz_r, num_r = struct.unpack_from(
                _HEADER_FMT, hdr_bytes, 0
            )
            if sig != HWINFO_SIGNATURE:
                self._close_mapping()
                self.active = False
                self._last_metrics = HWiNFOMetrics()
                self.detail = "HWiNFO shared memory closed"
                self._last_probe_ts = now_mono
                self._probe_interval_sec = 2.0 if self._probe_interval_sec <= 0.0 else min(10.0, self._probe_interval_sec * 2.0)
                return self._last_metrics

            # Skip full re-parse if HWiNFO hasn't updated its poll timestamp or table dimensions
            stamp = (int(poll_time), int(num_s), int(num_r))
            if self.active and stamp == self._last_poll_stamp:
                return self._last_metrics

            if (
                off_s < _HEADER_SIZE
                or off_r < _HEADER_SIZE
                or sz_s < 0
                or sz_r < 0
                or num_s < 0
                or num_r < 0
            ):
                self._close_mapping()
                self.active = False
                return self._last_metrics

            total_bytes = max(_HEADER_SIZE, off_s + sz_s * num_s, off_r + sz_r * num_r)
            if total_bytes > 8 * 1024 * 1024 or total_bytes > self._region_size:
                self._close_mapping()
                self.active = False
                return self._last_metrics

            raw = ctypes.string_at(view, total_bytes)
            parsed = parse_hwinfo_shared_mem(raw)
            if parsed is None:
                self._close_mapping()
                self.active = False
                return self._last_metrics

            self._last_poll_stamp = stamp
            self._probe_interval_sec = 0.0
            self.active = True
            self._last_metrics = parsed
            valid_temps = sum(1 for v in parsed.cpu_per_core_temp_c if v is not None)
            self.detail = f"HWiNFO64 ({valid_temps} core temps)"
            return parsed
        except Exception:
            self._close_mapping()
            self.active = False
            return self._last_metrics

    @property
    def last_metrics(self) -> HWiNFOMetrics:
        return self._last_metrics

    def close(self) -> None:
        self._close_mapping()
        self.active = False
