"""Entrypoint for PerfMon — Lightweight Performance Monitor & Lag-Spike Detector.

Just launch with `python main.py` (or double-click `run.bat`).
All run modes (Live / Demo), the optional in-game overlay, capture sources, and
detection thresholds are configurable directly inside the app GUI.
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path
from typing import Optional

from perfmon.collectors.manager import TelemetryCollectorManager
from perfmon.config import AppConfig
from perfmon.core.buffer import TelemetryRingBuffer
from perfmon.core.detector import LagSpikeDetector
from perfmon.core.logger import SpikeLogger


def run_headless(
    config: AppConfig,
    demo_mode: bool = False,
    max_samples: Optional[int] = None,
    quiet_telemetry: bool = False,
) -> int:
    """Optional headless console collector + lag-spike classifier."""
    manager = TelemetryCollectorManager(config, demo_mode=demo_mode)
    ring = TelemetryRingBuffer(
        max_seconds=config.polling.ring_buffer_seconds,
        fast_interval_ms=config.polling.fast_interval_ms,
    )
    detector = LagSpikeDetector(
        thresholds=config.thresholds,
        enable_hw_only_alerts=config.enable_hw_only_alerts,
    )
    logger = SpikeLogger(config.log_dir)

    st = manager.status
    print("=== PerfMon Headless Lag-Spike Monitor ===")
    print(f"  Privileges : {'Administrator' if st.is_admin else 'Standard User'}")
    print(f"  PDH        : {st.pdh_detail}")
    print(f"  GPU        : {st.gpu_detail}")
    print(f"  LHM        : {st.lhm_detail}")
    print(f"  FPS Source : {st.fps_detail}")
    print(f"  Spike Log  : {logger.current_log_path}")
    print("  Press Ctrl+C to stop.\n")

    interval_sec = max(0.1, config.polling.fast_interval_ms / 1000.0)
    count = 0
    spike_count = 0

    try:
        while max_samples is None or count < max_samples:
            t0 = time.monotonic()
            sample = manager.poll()
            ring.append(sample)
            event = detector.analyze(ring, sample)
            count += 1

            if not quiet_telemetry and (count == 1 or count % 4 == 0):
                fps_s = (
                    f"{sample.fps.fps:5.1f} FPS (1%:{sample.fps.fps_1pct_low or 0:4.0f} FT:{sample.fps.max_frame_time_ms or sample.fps.frame_time_ms or 0:5.1f}ms)"
                    if sample.fps.fps is not None
                    else "FPS: --"
                )
                cpu_t = f"{sample.cpu_temp_c:.0f}C" if sample.cpu_temp_c is not None else "N/A"
                cpu_c = f"{sample.cpu_clock_mhz:.0f}MHz" if sample.cpu_clock_mhz else "--"
                gpu_s = (
                    f"GPU {sample.gpu_load_pct:4.0f}% {sample.gpu_temp_c or 0:2.0f}C {sample.gpu_clock_mhz or 0:4.0f}MHz"
                    if sample.gpu_load_pct is not None
                    else "GPU N/A"
                )
                print(
                    f"[STAT] {fps_s} | CPU {sample.cpu_load_pct:4.1f}% (C{sample.cpu_max_core_idx}:{sample.cpu_max_core_pct:4.0f}% {cpu_c} {cpu_t}) "
                    f"| {gpu_s} | RAM {sample.ram_used_pct:4.1f}% PR:{sample.page_reads_per_sec:4.0f}/s"
                )

            if event is not None:
                spike_count += 1
                logger.log(event)
                print(f">>> {event.format_line()}")

            elapsed = time.monotonic() - t0
            sleep_for = max(0.0, interval_sec - elapsed)
            if sleep_for > 0 and (max_samples is None or count < max_samples):
                time.sleep(sleep_for)
    except KeyboardInterrupt:
        pass
    finally:
        manager.close()
        print(f"\nStopped after {count} samples ({spike_count} classified spikes/alerts).")

    return 0


def _default_data_dir() -> Path:
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA")
        if base:
            return Path(base) / "PerfMon"
        return Path.home() / "AppData" / "Local" / "PerfMon"
    return Path.home() / ".config" / "perfmon"


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Lightweight Windows Performance Monitor with Lag-Spike & Bottleneck Detection"
    )
    parser.add_argument("--config", type=Path, default=_default_data_dir() / "config.json", help="Path to JSON config file")
    parser.add_argument("--headless", action="store_true", help="Run in CLI/console mode without GUI")
    parser.add_argument("--overlay", action="store_true", help="Start with the optional in-game overlay enabled")
    parser.add_argument("--demo", action="store_true", help="Start in Demo Simulation mode")
    parser.add_argument("--process", type=str, default=None, help="Lock FPS tracking to a specific executable")
    parser.add_argument("--fps-source", choices=["auto", "presentmon", "rtss", "none"], default=None, help="Override FPS source")
    parser.add_argument("--presentmon", type=str, default=None, help="Path to PresentMon.exe")
    parser.add_argument("--lhm-dll", type=str, default=None, help="Path to LibreHardwareMonitorLib.dll")
    parser.add_argument("--interval-ms", type=int, default=None, help="Fast polling interval in ms")
    parser.add_argument("--max-samples", "-n", type=int, default=None, help="Stop after N samples (headless mode)")
    parser.add_argument("--spikes-only", action="store_true", help="In headless mode, only print classified spike alerts")
    return parser.parse_args(argv)


def main(argv: Optional[list[str]] = None) -> int:
    args = parse_args(argv)
    config = AppConfig.load(args.config)

    # Keep relative log_dir inside %LOCALAPPDATA%\PerfMon so the exe folder stays clean
    if not Path(config.log_dir).is_absolute():
        config.log_dir = str(_default_data_dir() / config.log_dir)

    if args.process:
        config.sources.target_process = args.process
    if args.fps_source:
        config.sources.fps_source = args.fps_source
    if args.presentmon:
        config.sources.presentmon_path = args.presentmon
    if args.lhm_dll:
        config.sources.lhm_dll_path = args.lhm_dll
    if args.interval_ms is not None:
        config.polling.fast_interval_ms = max(100, min(2000, args.interval_ms))

    if args.headless:
        return run_headless(
            config=config,
            demo_mode=args.demo or (config.ui.run_mode == "demo"),
            max_samples=args.max_samples,
            quiet_telemetry=args.spikes_only,
        )

    from perfmon.ui.dpi import enable_dpi_awareness
    from perfmon.ui.app import PerformanceMonitorApp

    enable_dpi_awareness()
    app = PerformanceMonitorApp(
        config=config,
        config_path=args.config,
        demo_override=True if args.demo else None,
        overlay_override=True if args.overlay else None,
    )
    app.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
