"""Heuristic lag-spike and bottleneck classification engine.

Implements the four bottleneck patterns over a rolling ring buffer:
  1. Thermal Throttling (Clock Drop + High Temp) for CPU and GPU
  2. CPU Thread Bottleneck (Single-Core Saturation)
  3. RAM / Pagefile Thrashing (High RAM % + Hard Page Reads/sec Spike)
  4. GPU Bottleneck vs. GPU Starvation (Shader / Asset / CPU Stall)
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Optional

from ..config import DetectionThresholds
from ..models import Severity, SpikeCause, SpikeEvent, TelemetrySample
from .buffer import BaselineStats, TelemetryRingBuffer, sample_time


@dataclass
class _CandidateMatch:
    priority: int              # Higher priority wins as primary root cause
    cause: SpikeCause
    severity: Severity
    summary: str
    metrics: Dict[str, object]


class LagSpikeDetector:
    """Correlates frame-time spikes (and hardware anomalies) against rolling baselines."""

    def __init__(
        self,
        thresholds: DetectionThresholds,
        enable_hw_only_alerts: bool = True,
    ) -> None:
        self.thresholds = thresholds
        self.enable_hw_only_alerts = enable_hw_only_alerts
        self._last_emitted_by_cause: Dict[SpikeCause, float] = {}
        self._last_process_name: Optional[str] = None

    def reset(self) -> None:
        self._last_emitted_by_cause.clear()
        self._last_process_name = None

    def analyze(self, buffer: TelemetryRingBuffer, current: TelemetrySample) -> Optional[SpikeEvent]:
        """Inspect the latest sample + recent window against the rolling buffer."""
        proc_name = current.fps.process_name
        if proc_name and self._last_process_name and proc_name.lower() != self._last_process_name.lower():
            # Active game changed -> clear previous process cooldowns so new baseline establishes cleanly
            self._last_emitted_by_cause.clear()
        if proc_name:
            self._last_process_name = proc_name

        recent = buffer.recent(2)
        if not recent:
            recent = [current]

        t = self.thresholds
        now_mono = sample_time(current)
        wall_ts = current.timestamp
        peak_ft = current.fps.max_frame_time_ms or current.fps.frame_time_ms

        # Lazily compute rolling baselines only when a spike or HW anomaly candidate actually occurs
        avg_ft: Optional[float] = None
        is_fps_spike = False
        if peak_ft is not None:
            if peak_ft >= t.frame_time_abs_min_ms:
                avg_ft = buffer.baseline_frame_time_ms(window_sec=10.0, exclude_latest=len(recent))
                if avg_ft is not None and avg_ft > 0:
                    is_fps_spike = peak_ft >= avg_ft * t.frame_time_spike_multiplier

        if is_fps_spike:
            base = buffer.baseline_stats(window_sec=10.0, exclude_latest=len(recent))
            avg_ft = base.frame_time_ms
            matches = self._evaluate_all_patterns(base, recent, current, include_fps_dependent=True)
            if matches:
                matches.sort(key=lambda m: m.priority, reverse=True)
                # Respect per-cause cooldown so one noisy cause doesn't mask another
                chosen_idx = None
                for idx, m in enumerate(matches):
                    last_ts = self._last_emitted_by_cause.get(m.cause, -1e18)
                    if (now_mono - last_ts) >= t.spike_cooldown_sec:
                        chosen_idx = idx
                        break
                if chosen_idx is None:
                    return None
                primary = matches[chosen_idx]
                secondary = [m.cause for i, m in enumerate(matches) if i != chosen_idx and m.cause != primary.cause]
                self._last_emitted_by_cause[primary.cause] = now_mono
                metrics = dict(primary.metrics)
                if current.fps.cpu_busy_ms is not None:
                    metrics["cpu_busy_ms"] = current.fps.cpu_busy_ms
                if current.fps.gpu_busy_ms is not None:
                    metrics["gpu_busy_ms"] = current.fps.gpu_busy_ms
                if current.fps.dropped_frames:
                    metrics["dropped_frames"] = current.fps.dropped_frames
                return SpikeEvent(
                    timestamp=wall_ts,
                    cause=primary.cause,
                    severity=primary.severity,
                    summary=primary.summary,
                    frame_time_ms=peak_ft,
                    avg_frame_time_ms=round(avg_ft, 2) if avg_ft is not None else None,
                    fps=current.fps.fps,
                    process_name=proc_name,
                    secondary_causes=secondary,
                    metrics=metrics,
                )

            last_unclass = self._last_emitted_by_cause.get(SpikeCause.UNCLASSIFIED_STUTTER, -1e18)
            if (now_mono - last_unclass) < t.spike_cooldown_sec:
                return None
            self._last_emitted_by_cause[SpikeCause.UNCLASSIFIED_STUTTER] = now_mono
            baseline_str = f"avg {avg_ft:.1f}ms -> peak {peak_ft:.1f}ms" if avg_ft else f"peak {peak_ft:.1f}ms"
            busy_note = ""
            if current.fps.cpu_busy_ms is not None and current.fps.gpu_busy_ms is not None:
                busy_note = f", CPUBusy {current.fps.cpu_busy_ms:.1f}ms / GPUBusy {current.fps.gpu_busy_ms:.1f}ms"
            metrics = {
                "cpu_load_pct": current.cpu_load_pct,
                "gpu_load_pct": current.gpu_load_pct,
                "ram_used_pct": current.ram_used_pct,
            }
            if current.fps.cpu_busy_ms is not None:
                metrics["cpu_busy_ms"] = current.fps.cpu_busy_ms
            if current.fps.gpu_busy_ms is not None:
                metrics["gpu_busy_ms"] = current.fps.gpu_busy_ms
            if current.fps.dropped_frames:
                metrics["dropped_frames"] = current.fps.dropped_frames
            return SpikeEvent(
                timestamp=wall_ts,
                cause=SpikeCause.UNCLASSIFIED_STUTTER,
                severity=Severity.WARNING,
                summary=f"{baseline_str} (CPU {current.cpu_load_pct:.0f}%, GPU {current.gpu_load_pct or 0:.0f}%, RAM {current.ram_used_pct:.0f}%{busy_note})",
                frame_time_ms=peak_ft,
                avg_frame_time_ms=round(avg_ft, 2) if avg_ft is not None else None,
                fps=current.fps.fps,
                process_name=proc_name,
                metrics=metrics,
            )

        # Hardware-only anomaly checks (useful when no game/FPS feed is active)
        if self.enable_hw_only_alerts and peak_ft is None:
            may_cpu_therm = any(
                s.cpu_temp_c is not None
                and s.cpu_clock_mhz is not None
                and s.cpu_temp_c >= t.cpu_thermal_temp_c
                and s.cpu_load_pct >= t.cpu_thermal_min_load_pct
                for s in recent
            )
            may_gpu_therm = any(
                s.gpu_thermal_throttle_flag
                or (
                    s.gpu_temp_c is not None
                    and s.gpu_clock_mhz is not None
                    and s.gpu_load_pct is not None
                    and s.gpu_temp_c >= t.gpu_thermal_temp_c
                    and s.gpu_load_pct >= t.gpu_thermal_min_load_pct
                )
                for s in recent
            )
            may_ram = any(s.ram_used_pct >= t.ram_high_pct for s in recent)
            if not (may_cpu_therm or may_gpu_therm or may_ram):
                return None

            base = buffer.baseline_stats(window_sec=10.0, exclude_latest=len(recent))
            matches = self._evaluate_all_patterns(base, recent, current, include_fps_dependent=False)
            if matches:
                matches.sort(key=lambda m: m.priority, reverse=True)
                # Pick highest-priority match NOT currently on cooldown
                for idx, primary in enumerate(matches):
                    last_ts = self._last_emitted_by_cause.get(primary.cause, -1e18)
                    if (now_mono - last_ts) >= t.hw_only_alert_cooldown_sec:
                        self._last_emitted_by_cause[primary.cause] = now_mono
                        return SpikeEvent(
                            timestamp=wall_ts,
                            cause=primary.cause,
                            severity=primary.severity,
                            summary=primary.summary,
                            process_name=proc_name,
                            secondary_causes=[m.cause for i, m in enumerate(matches) if i != idx and m.cause != primary.cause],
                            metrics=primary.metrics,
                        )

        return None

    def _evaluate_all_patterns(
        self,
        base: BaselineStats,
        recent: List[TelemetrySample],
        current: TelemetrySample,
        include_fps_dependent: bool,
    ) -> List[_CandidateMatch]:
        matches: List[_CandidateMatch] = []

        cpu_therm = self._check_cpu_thermal(base, recent)
        if cpu_therm:
            matches.append(cpu_therm)

        gpu_therm = self._check_gpu_thermal(base, recent)
        if gpu_therm:
            matches.append(gpu_therm)

        ram_thrash = self._check_ram_thrashing(base, recent)
        if ram_thrash:
            matches.append(ram_thrash)

        if include_fps_dependent:
            cpu_core = self._check_cpu_single_core(recent)
            if cpu_core:
                matches.append(cpu_core)

            gpu_pattern = self._check_gpu_starvation_or_bottleneck(base, recent, current)
            if gpu_pattern:
                matches.append(gpu_pattern)

        return matches

    # 1A. CPU Thermal Throttling (evaluated per-sample so temp, load, and clock align)
    def _check_cpu_thermal(
        self, base: BaselineStats, recent: List[TelemetrySample]
    ) -> Optional[_CandidateMatch]:
        t = self.thresholds
        base_clock = base.cpu_clock_mhz
        if not base_clock or base_clock <= 0:
            return None

        best: Optional[Tuple[float, float, float]] = None  # (drop_pct, temp, clock)
        for s in recent:
            if s.cpu_temp_c is None or s.cpu_clock_mhz is None:
                continue
            if s.cpu_temp_c < t.cpu_thermal_temp_c or s.cpu_load_pct < t.cpu_thermal_min_load_pct:
                continue
            drop_pct = ((base_clock - s.cpu_clock_mhz) / base_clock) * 100.0
            if drop_pct >= t.cpu_clock_drop_pct:
                if best is None or drop_pct > best[0]:
                    best = (drop_pct, s.cpu_temp_c, s.cpu_clock_mhz)

        if best is not None:
            drop_pct, temp_c, clk_mhz = best
            return _CandidateMatch(
                priority=100,
                cause=SpikeCause.THERMAL_THROTTLE_CPU,
                severity=Severity.CRITICAL,
                summary=f"CPU {temp_c:.1f}°C, clock dropped {base_clock:.0f} -> {clk_mhz:.0f} MHz (-{drop_pct:.0f}%)",
                metrics={
                    "cpu_temp_c": temp_c,
                    "cpu_clock_mhz": clk_mhz,
                    "cpu_baseline_clock_mhz": round(base_clock, 1),
                    "clock_drop_pct": round(drop_pct, 1),
                },
            )
        return None

    # 1B. GPU Thermal Throttling (per-sample correlation + NVML HW flag)
    def _check_gpu_thermal(
        self, base: BaselineStats, recent: List[TelemetrySample]
    ) -> Optional[_CandidateMatch]:
        t = self.thresholds
        base_clock = base.gpu_clock_mhz
        hw_flag = any(s.gpu_thermal_throttle_flag for s in recent)

        best_clock_drop: Optional[Tuple[float, Optional[float], Optional[float]]] = None
        for s in recent:
            if s.gpu_temp_c is None or s.gpu_clock_mhz is None or s.gpu_load_pct is None:
                continue
            if s.gpu_temp_c < t.gpu_thermal_temp_c or s.gpu_load_pct < t.gpu_thermal_min_load_pct:
                continue
            if base_clock and base_clock > 0:
                drop_pct = ((base_clock - s.gpu_clock_mhz) / base_clock) * 100.0
                if drop_pct >= t.gpu_clock_drop_pct:
                    if best_clock_drop is None or drop_pct > best_clock_drop[0]:
                        best_clock_drop = (drop_pct, s.gpu_temp_c, s.gpu_clock_mhz)

        if hw_flag or best_clock_drop is not None:
            if best_clock_drop is not None and base_clock:
                drop_pct, max_temp, min_clock = best_clock_drop
                temp_s = f"{max_temp:.1f}°C" if max_temp is not None else "high temp"
                detail = f"GPU {temp_s}, clock dropped {base_clock:.0f} -> {min_clock:.0f} MHz (-{drop_pct:.0f}%)"
            else:
                temps = [s.gpu_temp_c for s in recent if s.gpu_temp_c is not None]
                clocks = [s.gpu_clock_mhz for s in recent if s.gpu_clock_mhz is not None]
                max_temp = max(temps) if temps else None
                min_clock = min(clocks) if clocks else None
                temp_s = f"{max_temp:.1f}°C" if max_temp is not None else "high temp"
                detail = f"GPU {temp_s}, NVML thermal slowdown flag active"
            return _CandidateMatch(
                priority=98,
                cause=SpikeCause.THERMAL_THROTTLE_GPU,
                severity=Severity.CRITICAL,
                summary=detail,
                metrics={
                    "gpu_temp_c": max_temp,
                    "gpu_clock_mhz": min_clock,
                    "gpu_baseline_clock_mhz": round(base_clock, 1) if base_clock else None,
                    "nvml_thermal_flag": hw_flag,
                },
            )
        return None

    # 3. RAM / Pagefile Thrashing
    def _check_ram_thrashing(
        self, base: BaselineStats, recent: List[TelemetrySample]
    ) -> Optional[_CandidateMatch]:
        t = self.thresholds
        max_ram = max(s.ram_used_pct for s in recent)
        if max_ram < t.ram_high_pct:
            return None

        max_reads = max(s.page_reads_per_sec for s in recent)
        base_reads = base.page_reads_per_sec or 0.0

        abs_spike = max_reads >= t.page_reads_spike_per_sec
        rel_spike = base_reads > 1.0 and max_reads >= (base_reads * t.page_reads_multiplier) and max_reads >= 20.0
        if abs_spike or rel_spike:
            return _CandidateMatch(
                priority=92,
                cause=SpikeCause.RAM_PAGEFILE_THRASHING,
                severity=Severity.CRITICAL,
                summary=f"RAM {max_ram:.1f}% + {max_reads:.0f} hard page reads/s",
                metrics={
                    "ram_used_pct": max_ram,
                    "page_reads_per_sec": max_reads,
                    "baseline_page_reads_per_sec": round(base_reads, 1),
                },
            )
        return None

    # 2. CPU Thread Bottleneck (Single-Core Saturation)
    def _check_cpu_single_core(self, recent: List[TelemetrySample]) -> Optional[_CandidateMatch]:
        t = self.thresholds
        peak_sample = max(recent, key=lambda s: s.cpu_max_core_pct)
        if peak_sample.cpu_max_core_pct < t.cpu_single_core_pct:
            return None

        saturated_cores = [
            idx for idx, val in enumerate(peak_sample.cpu_per_core_pct) if val >= t.cpu_single_core_pct
        ]
        core_count = max(1, len(saturated_cores))
        core_label = (
            f"Core {peak_sample.cpu_max_core_idx}"
            if core_count == 1
            else f"{core_count} cores (peak Core {peak_sample.cpu_max_core_idx})"
        )
        return _CandidateMatch(
            priority=82,
            cause=SpikeCause.CPU_THREAD_BOTTLENECK,
            severity=Severity.WARNING,
            summary=f"{core_label} at {peak_sample.cpu_max_core_pct:.0f}% (Total CPU {peak_sample.cpu_load_pct:.0f}%)",
            metrics={
                "cpu_max_core_pct": peak_sample.cpu_max_core_pct,
                "cpu_max_core_idx": peak_sample.cpu_max_core_idx,
                "saturated_cores": saturated_cores,
                "cpu_load_pct": peak_sample.cpu_load_pct,
            },
        )

    # 4. GPU Starvation vs. Sustained GPU Bottleneck (enhanced with PresentMon 2.x busy times)
    def _check_gpu_starvation_or_bottleneck(
        self, base: BaselineStats, recent: List[TelemetrySample], current: TelemetrySample
    ) -> Optional[_CandidateMatch]:
        t = self.thresholds
        loads = [s.gpu_load_pct for s in recent if s.gpu_load_pct is not None]
        if not loads:
            return None

        min_load = min(loads)
        max_load = max(loads)
        base_load = base.gpu_load_pct

        # 4A. GPU Starvation (sudden sharp drop in GPU load during a spike)
        if base_load is not None and base_load >= t.gpu_starvation_prev_avg_pct:
            drop = base_load - min_load
            if drop >= t.gpu_starvation_drop_pct:
                return _CandidateMatch(
                    priority=86,
                    cause=SpikeCause.GPU_STARVATION_STUTTER,
                    severity=Severity.WARNING,
                    summary=f"GPU load dropped {base_load:.0f}% -> {min_load:.0f}% (CPU / shader / asset stall)",
                    metrics={
                        "gpu_baseline_load_pct": round(base_load, 1),
                        "gpu_min_load_pct": min_load,
                        "gpu_load_drop_pct": round(drop, 1),
                    },
                )

        # 4B. Direct PresentMon 2.x CPU-vs-GPU busy-time classification fallback
        cpu_b = current.fps.cpu_busy_ms
        gpu_b = current.fps.gpu_busy_ms
        if cpu_b is not None and gpu_b is not None and (cpu_b > 0 or gpu_b > 0):
            if cpu_b >= gpu_b * 1.35 and cpu_b >= 10.0 and max_load < t.gpu_bottleneck_pct:
                return _CandidateMatch(
                    priority=72,
                    cause=SpikeCause.CPU_THREAD_BOTTLENECK,
                    severity=Severity.WARNING,
                    summary=f"PresentMon CPUBusy {cpu_b:.1f}ms > GPUBusy {gpu_b:.1f}ms (CPU-bound frame)",
                    metrics={"cpu_busy_ms": cpu_b, "gpu_busy_ms": gpu_b, "gpu_load_pct": max_load},
                )
            if gpu_b >= cpu_b * 1.35 and max_load >= 90.0:
                return _CandidateMatch(
                    priority=66,
                    cause=SpikeCause.GPU_BOTTLENECK,
                    severity=Severity.INFO,
                    summary=f"GPU-bound (GPUBusy {gpu_b:.1f}ms vs CPUBusy {cpu_b:.1f}ms, GPU {max_load:.0f}%)",
                    metrics={"cpu_busy_ms": cpu_b, "gpu_busy_ms": gpu_b, "gpu_load_pct": max_load},
                )

        # 4C. Sustained GPU Bottleneck (pinned 98-100%)
        if max_load >= t.gpu_bottleneck_pct:
            return _CandidateMatch(
                priority=65,
                cause=SpikeCause.GPU_BOTTLENECK,
                severity=Severity.INFO,
                summary=f"GPU pinned at {max_load:.0f}% utilization",
                metrics={"gpu_load_pct": max_load},
            )

        return None
