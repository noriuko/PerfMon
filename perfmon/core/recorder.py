"""Timed benchmark / session recorder with summary statistics and CSV/TXT/JSON export."""

from __future__ import annotations

import array
import csv
import io
import json
import math
import re
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from ..models import SpikeEvent, TelemetrySample
from .io_utils import atomic_write_text


MIN_RECORD_SECONDS = 5
MAX_RECORD_SECONDS = 3600  # 60 minutes


def _percentile(sorted_vals: List[float], pct: float) -> float:
    n = len(sorted_vals)
    if n == 0:
        return 0.0
    if n == 1:
        return sorted_vals[0]
    rank = (pct / 100.0) * (n - 1)
    lo = int(math.floor(rank))
    hi = min(n - 1, lo + 1)
    frac = rank - lo
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * frac


def _avg(vals: List[float]) -> Optional[float]:
    return round(sum(vals) / len(vals), 2) if vals else None


def _min(vals: List[float]) -> Optional[float]:
    return round(min(vals), 2) if vals else None


def _max(vals: List[float]) -> Optional[float]:
    return round(max(vals), 2) if vals else None


@dataclass(slots=True)
class RecordedSample:
    """Compact per-tick snapshot stored during a recording session."""

    timestamp: float
    elapsed_sec: float
    process_name: Optional[str]
    fps: Optional[float]
    fps_1pct_low: Optional[float]
    frame_time_ms: Optional[float]
    max_frame_time_ms: Optional[float]
    cpu_load_pct: float
    cpu_clock_mhz: Optional[float]
    cpu_temp_c: Optional[float]
    cpu_power_w: Optional[float] = None
    cpu_per_core_clock_mhz: List[Optional[float]] = field(default_factory=list)
    cpu_per_core_temp_c: List[Optional[float]] = field(default_factory=list)
    gpu_load_pct: Optional[float] = None
    gpu_clock_mhz: Optional[float] = None
    gpu_temp_c: Optional[float] = None
    gpu_power_w: Optional[float] = None
    ram_used_pct: float = 0.0
    ram_used_gb: float = 0.0
    page_reads_per_sec: float = 0.0


@dataclass
class CoreRecordingStat:
    """Aggregated clock & temperature statistics for a single CPU core."""

    label: str
    clock_avg_mhz: Optional[float] = None
    clock_min_mhz: Optional[float] = None
    clock_max_mhz: Optional[float] = None
    temp_avg_c: Optional[float] = None
    temp_max_c: Optional[float] = None


