"""Direct Windows PDH (Performance Data Helper) collector via ctypes.

Reads hard page faults (\\Memory\\Page Reads/sec), pages input/sec,
real effective CPU turbo frequency, and optional GPU 3D utilization
with near-zero overhead and no Administrator privileges required.
"""

from __future__ import annotations

import ctypes
import re
from ctypes import wintypes
from dataclasses import dataclass
from typing import Dict, Optional, Tuple

_LUID_RE = re.compile(r"(luid_0x[0-9a-f]+_0x[0-9a-f]+)", re.IGNORECASE)


PDH_FMT_DOUBLE = 0x00000200
PDH_FMT_NOCAP100 = 0x00008000
PDH_MORE_DATA = 0x800007D2
ERROR_SUCCESS = 0


class PDH_FMT_COUNTERVALUE_DOUBLE(ctypes.Structure):
    _fields_ = [
        ("CStatus", wintypes.DWORD),
        ("doubleValue", ctypes.c_double),
    ]


class PDH_FMT_COUNTERVALUE_ITEM_W(ctypes.Structure):
    _fields_ = [
        ("szName", wintypes.LPWSTR),
        ("FmtValue", PDH_FMT_COUNTERVALUE_DOUBLE),
    ]


@dataclass
class PDHMetrics:
    page_reads_per_sec: float = 0.0
    pages_input_per_sec: float = 0.0
    effective_cpu_mhz: Optional[float] = None
    gpu_3d_util_pct: Optional[float] = None


