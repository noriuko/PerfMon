"""Heuristic lag-spike and bottleneck classification engine.

Implements the four bottleneck patterns over a rolling ring buffer:
  1. Thermal Throttling (Clock Drop + High Temp) for CPU and GPU
  2. CPU Thread Bottleneck (Single-Core Saturation)
  3. RAM / Pagefile Thrashing (High RAM % + Hard Page Reads/sec Spike)
  4. GPU Bottleneck vs. GPU Starvation (Shader / Asset / CPU Stall)
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

from ..config import DetectionThresholds
from ..models import Severity, SpikeCause, SpikeEvent, TelemetrySample
from .buffer import TelemetryRingBuffer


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
        self._last_fps_spike_ts: float = 0.0

    def reset(self) -> None:
        self._last_emitted_by_cause.clear()
        self._last_fps_spike_ts = 0.0

    def analyze(self, buffer: TelemetryRingBuffer, current: TelemetrySample) -> Optional[SpikeEvent]:
        """Inspect the latest sample + recent window against the rolling buffer."""
        recent = buffer.recent(2)
        if not recent:
            recent = [current]

        t = self.thresholds
        now = current.timestamp
        peak_ft = current.fps.max_frame_time_ms or current.fps.frame_time_ms
        avg_ft = buffer.rolling_avg_frame_time_ms(window_sec=10.0, exclude_latest=2)

        # Check whether a frame-time spike occurred
        is_fps_spike = False
        if peak_ft is not None:
            if avg_ft is not None and avg_ft > 0:
                is_fps_spike = (
                    peak_ft >= t.frame_time_abs_min_ms
                    and peak_ft >= avg_ft * t.frame_time_spike_multiplier
                )
            else:
                is_fps_spike = peak_ft >= t.frame_time_abs_min_ms

        if is_fps_spike:
            if (now - self._last_fps_spike_ts) < t.spike_cooldown_sec:
                return None

            matches = self._evaluate_all_patterns(buffer, recent, include_fps_dependent=True)
            if matches:
                matches.sort(key=lambda m: m.priority, reverse=True)
                primary = matches[0]
                secondary = [m.cause for m in matches[1:] if m.cause != primary.cause]
                self._last_fps_spike_ts = now
                self._last_emitted_by_cause[primary.cause] = now
                return SpikeEvent(
                    timestamp=now,
                    cause=primary.cause,
                    severity=primary.severity,
                    summary=primary.summary,
                    frame_time_ms=peak_ft,
                    avg_frame_time_ms=round(avg_ft, 2) if avg_ft is not None else None,
                    fps=current.fps.fps,
                    process_name=current.fps.process_name,
                    secondary_causes=secondary,
                    metrics=primary.metrics,
                )

            # Frame-time spiked without crossing any hardware threshold
            self._last_fps_spike_ts = now
            self._last_emitted_by_cause[SpikeCause.UNCLASSIFIED_STUTTER] = now
            baseline_str = f"avg {avg_ft:.1f}ms -> peak {peak_ft:.1f}ms" if avg_ft else f"peak {peak_ft:.1f}ms"
            return SpikeEvent(
                timestamp=now,
                cause=SpikeCause.UNCLASSIFIED_STUTTER,
                severity=Severity.WARNING,
                summary=f"{baseline_str} (CPU {current.cpu_load_pct:.0f}%, GPU {current.gpu_load_pct or 0:.0f}%, RAM {current.ram_used_pct:.0f}%)",
                frame_time_ms=peak_ft,
                avg_frame_time_ms=round(avg_ft, 2) if avg_ft is not None else None,
                fps=current.fps.fps,
                process_name=current.fps.process_name,
                metrics={
                    "cpu_load_pct": current.cpu_load_pct,
                    "gpu_load_pct": current.gpu_load_pct,
                    "ram_used_pct": current.ram_used_pct,
                },
            )

        # Hardware-only anomaly checks (useful even when no game/FPS feed is active)
        if self.enable_hw_only_alerts and peak_ft is None:
            matches = self._evaluate_all_patterns(buffer, recent, include_fps_dependent=False)
            if matches:
                matches.sort(key=lambda m: m.priority, reverse=True)
                primary = matches[0]
                last_ts = self._last_emitted_by_cause.get(primary.cause, 0.0)
                if (now - last_ts) >= t.hw_only_alert_cooldown_sec:
                    self._last_emitted_by_cause[primary.cause] = now
                    return SpikeEvent(
                        timestamp=now,
                        cause=primary.cause,
                        severity=primary.severity,
                        summary=primary.summary,
                        process_name=current.fps.process_name,
                        secondary_causes=[m.cause for m in matches[1:] if m.cause != primary.cause],
                        metrics=primary.metrics,
                    )

        return None

    def _evaluate_all_patterns(
        self,
        buffer: TelemetryRingBuffer,
        recent: List[TelemetrySample],
        include_fps_dependent: bool,
    ) -> List[_CandidateMatch]:
        matches: List[_CandidateMatch] = []

        cpu_therm = self._check_cpu_thermal(buffer, recent)
        if cpu_therm:
            matches.append(cpu_therm)

        gpu_therm = self._check_gpu_thermal(buffer, recent)
        if gpu_therm:
            matches.append(gpu_therm)

        ram_thrash = self._check_ram_thrashing(buffer, recent)
        if ram_thrash:
            matches.append(ram_thrash)

        if include_fps_dependent:
            cpu_core = self._check_cpu_single_core(recent)
            if cpu_core:
                matches.append(cpu_core)

            gpu_pattern = self._check_gpu_starvation_or_bottleneck(buffer, recent)
            if gpu_pattern:
                matches.append(gpu_pattern)

        return matches

    # 1A. CPU Thermal Throttling
    def _check_cpu_thermal(
        self, buffer: TelemetryRingBuffer, recent: List[TelemetrySample]
    ) -> Optional[_CandidateMatch]:
        t = self.thresholds
        temps = [s.cpu_temp_c for s in recent if s.cpu_temp_c is not None]
        clocks = [s.cpu_clock_mhz for s in recent if s.cpu_clock_mhz is not None]
        if not temps or not clocks:
            return None

        max_temp = max(temps)
        max_load = max(s.cpu_load_pct for s in recent)
        if max_temp < t.cpu_thermal_temp_c or max_load < t.cpu_thermal_min_load_pct:
            return None

        base_clock = buffer.rolling_avg_cpu_clock_mhz(window_sec=10.0, exclude_latest=len(recent))
        if not base_clock or base_clock <= 0:
            return None

        min_clock = min(clocks)
        drop_pct = ((base_clock - min_clock) / base_clock) * 100.0
        if drop_pct >= t.cpu_clock_drop_pct:
            return _CandidateMatch(
                priority=100,
                cause=SpikeCause.THERMAL_THROTTLE_CPU,
                severity=Severity.CRITICAL,
                summary=f"CPU {max_temp:.1f}°C, clock dropped {base_clock:.0f} -> {min_clock:.0f} MHz (-{drop_pct:.0f}%)",
                metrics={
                    "cpu_temp_c": max_temp,
                    "cpu_clock_mhz": min_clock,
                    "cpu_baseline_clock_mhz": round(base_clock, 1),
                    "clock_drop_pct": round(drop_pct, 1),
                },
            )
        return None

    # 1B. GPU Thermal Throttling
    def _check_gpu_thermal(
        self, buffer: TelemetryRingBuffer, recent: List[TelemetrySample]
    ) -> Optional[_CandidateMatch]:
        t = self.thresholds
        temps = [s.gpu_temp_c for s in recent if s.gpu_temp_c is not None]
        clocks = [s.gpu_clock_mhz for s in recent if s.gpu_clock_mhz is not None]
        loads = [s.gpu_load_pct for s in recent if s.gpu_load_pct is not None]
        hw_flag = any(s.gpu_thermal_throttle_flag for s in recent)

        max_temp = max(temps) if temps else None
        min_clock = min(clocks) if clocks else None
        max_load = max(loads) if loads else 0.0
        base_clock = buffer.rolling_avg_gpu_clock_mhz(window_sec=10.0, exclude_latest=len(recent))

        drop_pct: Optional[float] = None
        if base_clock and base_clock > 0 and min_clock is not None:
            drop_pct = ((base_clock - min_clock) / base_clock) * 100.0

        clock_temp_trigger = (
            max_temp is not None
            and max_temp >= t.gpu_thermal_temp_c
            and max_load >= t.gpu_thermal_min_load_pct
            and drop_pct is not None
            and drop_pct >= t.gpu_clock_drop_pct
        )

        if hw_flag or clock_temp_trigger:
            temp_s = f"{max_temp:.1f}°C" if max_temp is not None else "high temp"
            if base_clock and min_clock is not None and drop_pct is not None and drop_pct > 1.0:
                detail = f"GPU {temp_s}, clock dropped {base_clock:.0f} -> {min_clock:.0f} MHz (-{drop_pct:.0f}%)"
            else:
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
        self, buffer: TelemetryRingBuffer, recent: List[TelemetrySample]
    ) -> Optional[_CandidateMatch]:
        t = self.thresholds
        max_ram = max(s.ram_used_pct for s in recent)
        if max_ram < t.ram_high_pct:
            return None

        max_reads = max(s.page_reads_per_sec for s in recent)
        base_reads = buffer.rolling_avg_page_reads(window_sec=10.0, exclude_latest=len(recent)) or 0.0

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

    # 4. GPU Starvation vs. Sustained GPU Bottleneck
    def _check_gpu_starvation_or_bottleneck(
        self, buffer: TelemetryRingBuffer, recent: List[TelemetrySample]
    ) -> Optional[_CandidateMatch]:
        t = self.thresholds
        loads = [s.gpu_load_pct for s in recent if s.gpu_load_pct is not None]
        if not loads:
            return None

        min_load = min(loads)
        max_load = max(loads)
        base_load = buffer.rolling_avg_gpu_load_pct(window_sec=10.0, exclude_latest=len(recent))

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

        # 4B. Sustained GPU Bottleneck (pinned 98-100%)
        if max_load >= t.gpu_bottleneck_pct:
            return _CandidateMatch(
                priority=65,
                cause=SpikeCause.GPU_BOTTLENECK,
                severity=Severity.INFO,
                summary=f"GPU pinned at {max_load:.0f}% utilization",
                metrics={"gpu_load_pct": max_load},
            )

        return None