@dataclass
class RecordingSummary:
    """Aggregated averages, lows, peaks, and spike counts for a recorded session."""

    label: str
    started_at: float
    ended_at: float
    target_duration_sec: float
    actual_duration_sec: float
    sample_count: int
    process_name: Optional[str] = None
    gpu_name: Optional[str] = None

    # FPS & Frame Time
    fps_avg: Optional[float] = None
    fps_min: Optional[float] = None
    fps_max: Optional[float] = None
    fps_1pct_low: Optional[float] = None
    fps_0_1pct_low: Optional[float] = None
    ft_avg_ms: Optional[float] = None
    ft_p99_ms: Optional[float] = None
    ft_max_ms: Optional[float] = None

    # CPU
    cpu_load_avg: Optional[float] = None
    cpu_load_max: Optional[float] = None
    cpu_clock_avg_mhz: Optional[float] = None
    cpu_clock_max_mhz: Optional[float] = None
    cpu_temp_avg_c: Optional[float] = None
    cpu_temp_max_c: Optional[float] = None
    cpu_power_avg_w: Optional[float] = None
    cpu_power_max_w: Optional[float] = None
    per_core_stats: List[CoreRecordingStat] = field(default_factory=list)

    # GPU
    gpu_load_avg: Optional[float] = None
    gpu_load_max: Optional[float] = None
    gpu_clock_avg_mhz: Optional[float] = None
    gpu_clock_max_mhz: Optional[float] = None
    gpu_temp_avg_c: Optional[float] = None
    gpu_temp_max_c: Optional[float] = None
    gpu_power_avg_w: Optional[float] = None
    gpu_power_max_w: Optional[float] = None

    # RAM & Page Faults
    ram_pct_avg: Optional[float] = None
    ram_pct_max: Optional[float] = None
    ram_gb_avg: Optional[float] = None
    ram_gb_max: Optional[float] = None
    page_reads_avg: Optional[float] = None
    page_reads_max: Optional[float] = None

    # Spikes
    spike_count: int = 0
    spikes_by_cause: Dict[str, int] = field(default_factory=dict)
    samples: List[RecordedSample] = field(default_factory=list)
    events: List[SpikeEvent] = field(default_factory=list)
    core_labels: List[str] = field(default_factory=list)

    def summary_rows(self) -> List[tuple[str, str]]:
        """Return ordered (Metric, Value) pairs for display and CSV/TXT export."""
        def _fmt(val: Optional[float], unit: str = "", prec: int = 1) -> str:
            if val is None:
                return "N/A"
            return f"{val:.{prec}f}{unit}"

        rows: List[tuple[str, str]] = [
            ("Config / Label", self.label or "Untitled Run"),
            ("Process", self.process_name or "Desktop / All"),
            ("Started", datetime.fromtimestamp(self.started_at).strftime("%Y-%m-%d %H:%M:%S")),
            ("Duration", f"{self.actual_duration_sec:.1f}s (target {self.target_duration_sec:.0f}s)"),
            ("Samples", str(self.sample_count)),
            ("FPS Average", _fmt(self.fps_avg, " fps")),
            ("FPS 1% Low", _fmt(self.fps_1pct_low, " fps")),
            ("FPS 0.1% Low", _fmt(self.fps_0_1pct_low, " fps")),
            ("FPS Min / Max", f"{_fmt(self.fps_min)} / {_fmt(self.fps_max)} fps" if self.fps_min is not None else "N/A"),
            ("Frame Time Avg", _fmt(self.ft_avg_ms, " ms", 2)),
            ("Frame Time 99th % / Max", f"{_fmt(self.ft_p99_ms, '', 2)} / {_fmt(self.ft_max_ms, '', 2)} ms" if (self.ft_p99_ms is not None or self.ft_max_ms is not None) else "N/A"),
            ("CPU Usage Avg / Max", f"{_fmt(self.cpu_load_avg, '%')} / {_fmt(self.cpu_load_max, '%')}"),
            ("CPU Clock Avg / Max", f"{_fmt(self.cpu_clock_avg_mhz, ' MHz', 0)} / {_fmt(self.cpu_clock_max_mhz, ' MHz', 0)}" if self.cpu_clock_avg_mhz is not None else "N/A"),
            ("CPU Temp Avg / Max", f"{_fmt(self.cpu_temp_avg_c, ' °C')} / {_fmt(self.cpu_temp_max_c, ' °C')}" if self.cpu_temp_avg_c is not None else "N/A"),
            ("CPU Power Avg / Max", f"{_fmt(self.cpu_power_avg_w, ' W')} / {_fmt(self.cpu_power_max_w, ' W')}" if self.cpu_power_avg_w is not None else "N/A"),
            ("GPU Name", self.gpu_name or "N/A"),
            ("GPU Usage Avg / Max", f"{_fmt(self.gpu_load_avg, '%')} / {_fmt(self.gpu_load_max, '%')}" if self.gpu_load_avg is not None else "N/A"),
            ("GPU Clock Avg / Max", f"{_fmt(self.gpu_clock_avg_mhz, ' MHz', 0)} / {_fmt(self.gpu_clock_max_mhz, ' MHz', 0)}" if self.gpu_clock_avg_mhz is not None else "N/A"),
            ("GPU Temp Avg / Max", f"{_fmt(self.gpu_temp_avg_c, ' °C')} / {_fmt(self.gpu_temp_max_c, ' °C')}" if self.gpu_temp_avg_c is not None else "N/A"),
            ("GPU Power Avg / Max", f"{_fmt(self.gpu_power_avg_w, ' W')} / {_fmt(self.gpu_power_max_w, ' W')}" if self.gpu_power_avg_w is not None else "N/A"),
            ("RAM Usage Avg / Max", f"{_fmt(self.ram_pct_avg, '%')} ({_fmt(self.ram_gb_avg, ' GB')}) / {_fmt(self.ram_pct_max, '%')} ({_fmt(self.ram_gb_max, ' GB')})"),
            ("Hard Page Reads Avg / Max", f"{_fmt(self.page_reads_avg, '/s')} / {_fmt(self.page_reads_max, '/s')}"),
            ("Total Lag Spikes", str(self.spike_count)),
        ]
        for cause, count in self.spikes_by_cause.items():
            rows.append((f"  Spike: {cause}", str(count)))
        if self.per_core_stats:
            temps_valid = [c for c in self.per_core_stats if c.temp_max_c is not None]
            if temps_valid:
                hottest = max(temps_valid, key=lambda c: c.temp_max_c or -1.0)
                rows.append(
                    (
                        "Hottest Core",
                        f"{hottest.label} ({_fmt(hottest.temp_avg_c, ' °C')} avg / {_fmt(hottest.temp_max_c, ' °C')} max)",
                    )
                )
            clocks_valid = [c for c in self.per_core_stats if c.clock_avg_mhz is not None]
            if clocks_valid:
                slowest = min(clocks_valid, key=lambda c: c.clock_avg_mhz or 1e9)
                fastest = max(clocks_valid, key=lambda c: c.clock_avg_mhz or -1.0)
                rows.append(
                    (
                        "Fastest / Slowest Core",
                        f"{fastest.label} ({_fmt(fastest.clock_avg_mhz, ' MHz', 0)}) / {slowest.label} ({_fmt(slowest.clock_avg_mhz, ' MHz', 0)})",
                    )
                )
            for cs in self.per_core_stats:
                parts: List[str] = []
                if cs.clock_avg_mhz is not None:
                    parts.append(f"{cs.clock_avg_mhz:.0f} MHz avg ({cs.clock_min_mhz:.0f}-{cs.clock_max_mhz:.0f})")
                if cs.temp_avg_c is not None:
                    parts.append(f"{cs.temp_avg_c:.1f} °C avg ({cs.temp_max_c:.1f} max)")
                rows.append((f"  {cs.label}", " | ".join(parts) if parts else "N/A"))
        return rows

    def format_report_text(self) -> str:
        lines = ["=== PerfMon Benchmark Recording Summary ===", ""]
        pad = max((len(k) for k, _ in self.summary_rows()), default=24) + 2
        for k, v in self.summary_rows():
            lines.append(f"{k:<{pad}}: {v}")
        return "\n".join(lines)

    @staticmethod
    def _sanitize_col_label(label: str) -> str:
        clean = re.sub(r"\s*#?\s*(\d+)", r"\1", label.strip())
        clean = re.sub(r"[^A-Za-z0-9_-]+", "_", clean).strip("_")
        return clean or "Core"

    def export_csv(self, output_path: Path) -> Path:
        """Export summary header + full per-sample time series to CSV atomically."""
        buf = io.StringIO(newline="")
        writer = csv.writer(buf)
        writer.writerow(["# SUMMARY", "Value"])
        for k, v in self.summary_rows():
            writer.writerow([k, v])
        writer.writerow([])
        max_core_clks = max((len(s.cpu_per_core_clock_mhz) for s in self.samples), default=0)
        max_core_tmps = max((len(s.cpu_per_core_temp_c) for s in self.samples), default=0)
        num_cores = max(max_core_clks, max_core_tmps)
        header = [
            "Time",
            "ElapsedSec",
            "Process",
            "FPS",
            "FPS_1PctLow",
            "FrameTimeMs",
            "MaxFrameTimeMs",
            "CPU_LoadPct",
            "CPU_ClockMHz",
            "CPU_TempC",
            "CPU_PowerW",
            "GPU_LoadPct",
            "GPU_ClockMHz",
            "GPU_TempC",
            "GPU_PowerW",
            "RAM_Pct",
            "RAM_GB",
            "PageReadsPerSec",
        ]
        for i in range(num_cores):
            if i < len(self.core_labels):
                core_tag = self._sanitize_col_label(self.core_labels[i])
            elif i < len(self.per_core_stats):
                core_tag = self._sanitize_col_label(self.per_core_stats[i].label)
            else:
                core_tag = f"Core{i + 1}"
            if max_core_clks > i:
                header.append(f"{core_tag}_ClockMHz")
            if max_core_tmps > i:
                header.append(f"{core_tag}_TempC")
        writer.writerow(header)
        for s in self.samples:
            row = [
                datetime.fromtimestamp(s.timestamp).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3],
                f"{s.elapsed_sec:.2f}",
                s.process_name or "",
                f"{s.fps:.1f}" if s.fps is not None else "",
                f"{s.fps_1pct_low:.1f}" if s.fps_1pct_low is not None else "",
                f"{s.frame_time_ms:.2f}" if s.frame_time_ms is not None else "",
                f"{s.max_frame_time_ms:.2f}" if s.max_frame_time_ms is not None else "",
                f"{s.cpu_load_pct:.1f}",
                f"{s.cpu_clock_mhz:.0f}" if s.cpu_clock_mhz is not None else "",
                f"{s.cpu_temp_c:.1f}" if s.cpu_temp_c is not None else "",
                f"{s.cpu_power_w:.1f}" if s.cpu_power_w is not None else "",
                f"{s.gpu_load_pct:.1f}" if s.gpu_load_pct is not None else "",
                f"{s.gpu_clock_mhz:.0f}" if s.gpu_clock_mhz is not None else "",
                f"{s.gpu_temp_c:.1f}" if s.gpu_temp_c is not None else "",
                f"{s.gpu_power_w:.1f}" if s.gpu_power_w is not None else "",
                f"{s.ram_used_pct:.1f}",
                f"{s.ram_used_gb:.2f}",
                f"{s.page_reads_per_sec:.1f}",
            ]
            for i in range(num_cores):
                if max_core_clks > i:
                    v = s.cpu_per_core_clock_mhz[i] if i < len(s.cpu_per_core_clock_mhz) else None
                    row.append(f"{v:.0f}" if v is not None else "")
                if max_core_tmps > i:
                    v = s.cpu_per_core_temp_c[i] if i < len(s.cpu_per_core_temp_c) else None
                    row.append(f"{v:.1f}" if v is not None else "")
            writer.writerow(row)
        atomic_write_text(output_path, buf.getvalue(), encoding="utf-8", newline="")
        return output_path

    def export_txt(self, output_path: Path) -> Path:
        lines = [self.format_report_text()]
        if self.events:
            lines.extend(["", "=== Classified Lag Spikes ==="])
            for ev in self.events:
                lines.append(ev.format_line())
        atomic_write_text(output_path, "\n".join(lines) + "\n", encoding="utf-8")
        return output_path

    def export_json(self, output_path: Path, include_samples: bool = True) -> Path:
        payload = {
            "summary": {k: v for k, v in self.summary_rows()},
            "metrics": {
                "fps_avg": self.fps_avg,
                "fps_min": self.fps_min,
                "fps_max": self.fps_max,
                "fps_1pct_low": self.fps_1pct_low,
                "fps_0_1pct_low": self.fps_0_1pct_low,
                "ft_avg_ms": self.ft_avg_ms,
                "ft_p99_ms": self.ft_p99_ms,
                "ft_max_ms": self.ft_max_ms,
                "cpu_load_avg": self.cpu_load_avg,
                "cpu_load_max": self.cpu_load_max,
                "cpu_clock_avg_mhz": self.cpu_clock_avg_mhz,
                "cpu_clock_max_mhz": self.cpu_clock_max_mhz,
                "cpu_temp_avg_c": self.cpu_temp_avg_c,
                "cpu_temp_max_c": self.cpu_temp_max_c,
                "cpu_power_avg_w": self.cpu_power_avg_w,
                "cpu_power_max_w": self.cpu_power_max_w,
                "gpu_load_avg": self.gpu_load_avg,
                "gpu_load_max": self.gpu_load_max,
                "gpu_clock_avg_mhz": self.gpu_clock_avg_mhz,
                "gpu_clock_max_mhz": self.gpu_clock_max_mhz,
                "gpu_temp_avg_c": self.gpu_temp_avg_c,
                "gpu_temp_max_c": self.gpu_temp_max_c,
                "gpu_power_avg_w": self.gpu_power_avg_w,
                "gpu_power_max_w": self.gpu_power_max_w,
                "ram_pct_avg": self.ram_pct_avg,
                "ram_pct_max": self.ram_pct_max,
                "ram_gb_avg": self.ram_gb_avg,
                "ram_gb_max": self.ram_gb_max,
                "page_reads_avg": self.page_reads_avg,
                "page_reads_max": self.page_reads_max,
                "spike_count": self.spike_count,
                "spikes_by_cause": self.spikes_by_cause,
            },
            "per_core": [
                {
                    "label": c.label,
                    "clock_avg_mhz": c.clock_avg_mhz,
                    "clock_min_mhz": c.clock_min_mhz,
                    "clock_max_mhz": c.clock_max_mhz,
                    "temp_avg_c": c.temp_avg_c,
                    "temp_max_c": c.temp_max_c,
                }
                for c in self.per_core_stats
            ],
            "spikes": [
                {
                    "time_local": datetime.fromtimestamp(ev.timestamp).isoformat(timespec="milliseconds"),
                    "cause": ev.cause.value,
                    "severity": ev.severity.value,
                    "frame_time_ms": ev.frame_time_ms,
                    "fps": ev.fps,
                    "summary": ev.summary,
                }
                for ev in self.events
            ],
        }
        if include_samples:
            payload["samples"] = [
                {
                    "t": round(s.elapsed_sec, 2),
                    "proc": s.process_name,
                    "fps": s.fps,
                    "ft_ms": s.frame_time_ms,
                    "ft_max_ms": s.max_frame_time_ms,
                    "cpu_pct": s.cpu_load_pct,
                    "cpu_mhz": s.cpu_clock_mhz,
                    "cpu_c": s.cpu_temp_c,
                    "cpu_w": s.cpu_power_w,
                    "gpu_pct": s.gpu_load_pct,
                    "gpu_mhz": s.gpu_clock_mhz,
                    "gpu_c": s.gpu_temp_c,
                    "gpu_w": s.gpu_power_w,
                    "ram_pct": s.ram_used_pct,
                    "page_reads": s.page_reads_per_sec,
                }
                for s in self.samples
            ]
        atomic_write_text(output_path, json.dumps(payload, indent=2), encoding="utf-8")
        return output_path


