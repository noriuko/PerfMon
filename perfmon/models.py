"""Core data models for telemetry samples, FPS metrics, and classified lag spikes."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Dict, List, Optional


class SpikeCause(str, Enum):
    THERMAL_THROTTLE_CPU = "CPU Thermal Throttling"
    THERMAL_THROTTLE_GPU = "GPU Thermal Throttling"
    CPU_THREAD_BOTTLENECK = "CPU Single-Core Bottleneck"
    RAM_PAGEFILE_THRASHING = "RAM / Pagefile Thrashing"
    GPU_STARVATION_STUTTER = "GPU Starvation (Shader / Asset / CPU Stall)"
    GPU_BOTTLENECK = "GPU Bottleneck"
    UNCLASSIFIED_STUTTER = "Unclassified Frame-Time Spike"


class Severity(str, Enum):
    INFO = "info"
    WARNING = "warning"
    CRITICAL = "critical"


@dataclass
class FPSSnapshot:
    """Aggregated frame-time telemetry over the latest polling window."""

    source: str = "none"                      # "presentmon", "rtss", "demo", "none"
    process_name: Optional[str] = None
    process_id: Optional[int] = None
    fps: Optional[float] = None               # Current (instantaneous window) FPS
    fps_avg: Optional[float] = None           # Rolling average FPS (10s window)
    fps_1pct_low: Optional[float] = None      # 1% low FPS (slowest 1% of frames)
    fps_0_1pct_low: Optional[float] = None    # 0.1% low FPS
    frame_time_ms: Optional[float] = None     # Mean frame time in window (ms)
    max_frame_time_ms: Optional[float] = None # Worst single frame in window (ms)
    sample_count: int = 0
    raw_frame_times_ms: List[float] = field(default_factory=list)
    cpu_busy_ms: Optional[float] = None
    gpu_busy_ms: Optional[float] = None
    dropped_frames: int = 0


@dataclass
class TelemetrySample:
    """Single point-in-time hardware + FPS snapshot stored in the rolling ring buffer."""

    timestamp: float                          # time.time() epoch seconds
    # CPU metrics
    cpu_load_pct: float = 0.0
    cpu_per_core_pct: List[float] = field(default_factory=list)
    cpu_max_core_pct: float = 0.0
    cpu_max_core_idx: int = 0
    cpu_clock_mhz: Optional[float] = None
    cpu_max_clock_mhz: Optional[float] = None
    cpu_per_core_clock_mhz: List[Optional[float]] = field(default_factory=list)
    cpu_per_core_temp_c: List[Optional[float]] = field(default_factory=list)
    cpu_core_labels: List[str] = field(default_factory=list)
    cpu_temp_c: Optional[float] = None
    cpu_power_w: Optional[float] = None

    # RAM & Pagefile metrics
    ram_used_pct: float = 0.0
    ram_used_gb: float = 0.0
    ram_total_gb: float = 0.0
    page_reads_per_sec: float = 0.0           # Hard page faults (\Memory\Page Reads/sec)
    pages_input_per_sec: float = 0.0

    # GPU metrics
    gpu_name: Optional[str] = None
    gpu_load_pct: Optional[float] = None
    gpu_clock_mhz: Optional[float] = None
    gpu_mem_clock_mhz: Optional[float] = None
    gpu_temp_c: Optional[float] = None
    gpu_power_w: Optional[float] = None
    gpu_vram_used_mb: Optional[float] = None
    gpu_vram_total_mb: Optional[float] = None
    gpu_thermal_throttle_flag: bool = False   # Direct NVML hardware flag if available

    # Game FPS / Frame-time metrics
    fps: FPSSnapshot = field(default_factory=FPSSnapshot)
    monotonic_ts: Optional[float] = None      # time.monotonic() seconds for NTP-safe deltas


@dataclass
class SpikeEvent:
    """Classified lag spike or hardware anomaly event."""

    timestamp: float
    cause: SpikeCause
    severity: Severity
    summary: str                              # Short human-readable explanation
    frame_time_ms: Optional[float] = None     # Triggering peak frame time (None if HW-only)
    avg_frame_time_ms: Optional[float] = None # Rolling baseline frame time
    fps: Optional[float] = None
    process_name: Optional[str] = None
    secondary_causes: List[SpikeCause] = field(default_factory=list)
    metrics: Dict[str, object] = field(default_factory=dict)

    def format_line(self) -> str:
        """Format into a compact console/log line."""
        ts = datetime.fromtimestamp(self.timestamp).strftime("%H:%M:%S")
        proc = f" [{self.process_name}]" if self.process_name else ""
        if self.frame_time_ms is not None:
            fps_str = f" / {self.fps:.0f} FPS" if self.fps else ""
            header = f"[{ts}]{proc} Hiccup ({self.frame_time_ms:.1f}ms{fps_str})"
        else:
            header = f"[{ts}]{proc} HW Alert"
        extra = ""
        if self.secondary_causes:
            sec = ", ".join(c.value for c in self.secondary_causes)
            extra = f" | Also: {sec}"
        return f"{header} -> Cause: {self.cause.value} ({self.summary}){extra}"


@dataclass
class CollectorStatus:
    """Diagnostic status of each telemetry backend for UI/CLI visibility."""

    is_admin: bool = False
    pdh_active: bool = False
    pdh_detail: str = "Not initialized"
    gpu_backend: str = "None"
    gpu_detail: str = "No GPU detected"
    lhm_backend: str = "None"
    lhm_detail: str = "Disabled"
    fps_backend: str = "None"
    fps_detail: str = "Waiting for PresentMon or RTSS"
