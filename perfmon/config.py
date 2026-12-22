"""Configuration dataclasses with JSON persistence."""

from __future__ import annotations

import json
import math
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import List, Optional

from .core.io_utils import atomic_write_text, log_warning


@dataclass
class PollingConfig:
    """Split polling cadence for fast vs. slow hardware metrics."""

    fast_interval_ms: int = 250       # CPU/GPU load, clocks, page faults, FPS (250-500 ms)
    slow_interval_ms: int = 1000      # Temps, total RAM, GPU power (1000-2000 ms)
    ring_buffer_seconds: int = 20     # Rolling ring buffer duration (10-30 s)


@dataclass
class DetectionThresholds:
    """Thresholds for the four heuristic lag-spike bottleneck detectors."""

    # Frame-time spike trigger
    frame_time_spike_multiplier: float = 2.5   # >2.5x rolling avg frame time
    frame_time_abs_min_ms: float = 35.0        # Absolute floor to flag a hiccup (ms)
    spike_cooldown_sec: float = 1.5            # Cooldown per cause to prevent log flooding
    hw_only_alert_cooldown_sec: float = 8.0    # Cooldown for non-FPS hardware alerts

    # 1. Thermal Throttling (Clock Drop + High Temp)
    cpu_thermal_temp_c: float = 85.0
    cpu_clock_drop_pct: float = 12.0           # >=12% below 10s rolling avg while loaded
    cpu_thermal_min_load_pct: float = 45.0
    gpu_thermal_temp_c: float = 83.0
    gpu_clock_drop_pct: float = 10.0           # >=10% below 10s rolling avg while loaded
    gpu_thermal_min_load_pct: float = 55.0

    # 2. CPU Thread Bottleneck (Single-Core Saturation)
    cpu_single_core_pct: float = 95.0          # >=1 logical core >= 95%

    # 3. RAM / Pagefile Thrashing
    ram_high_pct: float = 90.0                 # Physical RAM >= 90%
    page_reads_spike_per_sec: float = 50.0     # Hard page reads/sec spike floor
    page_reads_multiplier: float = 3.0         # Or >3x rolling baseline when RAM is high

    # 4. GPU Bottleneck vs. GPU Starvation (Shader/Asset/CPU Stutter)
    gpu_bottleneck_pct: float = 98.0           # Pinned 98-100% GPU load
    gpu_starvation_prev_avg_pct: float = 70.0  # GPU was busy before the spike
    gpu_starvation_drop_pct: float = 28.0      # Sudden load drop >= 28 percentage points


@dataclass
class ExternalSourcesConfig:
    """Paths and preferences for optional external telemetry tools."""

    presentmon_path: Optional[str] = None      # Auto-discovered if None
    lhm_dll_path: Optional[str] = None         # Auto-discovered if None
    lhm_http_url: str = "http://localhost:8085/data.json"
    fps_source: str = "auto"                   # "auto" | "presentmon" | "rtss" | "none"
    target_process: Optional[str] = None       # Optional game exe name (e.g. "Cyberpunk2077.exe")
    cpu_clock_mode: str = "max"                # "max" (highest core) | "avg" (all-core average)
    ignored_apps: List[str] = field(default_factory=list)  # Extra exe names ignored during auto FPS tracking


@dataclass
class OverlayConfig:
    """Settings for the optional, customizable, fixed-width in-game overlay."""

    enabled: bool = False                      # Optional: off until enabled by user
    fullscreen_rtss: bool = False              # Render via RTSS OSD for Exclusive Fullscreen games; starts/stops RTSS on demand
    layout: str = "corner"                     # "corner" (compact rows) | "bar" (slim single strip)
    opacity: float = 0.86                      # Background opacity 0.00 .. 1.00 (text stays 100% opaque)
    show_background: bool = True               # One-click toggle to hide background & show data only
    click_through: bool = False                # Let mouse clicks pass straight through to the game
    x: int = 16
    y: int = 16

    # Customizable overlay metrics (toggle any on/off — overlay resizes cleanly to fit)
    show_fps: bool = True                      # Current FPS
    show_fps_avg: bool = False                 # Rolling average FPS
    show_fps_1pct: bool = True                 # 1% low FPS
    show_frame_time: bool = False              # Frame time (ms)
    show_cpu_load: bool = True                 # CPU usage %
    show_cpu_clock: bool = False               # CPU clock (GHz)
    show_cpu_temp: bool = True                 # CPU temp (°C)
    show_cpu_power: bool = False               # CPU wattage (W)
    show_gpu_load: bool = True                 # GPU usage %
    show_gpu_clock: bool = False               # GPU clock (MHz)
    show_gpu_temp: bool = True                 # GPU temp (°C)
    show_gpu_power: bool = False               # GPU wattage (W)
    show_ram: bool = True                      # RAM usage %
    show_spikes: bool = False                  # Lag-spike alert indicator/strip