class SessionRecorder:
    """Records telemetry samples, raw frame times & lag spikes for 5s .. 60m."""

    def __init__(self) -> None:
        self.recording: bool = False
        self.label: str = ""
        self.target_duration_sec: float = 60.0
        self.started_at: float = 0.0
        self._started_mono: float = 0.0
        self._paused_offset_sec: float = 0.0
        self._samples: List[RecordedSample] = []
        self._raw_frame_times: "array.array[float]" = array.array("f")
        self._events: List[SpikeEvent] = []
        self._gpu_name: Optional[str] = None
        self._core_labels: List[str] = []

    def start(self, duration_seconds: float, label: str = "") -> None:
        clamped = max(float(MIN_RECORD_SECONDS), min(float(MAX_RECORD_SECONDS), float(duration_seconds)))
        self.recording = True
        self.label = label.strip()
        self.target_duration_sec = clamped
        self.started_at = time.time()
        self._started_mono = time.monotonic()
        self._paused_offset_sec = 0.0
        self._samples = []
        self._raw_frame_times = array.array("f")
        self._events = []
        self._gpu_name = None
        self._core_labels = []

    def add_pause_duration(self, seconds: float) -> None:
        """Exclude time spent paused from the recording countdown and elapsed duration."""
        if self.recording and seconds > 0:
            self._paused_offset_sec += seconds

    def elapsed_seconds(self, now: Optional[float] = None) -> float:
        if not self.recording:
            return 0.0
        if now is not None:
            return max(0.0, now - self.started_at - self._paused_offset_sec)
        return max(0.0, time.monotonic() - self._started_mono - self._paused_offset_sec)

    def remaining_seconds(self, now: Optional[float] = None) -> float:
        if not self.recording:
            return 0.0
        return max(0.0, self.target_duration_sec - self.elapsed_seconds(now))

    def record(self, sample: TelemetrySample, event: Optional[SpikeEvent] = None) -> bool:
        """Append one sample (and optional spike event). Returns True if target duration is reached."""
        if not self.recording:
            return False

        if sample.gpu_name and not self._gpu_name:
            self._gpu_name = sample.gpu_name
        if sample.cpu_core_labels and len(sample.cpu_core_labels) > len(self._core_labels):
            self._core_labels = list(sample.cpu_core_labels)

        if sample.monotonic_ts is not None:
            elapsed = max(0.0, sample.monotonic_ts - self._started_mono - self._paused_offset_sec)
        else:
            elapsed = max(0.0, sample.timestamp - self.started_at - self._paused_offset_sec)

        if sample.fps.raw_frame_times_ms:
            for ft in sample.fps.raw_frame_times_ms:
                if 0.2 <= ft <= 5000.0:
                    self._raw_frame_times.append(float(ft))

        self._samples.append(
            RecordedSample(
                timestamp=sample.timestamp,
                elapsed_sec=elapsed,
                process_name=sample.fps.process_name,
                fps=sample.fps.fps,
                fps_1pct_low=sample.fps.fps_1pct_low,
                frame_time_ms=sample.fps.frame_time_ms,
                max_frame_time_ms=sample.fps.max_frame_time_ms,
                cpu_load_pct=sample.cpu_load_pct,
                cpu_clock_mhz=sample.cpu_clock_mhz,
                cpu_temp_c=sample.cpu_temp_c,
                cpu_power_w=sample.cpu_power_w,
                cpu_per_core_clock_mhz=list(sample.cpu_per_core_clock_mhz),
                cpu_per_core_temp_c=list(sample.cpu_per_core_temp_c),
                gpu_load_pct=sample.gpu_load_pct,
                gpu_clock_mhz=sample.gpu_clock_mhz,
                gpu_temp_c=sample.gpu_temp_c,
                gpu_power_w=sample.gpu_power_w,
                ram_used_pct=sample.ram_used_pct,
                ram_used_gb=sample.ram_used_gb,
                page_reads_per_sec=sample.page_reads_per_sec,
            )
        )
        if event is not None:
            self._events.append(event)

        return elapsed >= self.target_duration_sec

    def stop(self) -> RecordingSummary:
        """Finalize recording and compute aggregated benchmark summary."""
        ended_at = time.time()
        ended_mono = time.monotonic()
        self.recording = False
        samples = self._samples
        events = self._events
        raw_fts = self._raw_frame_times

        actual_dur = (
            max(0.0, samples[-1].elapsed_sec)
            if samples
            else max(0.0, ended_mono - self._started_mono - self._paused_offset_sec)
        )

        procs = [s.process_name for s in samples if s.process_name]
        main_proc = Counter(procs).most_common(1)[0][0] if procs else None

        fps_vals = [s.fps for s in samples if s.fps is not None and s.fps > 0]
        ft_vals = [s.frame_time_ms for s in samples if s.frame_time_ms is not None and s.frame_time_ms > 0]
        peak_ft_vals = [
            (s.max_frame_time_ms or s.frame_time_ms)
            for s in samples
            if (s.max_frame_time_ms or s.frame_time_ms) is not None
        ]

        # Prefer TRUE per-frame times when captured (eliminates window-max distortion!)
        fps_1pct: Optional[float] = None
        fps_0_1pct: Optional[float] = None
        ft_p99: Optional[float] = None
        ft_avg_val: Optional[float] = None
        ft_max_val: Optional[float] = None
        fps_avg: Optional[float] = None
        fps_min_val: Optional[float] = _min(fps_vals)
        fps_max_val: Optional[float] = _max(fps_vals)

        if raw_fts:
            sorted_ft = sorted(raw_fts)
            n = len(sorted_ft)
            mean_ft = sum(sorted_ft) / n
            ft_avg_val = round(mean_ft, 2)
            ft_max_val = round(sorted_ft[-1], 2)
            ft_p99 = round(_percentile(sorted_ft, 99.0), 2)
            if mean_ft > 0:
                fps_avg = round(1000.0 / mean_ft, 1)
            tail_1 = sorted_ft[-max(1, int(math.ceil(n * 0.01))):]
            tail_01 = sorted_ft[-max(1, int(math.ceil(n * 0.001))):]
            mean_1 = sum(tail_1) / len(tail_1)
            mean_01 = sum(tail_01) / len(tail_01)
            if mean_1 > 0:
                fps_1pct = round(1000.0 / mean_1, 1)
            if mean_01 > 0:
                fps_0_1pct = round(1000.0 / mean_01, 1)
        else:
            if peak_ft_vals:
                sorted_ft = sorted(peak_ft_vals)
                ft_p99 = round(_percentile(sorted_ft, 99.0), 2)
                ft_max_val = round(sorted_ft[-1], 2)
                n = len(sorted_ft)
                tail_1 = sorted_ft[-max(1, int(math.ceil(n * 0.01))):]
                tail_01 = sorted_ft[-max(1, int(math.ceil(n * 0.001))):]
                mean_1 = sum(tail_1) / len(tail_1)
                mean_01 = sum(tail_01) / len(tail_01)
                if mean_1 > 0:
                    fps_1pct = round(1000.0 / mean_1, 1)
                if mean_01 > 0:
                    fps_0_1pct = round(1000.0 / mean_01, 1)
            if ft_vals:
                mean_ft = sum(ft_vals) / len(ft_vals)
                ft_avg_val = round(mean_ft, 2)
                if mean_ft > 0:
                    fps_avg = round(1000.0 / mean_ft, 1)
            elif fps_vals:
                fps_avg = _avg(fps_vals)

        cpu_loads = [s.cpu_load_pct for s in samples]
        cpu_clocks = [s.cpu_clock_mhz for s in samples if s.cpu_clock_mhz is not None]
        cpu_temps = [s.cpu_temp_c for s in samples if s.cpu_temp_c is not None]
        cpu_powers = [s.cpu_power_w for s in samples if s.cpu_power_w is not None]

        # Aggregate aligned per-core clocks & temps (skip None entries cleanly)
        num_cores = max(
            max((len(s.cpu_per_core_clock_mhz) for s in samples), default=0),
            max((len(s.cpu_per_core_temp_c) for s in samples), default=0),
        )
        per_core_stats: List[CoreRecordingStat] = []
        for idx in range(num_cores):
            lbl = self._core_labels[idx] if idx < len(self._core_labels) else f"Core #{idx + 1}"
            c_clks = [
                s.cpu_per_core_clock_mhz[idx]
                for s in samples
                if idx < len(s.cpu_per_core_clock_mhz) and s.cpu_per_core_clock_mhz[idx] is not None
            ]
            c_tmps = [
                s.cpu_per_core_temp_c[idx]
                for s in samples
                if idx < len(s.cpu_per_core_temp_c) and s.cpu_per_core_temp_c[idx] is not None
            ]
            per_core_stats.append(
                CoreRecordingStat(
                    label=lbl,
                    clock_avg_mhz=_avg(c_clks),
                    clock_min_mhz=_min(c_clks),
                    clock_max_mhz=_max(c_clks),
                    temp_avg_c=_avg(c_tmps),
                    temp_max_c=_max(c_tmps),
                )
            )

        gpu_loads = [s.gpu_load_pct for s in samples if s.gpu_load_pct is not None]
        gpu_clocks = [s.gpu_clock_mhz for s in samples if s.gpu_clock_mhz is not None]
        gpu_temps = [s.gpu_temp_c for s in samples if s.gpu_temp_c is not None]
        gpu_powers = [s.gpu_power_w for s in samples if s.gpu_power_w is not None]

        ram_pcts = [s.ram_used_pct for s in samples]
        ram_gbs = [s.ram_used_gb for s in samples]
        page_reads = [s.page_reads_per_sec for s in samples]

        cause_counts = dict(Counter(ev.cause.value for ev in events))

        return RecordingSummary(
            label=self.label,
            started_at=self.started_at,
            ended_at=ended_at,
            target_duration_sec=self.target_duration_sec,
            actual_duration_sec=round(actual_dur, 1),
            sample_count=len(samples),
            process_name=main_proc,
            gpu_name=self._gpu_name,
            fps_avg=fps_avg,
            fps_min=fps_min_val,
            fps_max=fps_max_val,
            fps_1pct_low=fps_1pct,
            fps_0_1pct_low=fps_0_1pct,
            ft_avg_ms=ft_avg_val,
            ft_p99_ms=ft_p99,
            ft_max_ms=ft_max_val,
            cpu_load_avg=_avg(cpu_loads),
            cpu_load_max=_max(cpu_loads),
            cpu_clock_avg_mhz=_avg(cpu_clocks),
            cpu_clock_max_mhz=_max(cpu_clocks),
            cpu_temp_avg_c=_avg(cpu_temps),
            cpu_temp_max_c=_max(cpu_temps),
            cpu_power_avg_w=_avg(cpu_powers),
            cpu_power_max_w=_max(cpu_powers),
            per_core_stats=per_core_stats,
            gpu_load_avg=_avg(gpu_loads),
            gpu_load_max=_max(gpu_loads),
            gpu_clock_avg_mhz=_avg(gpu_clocks),
            gpu_clock_max_mhz=_max(gpu_clocks),
            gpu_temp_avg_c=_avg(gpu_temps),
            gpu_temp_max_c=_max(gpu_temps),
            gpu_power_avg_w=_avg(gpu_powers),
            gpu_power_max_w=_max(gpu_powers),
            ram_pct_avg=_avg(ram_pcts),
            ram_pct_max=_max(ram_pcts),
            ram_gb_avg=_avg(ram_gbs),
            ram_gb_max=_max(ram_gbs),
            page_reads_avg=_avg(page_reads),
            page_reads_max=_max(page_reads),
            spike_count=len(events),
            spikes_by_cause=cause_counts,
            samples=list(samples),
            events=list(events),
            core_labels=list(self._core_labels),
        )


