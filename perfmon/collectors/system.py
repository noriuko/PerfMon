"""System CPU and RAM collector built on psutil (fast, zero-admin)."""

from __future__ import annotations

import ctypes
import os
from dataclasses import dataclass, field
from typing import List, Optional

import psutil


BELOW_NORMAL_PRIORITY_CLASS = 0x00004000


def set_process_below_normal_priority() -> bool:
    """Lower the PerfMon process priority to BELOW_NORMAL so telemetry never preempts games."""
    if os.name == "nt":
        try:
            k32 = ctypes.windll.kernel32
            if k32.SetPriorityClass(k32.GetCurrentProcess(), BELOW_NORMAL_PRIORITY_CLASS):
                return True
        except Exception:
            pass
    try:
        psutil.Process().nice(BELOW_NORMAL_PRIORITY_CLASS if os.name == "nt" else 10)
        return True
    except Exception:
        return False


@dataclass
class SystemFastMetrics:
    cpu_load_pct: float = 0.0
    cpu_per_core_pct: List[float] = field(default_factory=list)
    cpu_max_core_pct: float = 0.0
    cpu_max_core_idx: int = 0
    cpu_clock_mhz: Optional[float] = None


@dataclass
class SystemSlowMetrics:
    ram_used_pct: float = 0.0
    ram_used_gb: float = 0.0
    ram_total_gb: float = 0.0


class SystemCollector:
    """Collects CPU load (overall + per-core), CPU frequency, and RAM metrics."""

    def __init__(self) -> None:
        # Prime psutil's non-blocking CPU percent counters so the first real sample is valid
        psutil.cpu_percent(interval=None, percpu=True)
        self._last_slow = self.collect_slow()

    def collect_fast(self, collect_freq: bool = True) -> SystemFastMetrics:
        per_core = psutil.cpu_percent(interval=None, percpu=True)
        if per_core:
            overall = sum(per_core) / len(per_core)
            max_idx = max(range(len(per_core)), key=lambda i: per_core[i])
            max_val = per_core[max_idx]
        else:
            overall = psutil.cpu_percent(interval=None)
            max_idx = 0
            max_val = overall

        clock_mhz: Optional[float] = None
        if collect_freq:
            try:
                freq = psutil.cpu_freq()
                if freq and freq.current > 0:
                    clock_mhz = float(freq.current)
            except Exception:
                clock_mhz = None

        return SystemFastMetrics(
            cpu_load_pct=round(overall, 1),
            cpu_per_core_pct=[round(v, 1) for v in per_core],
            cpu_max_core_pct=round(max_val, 1),
            cpu_max_core_idx=max_idx,
            cpu_clock_mhz=round(clock_mhz, 1) if clock_mhz is not None else None,
        )

    def collect_slow(self) -> SystemSlowMetrics:
        vm = psutil.virtual_memory()
        gb = 1024 ** 3
        self._last_slow = SystemSlowMetrics(
            ram_used_pct=round(float(vm.percent), 1),
            ram_used_gb=round(vm.used / gb, 2),
            ram_total_gb=round(vm.total / gb, 2),
        )
        return self._last_slow

    @property
    def last_slow(self) -> SystemSlowMetrics:
        return self._last_slow