@dataclass
class RecordingConfig:
    """Default timed recording parameters and global start/stop hotkey."""

    hotkey: str = "Ctrl+Alt+F10"              # Global hotkey to toggle recording ("" or "Off" to disable)
    default_duration_sec: int = 60             # Default recording duration (5..3600s) used by hotkey & dialog
    default_label: str = ""                    # Optional default config/run label applied on hotkey start
    popup_on_hotkey_stop: bool = False         # Show summary dialog on hotkey stop (False avoids stealing game focus)
    audio_alerts: bool = False                 # Play start/stop beep cues for hotkey recordings (off by default)


@dataclass
class UIConfig:
    """Base desktop application window settings (not always-on-top)."""

    window_width: int = 780
    window_height: int = 580
    window_x: int = 120
    window_y: int = 90
    run_mode: str = "live"                     # "live" | "demo"
    show_graph: bool = True                    # Show/hide the 20s live telemetry chart on Overview
    theme: str = "light"                       # "light" (default) | "dark" (Cozy Dark)


@dataclass
class AppConfig:
    """Top-level application configuration."""

    polling: PollingConfig = field(default_factory=PollingConfig)
    thresholds: DetectionThresholds = field(default_factory=DetectionThresholds)
    sources: ExternalSourcesConfig = field(default_factory=ExternalSourcesConfig)
    overlay: OverlayConfig = field(default_factory=OverlayConfig)
    recording: RecordingConfig = field(default_factory=RecordingConfig)
    ui: UIConfig = field(default_factory=UIConfig)
    log_dir: str = "logs"
    enable_hw_only_alerts: bool = True

    @classmethod
    def load(cls, path: Path) -> "AppConfig":
        if not path.exists():
            return cls()
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            log_warning("AppConfig.load", f"Failed to parse {path}: {exc}")
            return cls()

        if not isinstance(raw, dict):
            log_warning("AppConfig.load", f"Expected JSON object in {path}, got {type(raw).__name__}")
            return cls()

        def _coerce_value(default_val, incoming):
            if default_val is None:
                return incoming if (incoming is None or isinstance(incoming, str)) else None
            if isinstance(default_val, bool):
                return incoming if isinstance(incoming, bool) else default_val
            if isinstance(default_val, int):
                if isinstance(incoming, bool):
                    return default_val
                if isinstance(incoming, (int, float)) and math.isfinite(incoming):
                    return int(incoming)
                return default_val
            if isinstance(default_val, float):
                if isinstance(incoming, bool):
                    return default_val
                if isinstance(incoming, (int, float)) and math.isfinite(incoming):
                    return float(incoming)
                return default_val
            if isinstance(default_val, str):
                return incoming if isinstance(incoming, str) else default_val
            if isinstance(default_val, list):
                if isinstance(incoming, list):
                    return [str(x).strip() for x in incoming if isinstance(x, str) and str(x).strip()]
                return list(default_val)
            return default_val

        def _merge(dc_cls, section_name: str):
            defaults = dc_cls()
            data = raw.get(section_name, {})
            if not isinstance(data, dict):
                return defaults
            valid = {}
            for k in dc_cls.__dataclass_fields__:
                if k in data:
                    valid[k] = _coerce_value(getattr(defaults, k), data[k])
            try:
                return dc_cls(**valid)
            except (TypeError, ValueError) as exc:
                log_warning("AppConfig.load", f"Invalid section '{section_name}': {exc}")
                return defaults

        polling = _merge(PollingConfig, "polling")
        polling.fast_interval_ms = max(100, min(2000, polling.fast_interval_ms))
        polling.slow_interval_ms = max(polling.fast_interval_ms, max(500, min(10000, polling.slow_interval_ms)))
        polling.ring_buffer_seconds = max(5, min(60, polling.ring_buffer_seconds))

        thresholds = _merge(DetectionThresholds, "thresholds")
        thresholds.frame_time_spike_multiplier = max(1.1, thresholds.frame_time_spike_multiplier)
        thresholds.frame_time_abs_min_ms = max(5.0, thresholds.frame_time_abs_min_ms)
        thresholds.spike_cooldown_sec = max(0.1, thresholds.spike_cooldown_sec)
        thresholds.hw_only_alert_cooldown_sec = max(0.5, thresholds.hw_only_alert_cooldown_sec)
        thresholds.cpu_thermal_temp_c = max(40.0, min(125.0, thresholds.cpu_thermal_temp_c))
        thresholds.cpu_clock_drop_pct = max(1.0, min(95.0, thresholds.cpu_clock_drop_pct))
        thresholds.cpu_thermal_min_load_pct = max(0.0, min(100.0, thresholds.cpu_thermal_min_load_pct))
        thresholds.gpu_thermal_temp_c = max(40.0, min(125.0, thresholds.gpu_thermal_temp_c))
        thresholds.gpu_clock_drop_pct = max(1.0, min(95.0, thresholds.gpu_clock_drop_pct))
        thresholds.gpu_thermal_min_load_pct = max(0.0, min(100.0, thresholds.gpu_thermal_min_load_pct))
        thresholds.cpu_single_core_pct = max(10.0, min(100.0, thresholds.cpu_single_core_pct))
        thresholds.ram_high_pct = max(10.0, min(100.0, thresholds.ram_high_pct))
        thresholds.page_reads_spike_per_sec = max(0.0, thresholds.page_reads_spike_per_sec)
        thresholds.page_reads_multiplier = max(1.1, thresholds.page_reads_multiplier)
        thresholds.gpu_bottleneck_pct = max(50.0, min(100.0, thresholds.gpu_bottleneck_pct))
        thresholds.gpu_starvation_prev_avg_pct = max(10.0, min(100.0, thresholds.gpu_starvation_prev_avg_pct))
        thresholds.gpu_starvation_drop_pct = max(5.0, min(100.0, thresholds.gpu_starvation_drop_pct))

        overlay = _merge(OverlayConfig, "overlay")
        overlay.opacity = max(0.0, min(1.0, overlay.opacity))
        if overlay.layout not in ("corner", "bar"):
            overlay.layout = "corner"

        recording = _merge(RecordingConfig, "recording")
        recording.default_duration_sec = max(5, min(3600, recording.default_duration_sec))

        sources = _merge(ExternalSourcesConfig, "sources")
        if sources.fps_source not in ("auto", "presentmon", "rtss", "none"):
            sources.fps_source = "auto"
        if sources.cpu_clock_mode not in ("max", "avg"):
            sources.cpu_clock_mode = "max"

        ui = _merge(UIConfig, "ui")
        ui.window_width = max(700, ui.window_width)
        ui.window_height = max(520, ui.window_height)
        if ui.run_mode not in ("live", "demo"):
            ui.run_mode = "live"
        if ui.theme not in ("light", "dark"):
            ui.theme = "light"

        raw_log_dir = raw.get("log_dir", "logs")
        log_dir = raw_log_dir if isinstance(raw_log_dir, str) and raw_log_dir.strip() else "logs"
        raw_hw = raw.get("enable_hw_only_alerts", True)
        hw_alerts = raw_hw if isinstance(raw_hw, bool) else True

        return cls(
            polling=polling,
            thresholds=thresholds,
            sources=sources,
            overlay=overlay,
            recording=recording,
            ui=ui,
            log_dir=log_dir,
            enable_hw_only_alerts=hw_alerts,
        )

    def save(self, path: Path) -> None:
        atomic_write_text(path, json.dumps(asdict(self), indent=2), encoding="utf-8")