# ---------------------------------------------------------------------------
# Recording Loader & Side-by-Side Comparison Engine
# ---------------------------------------------------------------------------

_FLOAT_RE = re.compile(r"[-+]?\d+(?:\.\d+)?")


def _extract_floats(text: str) -> List[float]:
    if not text or text.strip().upper() == "N/A":
        return []
    return [float(m.group(0)) for m in _FLOAT_RE.finditer(text)]


def _first_float(text: str) -> Optional[float]:
    vals = _extract_floats(text)
    return vals[0] if vals else None


def _pair_floats(text: str) -> Tuple[Optional[float], Optional[float]]:
    if not text or text.strip().upper() == "N/A":
        return None, None
    parts = text.split("/", 1)
    first = _first_float(parts[0]) if len(parts) >= 1 else None
    second = _first_float(parts[1]) if len(parts) >= 2 else None
    return first, second


@dataclass
class LoadedRecording:
    """Normalized metadata and numeric metrics loaded from a .csv or .json export."""

    path: Path
    label: str
    process_name: str
    started: str
    duration: str
    sample_count: int
    gpu_name: str
    metrics: Dict[str, Optional[float]] = field(default_factory=dict)

    @property
    def display_name(self) -> str:
        clean = self.label.strip()
        if clean and clean.lower() != "untitled run":
            return f"{clean} ({self.path.name})"
        return self.path.name


