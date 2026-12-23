"""Tiered fast/slow hardware + FPS polling coordinator and Demo simulator."""

from __future__ import annotations

import math
import os
import platform
import random
import time
from typing import List, Optional

from ..config import AppConfig
from ..models import CollectorStatus, FPSSnapshot, TelemetrySample
from .fps import FPSCollectorManager
from .gpu import NVMLGPUCollector
from .hwinfo import HWiNFOCollector
from .lhm import LibreHardwareMonitorCollector
from .pdh import WindowsPDHCollector, is_windows_admin
from .system import SystemCollector


def is_amd_ryzen_cpu() -> bool:
    """Return True if the host CPU is an AMD / Ryzen processor."""
    cpu_name = ""
    if os.name == "nt":
        try:
            import winreg

            with winreg.OpenKey(
                winreg.HKEY_LOCAL_MACHINE,
                r"HARDWARE\DESCRIPTION\System\CentralProcessor\0",
            ) as key:
                val, _ = winreg.QueryValueEx(key, "ProcessorNameString")
                if isinstance(val, str):
                    cpu_name = val
        except Exception:
            pass
    if not cpu_name:
        cpu_name = platform.processor() or ""
    low = cpu_name.lower()
    return ("ryzen" in low) or ("amd" in low)


class TelemetryCollectorManager:
    """Coordinates split-cadence polling across all hardware and FPS backends.

    Fast cadence (250-500 ms): CPU load/per-core, GPU load/clocks, PDH page faults, FPS.
    Slow cadence (1000-2000 ms): Temperatures, RAM usage, GPU power/VRAM, LHM sensors.
    """

    def __init__(self, config: AppConfig, demo_mode: bool = False) -> None:
        self.config = config
        self.demo_mode = demo_mode
        self._last_slow_ts = 0.0

        if demo_mode:
            self._demo = DemoTelemetryGenerator()
            self._sys = None
            self._gpu = None
            self._pdh = None
            self._hwinfo = None
            self._lhm = None
            self._fps = None
            self.status = CollectorStatus(
                is_admin=is_windows_admin(),
                pdh_active=True,
                pdh_detail="Simulated PDH counters",
                gpu_backend="Demo GPU",
                gpu_detail="Simulated RTX 4080 (Demo Mode)",
                lhm_backend="Demo LHM",
                lhm_detail="Simulated CPU Temps & Per-Core Clocks",
                fps_backend="Demo FPS",
                fps_detail="Simulated 120 FPS Game + Periodic Stutter Scenarios",
            )
            return

        self._demo = None
        self._last_hwinfo_reprobe_ts = 0.0
        self._is_ryzen = is_amd_ryzen_cpu()
        self._sys = SystemCollector()
        self._gpu = NVMLGPUCollector()
        # Only pay for PDH GPU wildcard query when NVML is absent
        self._pdh = WindowsPDHCollector(include_gpu_fallback=not self._gpu.active)
        self._hwinfo = HWiNFOCollector()
        self._hwinfo.collect()
        lhm_enable_gpu = not self._gpu.active
        skip_lhm_connect = bool(self._is_ryzen and self._hwinfo.active and self._gpu.active)
        lhm_auto_launch = not skip_lhm_connect
        self._lhm = LibreHardwareMonitorCollector(
            dll_path=config.sources.lhm_dll_path,
            http_url=config.sources.lhm_http_url,
            auto_launch=lhm_auto_launch,
            enable_gpu=lhm_enable_gpu,
            skip_connect=skip_lhm_connect,
        )
        self._fps = FPSCollectorManager(
            preferred_source=config.sources.fps_source,
            presentmon_path=config.sources.presentmon_path,
            target_process=config.sources.target_process,
            extra_ignored_apps=config.sources.ignored_apps,
        )

        self.status = self._build_status()

    def _build_status(self) -> CollectorStatus:
        gpu_backend = "None"
        gpu_detail = "No GPU collector active"
        if self._gpu and self._gpu.active:
            gpu_backend = self._gpu.backend
            gpu_detail = self._gpu.detail
        elif self._lhm and self._lhm.active:
            gpu_backend = self._lhm.backend
            gpu_detail = f"GPU via {self._lhm.backend}"
        elif self._pdh and self._pdh.active:
            gpu_backend = "PDH 3D"
            gpu_detail = "Windows PDH GPU 3D Utilization"

        if self._is_ryzen and self._hwinfo and self._hwinfo.active:
            cpu_backend = "HWiNFO64"
            cpu_detail = self._hwinfo.detail
        elif self._lhm and self._lhm.active:
            cpu_backend = self._lhm.backend
            cpu_detail = self._lhm.detail
        elif self._hwinfo and self._hwinfo.active:
            cpu_backend = "HWiNFO64"
            cpu_detail = self._hwinfo.detail
        else:
            cpu_backend = self._lhm.backend if self._lhm else "None"
            cpu_detail = self._lhm.detail if self._lhm else "Disabled"

        return CollectorStatus(
            is_admin=is_windows_admin(),
            pdh_active=bool(self._pdh and self._pdh.active),
            pdh_detail=self._pdh.detail if self._pdh else "Disabled",
            gpu_backend=gpu_backend,
            gpu_detail=gpu_detail,
            lhm_backend=cpu_backend,
            lhm_detail=cpu_detail,
            fps_backend=self._fps.backend if self._fps else "None",
            fps_detail=self._fps.detail if self._fps else "Disabled",
        )

    def poll(self) -> TelemetrySample:
        """Collect one unified telemetry snapshot honoring fast/slow cadences."""
        if self._demo is not None:
            return self._demo.next_sample()

        now = time.time()
        mono = time.monotonic()
        slow_due = (mono - self._last_slow_ts) >= (self.config.polling.slow_interval_ms / 1000.0) or self._last_slow_ts == 0.0

        # Fast-changing metrics (skip PDH CPU clock/GPU wildcard and psutil.cpu_freq when better sources exist)
        has_hw_or_lhm_clk = bool(
            self._hwinfo.last_metrics.cpu_avg_clock_mhz
            or self._lhm.last_metrics.cpu_avg_clock_mhz
        )
        has_better_gpu = bool(
            self._gpu.active
            or (self._lhm.active and self._lhm.last_metrics.gpu_load_pct is not None)
        )
        pdh_m = self._pdh.collect(
            collect_cpu_clock=not has_hw_or_lhm_clk,
            collect_gpu_fallback=not has_better_gpu,
        )
        has_better_clk = bool(pdh_m.effective_cpu_mhz or has_hw_or_lhm_clk)
        sys_fast = self._sys.collect_fast(collect_freq=not has_better_clk)
        gpu_fast = self._gpu.collect_fast()
        fps_snap = self._fps.collect()

        # Slow-changing metrics
        if slow_due:
            self._last_slow_ts = mono
            sys_slow = self._sys.collect_slow()
            gpu_slow = self._gpu.collect_slow()

            lhm_has_full_cpu = bool(
                self._lhm.active
                and self._lhm.last_metrics.cpu_temp_c is not None
                and self._lhm.last_metrics.cpu_per_core_temp_c
            )
            if (not self._is_ryzen) and lhm_has_full_cpu and not self._hwinfo.active:
                if (mono - self._last_hwinfo_reprobe_ts) >= 15.0:
                    self._last_hwinfo_reprobe_ts = mono
                    hwinfo_m = self._hwinfo.collect()
                else:
                    hwinfo_m = self._hwinfo.last_metrics
            else:
                hwinfo_m = self._hwinfo.collect()

            if self._is_ryzen and self._hwinfo.active and self._gpu.active and not self._lhm.active:
                lhm_m = self._lhm.last_metrics
            else:
                if self._is_ryzen and self._hwinfo.active and self._gpu.active and self._lhm.active:
                    # HWiNFO hot-connected on Ryzen -> shut down auto-launched LHM or skip redundant external poll
                    if getattr(self._lhm, "_spawned_proc", None) is not None:
                        self._lhm.close()
                        lhm_m = self._lhm.last_metrics
                    elif hwinfo_m.cpu_temp_c is not None:
                        lhm_m = self._lhm.last_metrics
                    else:
                        lhm_m = self._lhm.collect()
                else:
                    lhm_m = self._lhm.collect()

            if not self._gpu.active and self._lhm.active and lhm_m.gpu_load_pct is not None:
                disable_fn = getattr(self._pdh, "disable_gpu_fallback", None)
                if callable(disable_fn):
                    disable_fn()

            # Keep status up-to-date (e.g. if RTSS, HWiNFO64, or auto-launched LHM hot-connects)
            self.status.fps_backend = self._fps.backend
            self.status.fps_detail = self._fps.detail
            if self._is_ryzen and self._hwinfo.active:
                self.status.lhm_backend = "HWiNFO64"
                self.status.lhm_detail = self._hwinfo.detail
            elif self._lhm.active:
                self.status.lhm_backend = self._lhm.backend
                self.status.lhm_detail = self._lhm.detail
            elif self._hwinfo.active:
                self.status.lhm_backend = "HWiNFO64"
                self.status.lhm_detail = self._hwinfo.detail
            else:
                self.status.lhm_backend = self._lhm.backend
                self.status.lhm_detail = self._lhm.detail
            if not self._gpu.active and self._lhm.active and (lhm_m.gpu_load_pct is not None or lhm_m.gpu_temp_c is not None):
                self.status.gpu_backend = self._lhm.backend
                self.status.gpu_detail = lhm_m.gpu_name or f"GPU via {self._lhm.backend}"
        else:
            sys_slow = self._sys.last_slow
            gpu_slow = self._gpu.last_slow
            lhm_m = self._lhm.last_metrics
            hwinfo_m = self._hwinfo.last_metrics

        # Prioritize HWiNFO64 Shared Memory over LHM on AMD Ryzen laptops; elsewhere LHM > HWiNFO
        if self._is_ryzen and self._hwinfo.active:
            primary_cpu, fallback_cpu = hwinfo_m, lhm_m
        else:
            primary_cpu, fallback_cpu = lhm_m, hwinfo_m

        per_core_clocks = list(primary_cpu.cpu_per_core_clock_mhz) or list(fallback_cpu.cpu_per_core_clock_mhz)
        per_core_temps = list(primary_cpu.cpu_per_core_temp_c) or list(fallback_cpu.cpu_per_core_temp_c)
        core_labels = list(primary_cpu.cpu_core_labels) or list(fallback_cpu.cpu_core_labels)
        cpu_temp = primary_cpu.cpu_temp_c if primary_cpu.cpu_temp_c is not None else fallback_cpu.cpu_temp_c
        cpu_power = primary_cpu.cpu_power_w if primary_cpu.cpu_power_w is not None else fallback_cpu.cpu_power_w

        # Resolve best CPU clock (HWiNFO/LHM real per-core > PDH effective turbo > psutil)
        lhm_avg_clk = primary_cpu.cpu_avg_clock_mhz or fallback_cpu.cpu_avg_clock_mhz
        lhm_max_clk = primary_cpu.cpu_max_clock_mhz or fallback_cpu.cpu_max_clock_mhz
        cpu_avg_clock = lhm_avg_clk or pdh_m.effective_cpu_mhz or sys_fast.cpu_clock_mhz
        cpu_max_clock = lhm_max_clk or cpu_avg_clock
        if self.config.sources.cpu_clock_mode == "avg":
            cpu_clock = cpu_avg_clock
        else:
            cpu_clock = cpu_max_clock
        if cpu_clock is not None:
            cpu_clock = round(cpu_clock, 1)
        if cpu_max_clock is not None:
            cpu_max_clock = round(cpu_max_clock, 1)

        # Resolve GPU metrics (NVML > LHM > PDH 3D fallback)
        gpu_name = gpu_fast.gpu_name or lhm_m.gpu_name
        gpu_load = gpu_fast.gpu_load_pct
        if gpu_load is None:
            gpu_load = lhm_m.gpu_load_pct if lhm_m.gpu_load_pct is not None else pdh_m.gpu_3d_util_pct
        gpu_clock = gpu_fast.gpu_clock_mhz if gpu_fast.gpu_clock_mhz is not None else lhm_m.gpu_clock_mhz
        gpu_temp = gpu_slow.gpu_temp_c if gpu_slow.gpu_temp_c is not None else lhm_m.gpu_temp_c
        gpu_power = gpu_slow.gpu_power_w if gpu_slow.gpu_power_w is not None else lhm_m.gpu_power_w

        return TelemetrySample(
            timestamp=now,
            cpu_load_pct=sys_fast.cpu_load_pct,
            cpu_per_core_pct=sys_fast.cpu_per_core_pct,
            cpu_max_core_pct=sys_fast.cpu_max_core_pct,
            cpu_max_core_idx=sys_fast.cpu_max_core_idx,
            cpu_clock_mhz=cpu_clock,
            cpu_max_clock_mhz=cpu_max_clock,
            cpu_per_core_clock_mhz=per_core_clocks,
            cpu_per_core_temp_c=per_core_temps,
            cpu_core_labels=core_labels,
            cpu_temp_c=cpu_temp,
            cpu_power_w=cpu_power,
            ram_used_pct=sys_slow.ram_used_pct,
            ram_used_gb=sys_slow.ram_used_gb,
            ram_total_gb=sys_slow.ram_total_gb,
            page_reads_per_sec=round(pdh_m.page_reads_per_sec, 1),
            pages_input_per_sec=round(pdh_m.pages_input_per_sec, 1),
            gpu_name=gpu_name,
            gpu_load_pct=round(gpu_load, 1) if gpu_load is not None else None,
            gpu_clock_mhz=round(gpu_clock, 1) if gpu_clock is not None else None,
            gpu_mem_clock_mhz=gpu_fast.gpu_mem_clock_mhz,
            gpu_temp_c=round(gpu_temp, 1) if gpu_temp is not None else None,
            gpu_power_w=gpu_power,
            gpu_vram_used_mb=gpu_slow.gpu_vram_used_mb,
            gpu_vram_total_mb=gpu_slow.gpu_vram_total_mb,
            gpu_thermal_throttle_flag=gpu_fast.gpu_thermal_throttle_flag,
            fps=fps_snap,
            monotonic_ts=mono,
        )

    def close(self) -> None:
        if self._fps:
            self._fps.close()
        if self._lhm:
            self._lhm.close()
        if self._hwinfo:
            self._hwinfo.close()
        if self._gpu:
            self._gpu.close()
        if self._pdh:
            self._pdh.close()