class WindowsPDHCollector:
    """Lightweight ctypes wrapper around pdh.dll."""

    def __init__(self, include_gpu_fallback: bool = False) -> None:
        self._pdh = None
        self._query = ctypes.c_void_p()
        self._counters: Dict[str, ctypes.c_void_p] = {}
        self._wildcard_counters: Dict[str, ctypes.c_void_p] = {}
        self._cached_base_mhz: Optional[float] = None
        self.active = False
        self.detail = "Not initialized"
        self._include_gpu_fallback = include_gpu_fallback
        self.gpu_3d_counter_registered = False
        self._init_pdh()

    def _init_pdh(self) -> None:
        try:
            pdh = ctypes.WinDLL("pdh.dll")
        except Exception as exc:
            self.detail = f"pdh.dll unavailable ({exc})"
            return

        pdh.PdhOpenQueryW.argtypes = [wintypes.LPCWSTR, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
        pdh.PdhOpenQueryW.restype = ctypes.c_long

        add_fn = getattr(pdh, "PdhAddEnglishCounterW", pdh.PdhAddCounterW)
        add_fn.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
        add_fn.restype = ctypes.c_long

        pdh.PdhCollectQueryData.argtypes = [ctypes.c_void_p]
        pdh.PdhCollectQueryData.restype = ctypes.c_long

        pdh.PdhGetFormattedCounterValue.argtypes = [
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
            ctypes.POINTER(PDH_FMT_COUNTERVALUE_DOUBLE),
        ]
        pdh.PdhGetFormattedCounterValue.restype = ctypes.c_long

        pdh.PdhGetFormattedCounterArrayW.argtypes = [
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
            ctypes.POINTER(wintypes.DWORD),
            ctypes.c_void_p,
        ]
        pdh.PdhGetFormattedCounterArrayW.restype = ctypes.c_long

        pdh.PdhCloseQuery.argtypes = [ctypes.c_void_p]
        pdh.PdhCloseQuery.restype = ctypes.c_long

        pdh.PdhRemoveCounter.argtypes = [ctypes.c_void_p]
        pdh.PdhRemoveCounter.restype = ctypes.c_long

        status = pdh.PdhOpenQueryW(None, None, ctypes.byref(self._query))
        if status != ERROR_SUCCESS:
            self.detail = f"PdhOpenQueryW failed (0x{status & 0xFFFFFFFF:08X})"
            return

        self._pdh = pdh
        self._add_fn = add_fn

        single_paths = {
            "page_reads": r"\Memory\Page Reads/sec",
            "cpu_base_mhz": r"\Processor Information(_Total)\Processor Frequency",
            "cpu_perf_pct": r"\Processor Information(_Total)\% Processor Performance",
        }
        added = []
        for key, path in single_paths.items():
            handle = ctypes.c_void_p()
            rc = add_fn(self._query, path, None, ctypes.byref(handle))
            if rc == ERROR_SUCCESS:
                self._counters[key] = handle
                added.append(key)

        if self._include_gpu_fallback:
            handle = ctypes.c_void_p()
            rc = add_fn(self._query, r"\GPU Engine(*engtype_3D)\Utilization Percentage", None, ctypes.byref(handle))
            if rc == ERROR_SUCCESS:
                self._wildcard_counters["gpu_3d"] = handle
                self.gpu_3d_counter_registered = True
                added.append("gpu_3d")

        if not self._counters and not self._wildcard_counters:
            self.close()
            self.detail = "No PDH counters could be added"
            return

        # Prime rate-based counters with an initial collection
        pdh.PdhCollectQueryData(self._query)
        self.active = True
        self.detail = f"Active ({len(added)} counters)"

    def _read_double(self, key: str, flags: int = PDH_FMT_DOUBLE) -> Optional[float]:
        handle = self._counters.get(key)
        if not handle or not self._pdh:
            return None
        val = PDH_FMT_COUNTERVALUE_DOUBLE()
        counter_type = wintypes.DWORD(0)
        rc = self._pdh.PdhGetFormattedCounterValue(
            handle, flags, ctypes.byref(counter_type), ctypes.byref(val)
        )
        if rc == ERROR_SUCCESS and val.CStatus in (0, 1):
            return float(val.doubleValue)
        return None

    def _read_wildcard_sum(self, key: str, clamp_100: bool = True) -> Optional[float]:
        handle = self._wildcard_counters.get(key)
        if not handle or not self._pdh:
            return None
        buf_size = wintypes.DWORD(0)
        item_count = wintypes.DWORD(0)
        rc = self._pdh.PdhGetFormattedCounterArrayW(
            handle, PDH_FMT_DOUBLE, ctypes.byref(buf_size), ctypes.byref(item_count), None
        )
        if (rc & 0xFFFFFFFF) != PDH_MORE_DATA or buf_size.value == 0:
            return None

        raw_buf = ctypes.create_string_buffer(buf_size.value)
        rc = self._pdh.PdhGetFormattedCounterArrayW(
            handle, PDH_FMT_DOUBLE, ctypes.byref(buf_size), ctypes.byref(item_count), raw_buf
        )
        if rc != ERROR_SUCCESS or item_count.value == 0:
            return None

        items = ctypes.cast(raw_buf, ctypes.POINTER(PDH_FMT_COUNTERVALUE_ITEM_W))
        if key == "gpu_3d":
            # Group by adapter LUID so hybrid iGPU + dGPU laptops aren't summed together
            per_luid: Dict[str, float] = {}
            for i in range(item_count.value):
                item = items[i]
                if item.FmtValue.CStatus in (0, 1):
                    val = max(0.0, float(item.FmtValue.doubleValue))
                    name = item.szName or ""
                    m = _LUID_RE.search(name)
                    luid = m.group(1).lower() if m else "default"
                    per_luid[luid] = per_luid.get(luid, 0.0) + val
            if not per_luid:
                return None
            total = max(per_luid.values())
            return min(100.0, total) if clamp_100 else total

        total = 0.0
        for i in range(item_count.value):
            item = items[i]
            if item.FmtValue.CStatus in (0, 1):
                total += max(0.0, float(item.FmtValue.doubleValue))
        return min(100.0, total) if clamp_100 else total

    def disable_gpu_fallback(self) -> None:
        """Remove the expensive wildcard GPU 3D counter once NVML/LHM takes over."""
        handle = self._wildcard_counters.pop("gpu_3d", None)
        self.gpu_3d_counter_registered = False
        if handle and self._pdh:
            try:
                self._pdh.PdhRemoveCounter(handle)
            except Exception:
                pass

    def collect(
        self,
        collect_cpu_clock: bool = True,
        collect_gpu_fallback: bool = True,
    ) -> PDHMetrics:
        metrics = PDHMetrics()
        if not self.active or not self._pdh:
            return metrics

        rc = self._pdh.PdhCollectQueryData(self._query)
        if rc != ERROR_SUCCESS:
            return metrics

        pr = self._read_double("page_reads")
        if pr is not None and pr >= 0.0:
            metrics.page_reads_per_sec = pr

        if collect_cpu_clock:
            base_mhz = self._cached_base_mhz
            if base_mhz is None and "cpu_base_mhz" in self._counters:
                read_base = self._read_double("cpu_base_mhz")
                if read_base and read_base > 0:
                    self._cached_base_mhz = read_base
                    base_mhz = read_base
                    handle = self._counters.pop("cpu_base_mhz", None)
                    if handle:
                        try:
                            self._pdh.PdhRemoveCounter(handle)
                        except Exception:
                            pass
            perf_pct = self._read_double("cpu_perf_pct", PDH_FMT_DOUBLE | PDH_FMT_NOCAP100)
            if base_mhz and perf_pct and base_mhz > 0:
                metrics.effective_cpu_mhz = base_mhz * (perf_pct / 100.0)

        if collect_gpu_fallback and "gpu_3d" in self._wildcard_counters:
            metrics.gpu_3d_util_pct = self._read_wildcard_sum("gpu_3d", clamp_100=True)

        return metrics

    def close(self) -> None:
        if self._pdh and self._query:
            try:
                self._pdh.PdhCloseQuery(self._query)
            except Exception:
                pass
        self._query = ctypes.c_void_p()
        self._counters.clear()
        self._wildcard_counters.clear()
        self.active = False


def is_windows_admin() -> bool:
    """Return True if the current process has Administrator privileges."""
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False