@dataclass
class ComparisonRow:
    """One metric row comparing Run B (target) against Run A (baseline)."""

    metric: str
    val_a: str
    val_b: str
    delta_str: str
    pct_str: str
    verdict: str  # "better" | "worse" | "neutral"


def list_recording_files(recordings_dir: Path) -> List[Path]:
    """Return exported .csv and .json benchmark files sorted newest first."""
    if not recordings_dir.exists() or not recordings_dir.is_dir():
        return []
    files = [
        p
        for p in recordings_dir.iterdir()
        if p.is_file()
        and p.suffix.lower() in {".csv", ".json"}
        and not p.name.lower().startswith("compare_")
    ]
    files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return files


def load_recording_file(path: Path) -> LoadedRecording:
    """Load a PerfMon benchmark export (.csv or .json) into a normalized LoadedRecording."""
    file_path = Path(path)
    if not file_path.exists():
        raise FileNotFoundError(f"Recording file not found: {file_path}")

    suffix = file_path.suffix.lower()
    if suffix == ".json":
        return _load_recording_json(file_path)
    if suffix == ".csv":
        return _load_recording_csv(file_path)
    raise ValueError(f"Unsupported recording format '{suffix}'. Expected .csv or .json.")


def _to_opt_float(val: object) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _load_recording_json(path: Path) -> LoadedRecording:
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or "metrics" not in raw:
        raise ValueError(f"Not a valid PerfMon JSON recording: {path.name}")

    summary = raw.get("summary") or {}
    m = raw.get("metrics") or {}

    metric_keys = [
        "fps_avg",
        "fps_1pct_low",
        "fps_0_1pct_low",
        "fps_min",
        "fps_max",
        "ft_avg_ms",
        "ft_p99_ms",
        "ft_max_ms",
        "cpu_load_avg",
        "cpu_load_max",
        "cpu_clock_avg_mhz",
        "cpu_clock_max_mhz",
        "cpu_temp_avg_c",
        "cpu_temp_max_c",
        "cpu_power_avg_w",
        "cpu_power_max_w",
        "gpu_load_avg",
        "gpu_load_max",
        "gpu_clock_avg_mhz",
        "gpu_clock_max_mhz",
        "gpu_temp_avg_c",
        "gpu_temp_max_c",
        "gpu_power_avg_w",
        "gpu_power_max_w",
        "ram_pct_avg",
        "ram_pct_max",
        "ram_gb_avg",
        "ram_gb_max",
        "page_reads_avg",
        "page_reads_max",
        "spike_count",
    ]
    metrics = {k: _to_opt_float(m.get(k)) for k in metric_keys}

    # Backfill max fields from summary text if an older JSON export omitted them
    if metrics["gpu_load_max"] is None and "GPU Usage Avg / Max" in summary:
        _, metrics["gpu_load_max"] = _pair_floats(str(summary["GPU Usage Avg / Max"]))
    if metrics["gpu_power_max_w"] is None and "GPU Power Avg / Max" in summary:
        _, metrics["gpu_power_max_w"] = _pair_floats(str(summary["GPU Power Avg / Max"]))

    samples_raw = summary.get("Samples", "0")
    try:
        sample_count = int(_first_float(str(samples_raw)) or 0)
    except (TypeError, ValueError):
        sample_count = 0

    return LoadedRecording(
        path=path,
        label=str(summary.get("Config / Label") or path.stem),
        process_name=str(summary.get("Process") or "Desktop / All"),
        started=str(summary.get("Started") or ""),
        duration=str(summary.get("Duration") or ""),
        sample_count=sample_count,
        gpu_name=str(summary.get("GPU Name") or "N/A"),
        metrics=metrics,
    )