class DemoTelemetryGenerator:
    """Generates realistic 120 FPS gameplay telemetry with periodic stutter scenarios.

    Cycles through all 4 bottleneck patterns every ~7 seconds so users can verify
    detection, logging, and UI alerts without launching a game.
    """

    def __init__(self) -> None:
        self._tick = 0
        self._rng = random.Random(42)
        self._fps_window: List[float] = []

    def next_sample(self) -> TelemetrySample:
        self._tick += 1
        now = time.time()
        mono = time.monotonic()
        phase = (self._tick // 28) % 4
        step_in_phase = self._tick % 28  # 28 ticks @ 250ms = 7s per scenario

        # Healthy baseline (~120 FPS / 8.3ms)
        cores: List[float] = [round(32.0 + 10.0 * math.sin(self._tick * 0.2 + i) + self._rng.uniform(-4, 4), 1) for i in range(8)]
        cpu_clock = round(4850.0 + self._rng.uniform(-40, 40), 1)
        cpu_temp = round(67.0 + self._rng.uniform(-1.5, 1.5), 1)
        ram_pct = round(64.0 + self._rng.uniform(-0.8, 0.8), 1)
        page_reads = round(self._rng.uniform(0.0, 4.0), 1)
        gpu_load = round(84.0 + self._rng.uniform(-3.0, 3.0), 1)
        gpu_clock = round(2610.0 + self._rng.uniform(-25, 25), 1)
        gpu_temp = round(69.0 + self._rng.uniform(-1.0, 1.0), 1)
        gpu_throttle_flag = False
        ft_mean = round(8.3 + self._rng.uniform(-0.4, 0.5), 2)
        ft_max = round(ft_mean + self._rng.uniform(0.6, 2.2), 2)
        fps_1pct = round(1000.0 / (ft_mean * 1.25), 1)

        # Inject a 2-tick stutter near the end of each 7-second phase (ticks 22..23)
        in_spike = step_in_phase in (22, 23)
        if in_spike:
            if phase == 0:
                # 1. CPU Thermal Throttling
                cpu_temp = round(92.4 + self._rng.uniform(0, 1.8), 1)
                cpu_clock = round(3720.0 + self._rng.uniform(-50, 50), 1)  # ~23% drop
                cores = [round(min(92.0, c + 28.0), 1) for c in cores]
                ft_mean = 24.5
                ft_max = round(48.6 + self._rng.uniform(0, 8), 2)
                fps_1pct = 21.4
            elif phase == 1:
                # 2. CPU Single-Core Bottleneck (overall ~44%, Core 2 pegged at 99%)
                cores[2] = round(98.8 + self._rng.uniform(0, 1.2), 1)
                cores[3] = round(96.1 + self._rng.uniform(0, 2.0), 1)
                ft_mean = 21.0
                ft_max = round(42.3 + self._rng.uniform(0, 6), 2)
                fps_1pct = 26.2
            elif phase == 2:
                # 3. RAM / Pagefile Thrashing
                ram_pct = round(94.2 + self._rng.uniform(0, 1.5), 1)
                page_reads = round(285.0 + self._rng.uniform(0, 90), 1)
                ft_mean = 31.4
                ft_max = round(64.8 + self._rng.uniform(0, 14), 2)
                fps_1pct = 15.8
            elif phase == 3:
                # 4. GPU Starvation (Shader / Asset Stutter: GPU load drops 84% -> 28%)
                gpu_load = round(28.0 + self._rng.uniform(-5, 6), 1)
                ft_mean = 27.0
                ft_max = round(56.2 + self._rng.uniform(0, 11), 2)
                fps_1pct = 18.5

        cpu_load = round(sum(cores) / len(cores), 1)
        max_idx = max(range(len(cores)), key=lambda i: cores[i])
        max_core = cores[max_idx]
        fps_cur = round(1000.0 / ft_mean, 1)
        self._fps_window.append(fps_cur)
        if len(self._fps_window) > 40:
            self._fps_window.pop(0)
        fps_rolling_avg = round(sum(self._fps_window) / len(self._fps_window), 1)

        demo_core_clocks = [
            round(cpu_clock + (180.0 if i == 0 else (-220.0 if i == 5 else (i % 3 - 1) * 45.0)), 1)
            for i in range(len(cores))
        ]
        demo_core_temps = [
            round(cpu_temp + (4.5 if i == 2 else (-2.0 if i == 5 else (i % 3 - 1) * 1.2)), 1)
            for i in range(len(cores))
        ]
        demo_cpu_power = round(38.0 + 0.72 * cpu_load + self._rng.uniform(-2.0, 2.0), 1)
        return TelemetrySample(
            timestamp=now,
            cpu_load_pct=cpu_load,
            cpu_per_core_pct=cores,
            cpu_max_core_pct=max_core,
            cpu_max_core_idx=max_idx,
            cpu_clock_mhz=round(max(demo_core_clocks), 1),
            cpu_max_clock_mhz=round(max(demo_core_clocks), 1),
            cpu_per_core_clock_mhz=demo_core_clocks,
            cpu_per_core_temp_c=demo_core_temps,
            cpu_core_labels=[f"Core #{i + 1}" for i in range(len(cores))],
            cpu_temp_c=cpu_temp,
            cpu_power_w=demo_cpu_power,
            ram_used_pct=ram_pct,
            ram_used_gb=round(32.0 * ram_pct / 100.0, 2),
            ram_total_gb=32.0,
            page_reads_per_sec=page_reads,
            pages_input_per_sec=round(page_reads * 4.0, 1),
            gpu_name="NVIDIA GeForce RTX 4080 (Demo)",
            gpu_load_pct=gpu_load,
            gpu_clock_mhz=gpu_clock,
            gpu_mem_clock_mhz=11200.0,
            gpu_temp_c=gpu_temp,
            gpu_power_w=round(245.0 * (gpu_load / 100.0), 1),
            gpu_vram_used_mb=9420.0,
            gpu_vram_total_mb=16384.0,
            gpu_thermal_throttle_flag=gpu_throttle_flag,
            fps=FPSSnapshot(
                source="demo",
                process_name="Cyberpunk2077.exe",
                process_id=14280,
                fps=fps_cur,
                fps_avg=fps_rolling_avg,
                fps_1pct_low=fps_1pct,
                fps_0_1pct_low=round(fps_1pct * 0.85, 1),
                frame_time_ms=ft_mean,
                max_frame_time_ms=ft_max,
                sample_count=30,
                raw_frame_times_ms=[ft_mean] * 29 + [ft_max],
            ),
            monotonic_ts=mono,
        )
