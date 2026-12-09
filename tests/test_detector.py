"""Unit tests for rolling ring buffer and all four lag-spike heuristic classifiers."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from perfmon.config import DetectionThresholds
from perfmon.core.buffer import TelemetryRingBuffer
from perfmon.core.detector import LagSpikeDetector
from perfmon.core.logger import SpikeLogger
from perfmon.models import FPSSnapshot, SpikeCause, TelemetrySample


def _make_healthy_sample(ts: float, **overrides) -> TelemetrySample:
    defaults = dict(
        timestamp=ts,
        cpu_load_pct=42.0,
        cpu_per_core_pct=[40.0, 45.0, 44.0, 39.0, 41.0, 43.0, 42.0, 42.0],
        cpu_max_core_pct=45.0,
        cpu_max_core_idx=1,
        cpu_clock_mhz=4800.0,
        cpu_temp_c=68.0,
        ram_used_pct=62.0,
        ram_used_gb=19.8,
        ram_total_gb=32.0,
        page_reads_per_sec=2.0,
        gpu_name="RTX 4080",
        gpu_load_pct=86.0,
        gpu_clock_mhz=2600.0,
        gpu_temp_c=70.0,
        gpu_thermal_throttle_flag=False,
        fps=FPSSnapshot(
            source="presentmon",
            process_name="Game.exe",
            process_id=1234,
            fps=120.0,
            fps_1pct_low=98.0,
            frame_time_ms=8.3,
            max_frame_time_ms=9.5,
            sample_count=30,
        ),
    )
    defaults.update(overrides)
    return TelemetrySample(**defaults)


def _prime_buffer(buf: TelemetryRingBuffer, count: int = 20, start_ts: float = 1000.0) -> float:
    ts = start_ts
    for _ in range(count):
        buf.append(_make_healthy_sample(ts))
        ts += 0.25
    return ts


class TestLagSpikeDetector(unittest.TestCase):
    def setUp(self) -> None:
        self.thresholds = DetectionThresholds()
        self.buf = TelemetryRingBuffer(max_seconds=20.0, fast_interval_ms=250)
        self.detector = LagSpikeDetector(self.thresholds)

    def test_no_spike_on_smooth_gameplay(self) -> None:
        ts = _prime_buffer(self.buf)
        sample = _make_healthy_sample(ts)
        self.buf.append(sample)
        self.assertIsNone(self.detector.analyze(self.buf, sample))

    def test_1_cpu_thermal_throttling(self) -> None:
        ts = _prime_buffer(self.buf)
        spike = _make_healthy_sample(
            ts,
            cpu_load_pct=78.0,
            cpu_temp_c=92.5,
            cpu_clock_mhz=3600.0,  # -25% vs 4800 MHz baseline
            fps=FPSSnapshot(source="presentmon", process_name="Game.exe", fps=45.0, frame_time_ms=22.0, max_frame_time_ms=52.0),
        )
        self.buf.append(spike)
        ev = self.detector.analyze(self.buf, spike)
        self.assertIsNotNone(ev)
        self.assertEqual(ev.cause, SpikeCause.THERMAL_THROTTLE_CPU)
        self.assertIn("92.5", ev.summary)

    def test_1b_gpu_thermal_throttling(self) -> None:
        ts = _prime_buffer(self.buf)
        spike = _make_healthy_sample(
            ts,
            gpu_load_pct=94.0,
            gpu_temp_c=86.0,
            gpu_clock_mhz=2100.0,  # -19% vs 2600 MHz baseline
            fps=FPSSnapshot(source="presentmon", process_name="Game.exe", fps=50.0, frame_time_ms=20.0, max_frame_time_ms=48.0),
        )
        self.buf.append(spike)
        ev = self.detector.analyze(self.buf, spike)
        self.assertIsNotNone(ev)
        self.assertEqual(ev.cause, SpikeCause.THERMAL_THROTTLE_GPU)

    def test_2_cpu_single_core_bottleneck(self) -> None:
        ts = _prime_buffer(self.buf)
        cores = [32.0, 28.0, 99.1, 35.0, 29.0, 31.0, 30.0, 27.0]
        spike = _make_healthy_sample(
            ts,
            cpu_load_pct=38.9,  # Overall CPU looks low (<40%)!
            cpu_per_core_pct=cores,
            cpu_max_core_pct=99.1,
            cpu_max_core_idx=2,
            fps=FPSSnapshot(source="presentmon", process_name="Game.exe", fps=60.0, frame_time_ms=16.7, max_frame_time_ms=44.5),
        )
        self.buf.append(spike)
        ev = self.detector.analyze(self.buf, spike)
        self.assertIsNotNone(ev)
        self.assertEqual(ev.cause, SpikeCause.CPU_THREAD_BOTTLENECK)
        self.assertIn("Core 2", ev.summary)

    def test_3_ram_pagefile_thrashing(self) -> None:
        ts = _prime_buffer(self.buf)
        spike = _make_healthy_sample(
            ts,
            ram_used_pct=94.2,
            page_reads_per_sec=240.0,
            fps=FPSSnapshot(source="presentmon", process_name="Game.exe", fps=38.0, frame_time_ms=26.3, max_frame_time_ms=61.0),
        )
        self.buf.append(spike)
        ev = self.detector.analyze(self.buf, spike)
        self.assertIsNotNone(ev)
        self.assertEqual(ev.cause, SpikeCause.RAM_PAGEFILE_THRASHING)
        self.assertIn("94.2%", ev.summary)

    def test_4a_gpu_starvation_stutter(self) -> None:
        ts = _prime_buffer(self.buf)
        spike = _make_healthy_sample(
            ts,
            gpu_load_pct=29.0,  # Sudden drop from 86% -> 29%
            fps=FPSSnapshot(source="presentmon", process_name="Game.exe", fps=42.0, frame_time_ms=23.8, max_frame_time_ms=54.0),
        )
        self.buf.append(spike)
        ev = self.detector.analyze(self.buf, spike)
        self.assertIsNotNone(ev)
        self.assertEqual(ev.cause, SpikeCause.GPU_STARVATION_STUTTER)

    def test_4b_gpu_sustained_bottleneck(self) -> None:
        ts = _prime_buffer(self.buf)
        spike = _make_healthy_sample(
            ts,
            gpu_load_pct=99.5,
            fps=FPSSnapshot(source="presentmon", process_name="Game.exe", fps=48.0, frame_time_ms=20.8, max_frame_time_ms=41.0),
        )
        self.buf.append(spike)
        ev = self.detector.analyze(self.buf, spike)
        self.assertIsNotNone(ev)
        self.assertEqual(ev.cause, SpikeCause.GPU_BOTTLENECK)

    def test_cooldown_prevents_flood(self) -> None:
        ts = _prime_buffer(self.buf)
        s1 = _make_healthy_sample(
            ts,
            ram_used_pct=95.0,
            page_reads_per_sec=300.0,
            fps=FPSSnapshot(source="presentmon", process_name="Game.exe", fps=30.0, frame_time_ms=33.0, max_frame_time_ms=60.0),
        )
        self.buf.append(s1)
        self.assertIsNotNone(self.detector.analyze(self.buf, s1))

        # 250ms later: inside 1.5s cooldown -> suppressed
        s2 = _make_healthy_sample(
            ts + 0.25,
            ram_used_pct=95.0,
            page_reads_per_sec=300.0,
            fps=FPSSnapshot(source="presentmon", process_name="Game.exe", fps=30.0, frame_time_ms=33.0, max_frame_time_ms=60.0),
        )
        self.buf.append(s2)
        self.assertIsNone(self.detector.analyze(self.buf, s2))

    def test_logger_jsonl_and_csv_export(self) -> None:
        ts = _prime_buffer(self.buf)
        spike = _make_healthy_sample(
            ts,
            ram_used_pct=94.0,
            page_reads_per_sec=210.0,
            fps=FPSSnapshot(source="presentmon", process_name="Game.exe", fps=40.0, frame_time_ms=25.0, max_frame_time_ms=54.2),
        )
        self.buf.append(spike)
        ev = self.detector.analyze(self.buf, spike)
        self.assertIsNotNone(ev)

        with tempfile.TemporaryDirectory() as tmp:
            logger = SpikeLogger(tmp)
            logger.log(ev)
            self.assertTrue(logger.current_log_path.is_file())
            csv_path = SpikeLogger.export_csv(logger.events, Path(tmp) / "report.csv")
            content = csv_path.read_text(encoding="utf-8")
            self.assertIn("RAM / Pagefile Thrashing", content)
            self.assertIn("54.20", content)


if __name__ == "__main__":
    unittest.main()