def _load_recording_csv(path: Path) -> LoadedRecording:
    summary: Dict[str, str] = {}
    with path.open("r", encoding="utf-8-sig", newline="") as fh:
        reader = csv.reader(fh)
        for row in reader:
            if not row:
                if summary:
                    break
                continue
            key = row[0].strip()
            if key.upper().startswith("# SUMMARY"):
                continue
            if key == "Time":
                break
            val = row[1].strip() if len(row) > 1 else ""
            summary[key] = val

    if not summary:
        raise ValueError(f"No PerfMon summary header found in CSV: {path.name}")

    fps_min, fps_max = _pair_floats(summary.get("FPS Min / Max", ""))
    ft_p99, ft_max = _pair_floats(summary.get("Frame Time 99th % / Max", ""))
    cpu_avg, cpu_max = _pair_floats(summary.get("CPU Usage Avg / Max", ""))
    cpu_clk_avg, _ = _pair_floats(summary.get("CPU Clock Avg / Max", ""))
    cpu_t_avg, cpu_t_max = _pair_floats(summary.get("CPU Temp Avg / Max", ""))
    cpu_p_avg, cpu_p_max = _pair_floats(summary.get("CPU Power Avg / Max", ""))
    gpu_avg, gpu_max = _pair_floats(summary.get("GPU Usage Avg / Max", ""))
    gpu_clk_avg, _ = _pair_floats(summary.get("GPU Clock Avg / Max", ""))
    gpu_t_avg, gpu_t_max = _pair_floats(summary.get("GPU Temp Avg / Max", ""))
    gpu_p_avg, gpu_p_max = _pair_floats(summary.get("GPU Power Avg / Max", ""))

    # RAM Usage Avg / Max format: "42.5% (13.6 GB) / 48.0% (15.4 GB)"
    ram_raw = summary.get("RAM Usage Avg / Max", "")
    ram_avg_part = ram_raw.split("/", 1)[0] if ram_raw else ""
    ram_nums = _extract_floats(ram_avg_part)
    ram_pct_avg = ram_nums[0] if len(ram_nums) >= 1 else None
    ram_gb_avg = ram_nums[1] if len(ram_nums) >= 2 else None

    metrics: Dict[str, Optional[float]] = {
        "fps_avg": _first_float(summary.get("FPS Average", "")),
        "fps_1pct_low": _first_float(summary.get("FPS 1% Low", "")),
        "fps_0_1pct_low": _first_float(summary.get("FPS 0.1% Low", "")),
        "fps_min": fps_min,
        "fps_max": fps_max,
        "ft_avg_ms": _first_float(summary.get("Frame Time Avg", "")),
        "ft_p99_ms": ft_p99,
        "ft_max_ms": ft_max,
        "cpu_load_avg": cpu_avg,
        "cpu_load_max": cpu_max,
        "cpu_clock_avg_mhz": cpu_clk_avg,
        "cpu_temp_avg_c": cpu_t_avg,
        "cpu_temp_max_c": cpu_t_max,
        "cpu_power_avg_w": cpu_p_avg,
        "cpu_power_max_w": cpu_p_max,
        "gpu_load_avg": gpu_avg,
        "gpu_load_max": gpu_max,
        "gpu_clock_avg_mhz": gpu_clk_avg,
        "gpu_temp_avg_c": gpu_t_avg,
        "gpu_temp_max_c": gpu_t_max,
        "gpu_power_avg_w": gpu_p_avg,
        "gpu_power_max_w": gpu_p_max,
        "ram_pct_avg": ram_pct_avg,
        "ram_gb_avg": ram_gb_avg,
        "spike_count": _first_float(summary.get("Total Lag Spikes", "")),
    }

    sample_count = int(_first_float(summary.get("Samples", "0")) or 0)

    return LoadedRecording(
        path=path,
        label=summary.get("Config / Label") or path.stem,
        process_name=summary.get("Process") or "Desktop / All",
        started=summary.get("Started") or "",
        duration=summary.get("Duration") or "",
        sample_count=sample_count,
        gpu_name=summary.get("GPU Name") or "N/A",
        metrics=metrics,
    )


