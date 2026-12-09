"""Unit and UI tests for timed benchmark recording, summary statistics, and exports."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from PySide6.QtWidgets import QApplication

from perfmon.config import AppConfig
from perfmon.core.recorder import (
    MAX_RECORD_SECONDS,
    MIN_RECORD_SECONDS,
    SessionRecorder,
    compare_recordings,
    export_comparison_csv,
    list_recording_files,
    load_recording_file,
)
from perfmon.core.runtime_tools import stage_bundled_dir, stage_bundled_file
from perfmon.models import FPSSnapshot, Severity, SpikeCause, SpikeEvent, TelemetrySample
from perfmon.ui.app import PerformanceMonitorApp


def _sample(ts: float, fps: float, ft_ms: float, cpu: float, gpu: float, cpu_t: float, gpu_t: float, ram: float) -> TelemetrySample:
    return TelemetrySample(
        timestamp=ts,
        cpu_load_pct=cpu,
        cpu_clock_mhz=4500.0,
        cpu_max_clock_mhz=4700.0,
        cpu_per_core_clock_mhz=[4700.0, 4500.0, 4300.0, 4500.0],
        cpu_per_core_temp_c=[cpu_t - 1.0, cpu_t, cpu_t + 5.0, cpu_t - 2.0],
        cpu_core_labels=["Core #1", "Core #2", "Core #3", "Core #4"],
        cpu_temp_c=cpu_t,
        cpu_power_w=68.5,
        ram_used_pct=ram,
        ram_used_gb=16.0,
        ram_total_gb=32.0,
        page_reads_per_sec=1.0,
        gpu_name="RTX 4080",
        gpu_load_pct=gpu,
        gpu_clock_mhz=2600.0,
        gpu_temp_c=gpu_t,
        gpu_power_w=210.0,
        fps=FPSSnapshot(
            source="presentmon",
            process_name="Game.exe",
            fps=fps,
            fps_1pct_low=fps * 0.8,
            frame_time_ms=ft_ms,
            max_frame_time_ms=ft_ms * 1.1,
        ),
    )


class TestSessionRecorder(unittest.TestCase):
    def test_duration_clamping_and_auto_finish(self) -> None:
        rec = SessionRecorder()
        rec.start(1.0, label="TooShort")
        self.assertEqual(rec.target_duration_sec, float(MIN_RECORD_SECONDS))

        rec.start(99999.0, label="TooLong")
        self.assertEqual(rec.target_duration_sec, float(MAX_RECORD_SECONDS))

        rec.start(30.0, label="DLSS Quality")
        t0 = rec.started_at
        self.assertFalse(rec.record(_sample(t0 + 0.5, 120.0, 8.33, 40.0, 90.0, 65.0, 70.0, 60.0)))
        self.assertFalse(rec.record(_sample(t0 + 15.0, 100.0, 10.0, 50.0, 95.0, 75.0, 74.0, 64.0)))
        ev = SpikeEvent(
            timestamp=t0 + 20.0,
            cause=SpikeCause.CPU_THREAD_BOTTLENECK,
            severity=Severity.WARNING,
            summary="Core 2 at 98%",
            frame_time_ms=42.0,
            fps=55.0,
        )
        # Reaches 30s -> returns True
        self.assertTrue(rec.record(_sample(t0 + 30.0, 80.0, 12.5, 60.0, 85.0, 70.0, 72.0, 62.0), event=ev))

        summary = rec.stop()
        self.assertEqual(summary.label, "DLSS Quality")
        self.assertEqual(summary.process_name, "Game.exe")
        self.assertEqual(summary.sample_count, 3)
        self.assertAlmostEqual(summary.cpu_load_avg, 50.0, places=1)
        self.assertAlmostEqual(summary.cpu_load_max, 60.0, places=1)
        self.assertAlmostEqual(summary.cpu_temp_max_c, 75.0, places=1)
        self.assertAlmostEqual(summary.gpu_load_avg, 90.0, places=1)
        self.assertEqual(summary.spike_count, 1)
        self.assertEqual(summary.spikes_by_cause.get("CPU Single-Core Bottleneck"), 1)
        self.assertIsNotNone(summary.fps_avg)
        self.assertIsNotNone(summary.fps_1pct_low)

    def test_exports_csv_txt_json(self) -> None:
        rec = SessionRecorder()
        rec.start(60.0, label="High Preset")
        t0 = rec.started_at
        rec.record(_sample(t0 + 1.0, 110.0, 9.09, 45.0, 88.0, 66.0, 69.0, 58.0))
        rec.record(_sample(t0 + 2.0, 120.0, 8.33, 47.0, 92.0, 68.0, 71.0, 59.0))
        summary = rec.stop()

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            csv_p = summary.export_csv(base / "run.csv")
            txt_p = summary.export_txt(base / "run.txt")
            json_p = summary.export_json(base / "run.json")

            csv_txt = csv_p.read_text(encoding="utf-8")
            self.assertIn("# SUMMARY", csv_txt)
            self.assertIn("High Preset", csv_txt)
            self.assertIn("FPS Average", csv_txt)
            self.assertIn("CPU Power Avg / Max", csv_txt)
            self.assertIn("Hottest Core", csv_txt)
            self.assertIn("CPU_PowerW", csv_txt)
            self.assertIn("Core1_ClockMHz", csv_txt)
            self.assertIn("Core3_TempC", csv_txt)
            self.assertIn("ElapsedSec", csv_txt)

            self.assertIn("PerfMon Benchmark Recording Summary", txt_p.read_text(encoding="utf-8"))
            parsed = json.loads(json_p.read_text(encoding="utf-8"))
            self.assertEqual(parsed["summary"]["Config / Label"], "High Preset")
            self.assertIn("fps_avg", parsed["metrics"])
            self.assertIn("cpu_power_avg_w", parsed["metrics"])
            self.assertEqual(len(parsed["per_core"]), 4)
            self.assertEqual(parsed["per_core"][2]["label"], "Core #3")

    def test_ui_record_pill_and_autosave(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = AppConfig()
            cfg.log_dir = str(Path(tmp) / "logs")
            app = PerformanceMonitorApp(cfg, Path(tmp) / "config.json", demo_override=True)
            try:
                app.window.show()
                QApplication.processEvents()

                self.assertIn("Record", app._btn_record.text())
                app.start_recording(duration_seconds=30, label="TestCfg")
                QApplication.processEvents()
                self.assertIn("■", app._btn_record.text())

                # Simulate recording one sample then stopping early
                with app._record_lock:
                    app._recorder.record(_sample(app._recorder.started_at + 1.0, 120.0, 8.3, 35.0, 80.0, 62.0, 65.0, 55.0))
                summary = app.stop_recording()
                QApplication.processEvents()

                self.assertIsNotNone(summary)
                self.assertEqual(summary.label, "TestCfg")
                self.assertIn("Record", app._btn_record.text())

                saved = app._auto_save_recording_csv(summary)
                self.assertTrue(saved.is_file())
                self.assertEqual(saved.parent, app._recordings_dir())
                self.assertIn("recordings", app._rec_path_lbl.text().lower())

                # Build a second recording and verify Compare dialog loads both cleanly
                app.start_recording(duration_seconds=30, label="TestCfgB")
                with app._record_lock:
                    app._recorder.record(_sample(app._recorder.started_at + 1.0, 145.0, 6.9, 38.0, 84.0, 60.0, 63.0, 54.0))
                summary_b = app.stop_recording()
                self.assertIsNotNone(summary_b)
                saved_b = app._auto_save_recording_csv(summary_b)
                self.assertTrue(saved_b.is_file())

                cmp_dlg = app._build_compare_dialog(initial_a=saved, initial_b=saved_b)
                cmp_dlg.show()
                QApplication.processEvents()
                cmp_dlg.close()

                # Switch to Full view and render a sample with per-core temps/clocks & wattage
                app._switch_page("full")
                app._render_full_view(_sample(1000.0, 120.0, 8.3, 45.0, 85.0, 68.0, 72.0, 58.0))
                QApplication.processEvents()
                self.assertEqual(len(app._core_tiles), 4)
                self.assertIn("68.5 W", app._full_cpu_pwr_val.text())
                self.assertIn("210.0 W", app._full_gpu_pwr_val.text())
            finally:
                app.close()
                QApplication.processEvents()

    def test_load_and_compare_recordings_csv_and_json(self) -> None:
        # Baseline run: ~100 FPS, 1 spike, hotter GPU
        rec_a = SessionRecorder()
        rec_a.start(30.0, label="Native High")
        t0 = rec_a.started_at
        ev = SpikeEvent(
            timestamp=t0 + 2.0,
            cause=SpikeCause.GPU_BOTTLENECK,
            severity=Severity.WARNING,
            summary="GPU pegged",
            frame_time_ms=35.0,
            fps=40.0,
        )
        rec_a.record(_sample(t0 + 1.0, 100.0, 10.0, 45.0, 96.0, 72.0, 78.0, 62.0))
        rec_a.record(_sample(t0 + 2.0, 95.0, 10.5, 48.0, 98.0, 74.0, 80.0, 63.0), event=ev)
        sum_a = rec_a.stop()

        # Target run: ~130 FPS, 0 spikes, cooler GPU
        rec_b = SessionRecorder()
        rec_b.start(30.0, label="DLSS Quality")
        t1 = rec_b.started_at
        rec_b.record(_sample(t1 + 1.0, 130.0, 7.69, 46.0, 88.0, 68.0, 70.0, 58.0))
        rec_b.record(_sample(t1 + 2.0, 132.0, 7.58, 47.0, 89.0, 69.0, 71.0, 59.0))
        sum_b = rec_b.stop()

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            csv_a = sum_a.export_csv(base / "run_a.csv")
            json_b = sum_b.export_json(base / "run_b.json")

            files = list_recording_files(base)
            self.assertEqual(len(files), 2)

            loaded_a = load_recording_file(csv_a)
            loaded_b = load_recording_file(json_b)
            self.assertEqual(loaded_a.label, "Native High")
            self.assertEqual(loaded_b.label, "DLSS Quality")
            self.assertIsNotNone(loaded_a.metrics["fps_avg"])
            self.assertIsNotNone(loaded_b.metrics["fps_avg"])

            headline, rows = compare_recordings(loaded_a, loaded_b)
            self.assertIn("DLSS Quality vs Native High", headline)
            by_name = {r.metric: r for r in rows}

            self.assertEqual(by_name["FPS Average"].verdict, "better")
            self.assertTrue(by_name["FPS Average"].delta_str.startswith("+"))
            self.assertEqual(by_name["Frame Time Avg"].verdict, "better")
            self.assertTrue(by_name["Frame Time Avg"].delta_str.startswith("-"))
            self.assertEqual(by_name["GPU Temp Avg"].verdict, "better")
            self.assertEqual(by_name["Total Lag Spikes"].verdict, "better")
            self.assertEqual(by_name["Total Lag Spikes"].delta_str, "-1")

            out_cmp = export_comparison_csv(loaded_a, loaded_b, headline, rows, base / "compare_out.csv")
            self.assertTrue(out_cmp.is_file())
            txt = out_cmp.read_text(encoding="utf-8")
            self.assertIn("# COMPARISON", txt)
            self.assertIn("FPS Average", txt)

            # compare_*.csv files should be excluded from recording file list
            self.assertEqual(len(list_recording_files(base)), 2)

    def test_runtime_tools_staging_out_of_meipass(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_mei = root / "_MEI12345"
            fake_local = root / "LocalAppData"
            (fake_mei / "tools").mkdir(parents=True)
            (fake_mei / "tools" / "PresentMon.exe").write_bytes(b"PM_BINARY")
            (fake_mei / "tools" / "rtss").mkdir(parents=True)
            (fake_mei / "tools" / "rtss" / "RTSS.exe").write_bytes(b"RTSS_BIN")
            (fake_mei / "tools" / "rtss" / "RTSSHooks64.dll").write_bytes(b"DLL_BIN")

            with mock.patch.object(sys, "_MEIPASS", str(fake_mei), create=True), mock.patch.dict(
                os.environ, {"LOCALAPPDATA": str(fake_local)}
            ):
                staged_pm = stage_bundled_file("tools/PresentMon.exe")
                self.assertIsNotNone(staged_pm)
                self.assertTrue(staged_pm.is_file())
                self.assertNotIn("_MEI12345", str(staged_pm))
                self.assertEqual(staged_pm.read_bytes(), b"PM_BINARY")

                staged_rtss_dir = stage_bundled_dir("tools/rtss", sentinel_file="RTSS.exe")
                self.assertIsNotNone(staged_rtss_dir)
                self.assertNotIn("_MEI12345", str(staged_rtss_dir))
                self.assertTrue((staged_rtss_dir / "RTSS.exe").is_file())
                self.assertTrue((staged_rtss_dir / "RTSSHooks64.dll").is_file())

                # Second call reuses already-staged directory without error
                staged_again = stage_bundled_dir("tools/rtss", sentinel_file="RTSS.exe")
                self.assertEqual(staged_again, staged_rtss_dir)


if __name__ == "__main__":
    unittest.main()