# (display_name, metric_key, unit, precision, polarity)
# polarity: "higher" (higher is better), "lower" (lower is better), "neutral"
_COMPARISON_SPECS: List[Tuple[str, str, str, int, str]] = [
    ("FPS Average", "fps_avg", " fps", 1, "higher"),
    ("FPS 1% Low", "fps_1pct_low", " fps", 1, "higher"),
    ("FPS 0.1% Low", "fps_0_1pct_low", " fps", 1, "higher"),
    ("FPS Min", "fps_min", " fps", 1, "higher"),
    ("FPS Max", "fps_max", " fps", 1, "higher"),
    ("Frame Time Avg", "ft_avg_ms", " ms", 2, "lower"),
    ("Frame Time 99th %", "ft_p99_ms", " ms", 2, "lower"),
    ("Frame Time Max", "ft_max_ms", " ms", 2, "lower"),
    ("CPU Usage Avg", "cpu_load_avg", "%", 1, "neutral"),
    ("CPU Temp Avg", "cpu_temp_avg_c", " °C", 1, "lower"),
    ("CPU Temp Max", "cpu_temp_max_c", " °C", 1, "lower"),
    ("CPU Power Avg", "cpu_power_avg_w", " W", 1, "neutral"),
    ("GPU Usage Avg", "gpu_load_avg", "%", 1, "neutral"),
    ("GPU Temp Avg", "gpu_temp_avg_c", " °C", 1, "lower"),
    ("GPU Temp Max", "gpu_temp_max_c", " °C", 1, "lower"),
    ("GPU Power Avg", "gpu_power_avg_w", " W", 1, "neutral"),
    ("RAM Usage Avg", "ram_pct_avg", "%", 1, "lower"),
    ("Total Lag Spikes", "spike_count", "", 0, "lower"),
]


def compare_recordings(
    run_a: LoadedRecording,
    run_b: LoadedRecording,
) -> Tuple[str, List[ComparisonRow]]:
    """Compare Run B (target) against Run A (baseline) across all tracked metrics."""
    rows: List[ComparisonRow] = []

    def _fmt(v: Optional[float], unit: str, prec: int) -> str:
        if v is None:
            return "N/A"
        return f"{v:.{prec}f}{unit}"

    for title, key, unit, prec, polarity in _COMPARISON_SPECS:
        a = run_a.metrics.get(key)
        b = run_b.metrics.get(key)
        val_a = _fmt(a, unit, prec)
        val_b = _fmt(b, unit, prec)

        if a is None or b is None:
            rows.append(
                ComparisonRow(
                    metric=title,
                    val_a=val_a,
                    val_b=val_b,
                    delta_str="—",
                    pct_str="—",
                    verdict="neutral",
                )
            )
            continue

        delta = b - a
        deadzone = 0.005 if prec >= 2 else (0.05 if prec == 1 else 0.0)
        sign = "+" if delta > deadzone else ""
        delta_str = f"{sign}{delta:.{prec}f}{unit}"

        if abs(delta) <= deadzone:
            pct_str = "0.0%"
        elif abs(a) > 1e-9:
            pct = (delta / abs(a)) * 100.0
            pct_sign = "+" if pct > 0.05 else ""
            pct_str = f"{pct_sign}{pct:.1f}%"
        else:
            pct_str = "—"

        if abs(delta) <= deadzone or polarity == "neutral":
            verdict = "neutral"
        elif polarity == "higher":
            verdict = "better" if delta > 0 else "worse"
        else:
            verdict = "better" if delta < 0 else "worse"

        rows.append(
            ComparisonRow(
                metric=title,
                val_a=val_a,
                val_b=val_b,
                delta_str=delta_str,
                pct_str=pct_str,
                verdict=verdict,
            )
        )

    # Build a crisp one-line headline verdict comparing B vs A
    highlights: List[str] = []
    fps_a, fps_b = run_a.metrics.get("fps_avg"), run_b.metrics.get("fps_avg")
    if fps_a and fps_b and fps_a > 0:
        d = fps_b - fps_a
        pct = (d / fps_a) * 100.0
        highlights.append(f"Avg FPS {d:+.1f} ({pct:+.1f}%)")
    low_a, low_b = run_a.metrics.get("fps_1pct_low"), run_b.metrics.get("fps_1pct_low")
    if low_a and low_b and low_a > 0:
        d = low_b - low_a
        pct = (d / low_a) * 100.0
        highlights.append(f"1% Low {d:+.1f} ({pct:+.1f}%)")
    sp_a, sp_b = run_a.metrics.get("spike_count"), run_b.metrics.get("spike_count")
    if sp_a is not None and sp_b is not None:
        d_sp = int(round(sp_b - sp_a))
        highlights.append(f"Spikes {d_sp:+d}")

    name_a = run_a.label or run_a.path.stem
    name_b = run_b.label or run_b.path.stem
    if highlights:
        headline = f"{name_b} vs {name_a}: " + "  ·  ".join(highlights)
    else:
        headline = f"Comparing {name_b} against {name_a}"

    return headline, rows


def format_comparison_text(
    run_a: LoadedRecording,
    run_b: LoadedRecording,
    headline: str,
    rows: List[ComparisonRow],
) -> str:
    """Format a plain-text side-by-side comparison table."""
    lines = [
        "=== PerfMon Benchmark Comparison ===",
        headline,
        f"Baseline (A): {run_a.display_name}  [{run_a.process_name}, {run_a.duration}]",
        f"Target   (B): {run_b.display_name}  [{run_b.process_name}, {run_b.duration}]",
        "",
        f"{'Metric':<22} {'Baseline (A)':>14} {'Target (B)':>14} {'Delta':>14} {'Change':>9}",
        "-" * 77,
    ]
    for r in rows:
        lines.append(
            f"{r.metric:<22} {r.val_a:>14} {r.val_b:>14} {r.delta_str:>14} {r.pct_str:>9}"
        )
    return "\n".join(lines)


def export_comparison_csv(
    run_a: LoadedRecording,
    run_b: LoadedRecording,
    headline: str,
    rows: List[ComparisonRow],
    output_path: Path,
) -> Path:
    """Export the side-by-side comparison table to CSV atomically."""
    buf = io.StringIO(newline="")
    writer = csv.writer(buf)
    writer.writerow(["# COMPARISON", headline])
    writer.writerow(["Baseline (A)", run_a.display_name, run_a.process_name, run_a.duration])
    writer.writerow(["Target (B)", run_b.display_name, run_b.process_name, run_b.duration])
    writer.writerow([])
    writer.writerow(["Metric", "Baseline (A)", "Target (B)", "Delta", "Change %", "Verdict"])
    for r in rows:
        writer.writerow([r.metric, r.val_a, r.val_b, r.delta_str, r.pct_str, r.verdict])
    atomic_write_text(output_path, buf.getvalue(), encoding="utf-8", newline="")
    return output_path
