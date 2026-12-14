"""Unit and UI tests for CPU/GPU stress testing, scoring, runner window, and leaderboard."""

from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path

from PySide6.QtWidgets import QApplication

from perfmon.config import AppConfig
from perfmon.core.recorder import RecordedSample, RecordingSummary
from perfmon.core.stress import (
    CPUStressEngine,
    StressLeaderboardStore,
    StressTestConfig,
    build_stress_result,
    compute_clock_stability,
    compute_gpu_score,
)
from perfmon.ui.app import PerformanceMonitorApp


class TestStressEngineAndLeaderboard(unittest.TestCase):
    def test_cpu_engine_single_and_multi_core_and_fast_stop(self) -> None:
        single = CPUStressEngine(single_core=True)
        self.assertEqual(single.thread_count, 1)
        single.start()
        time.sleep(0.15)
        t_stop = time.monotonic()
        single.stop()
        self.assertLess(time.monotonic() - t_stop, 0.5)
        self.assertGreater(single.total_units(), 0)
        self.assertGreater(single.current_score(), 0)

        multi = CPUStressEngine(single_core=False, thread_count=2)
        self.assertEqual(multi.thread_count, 2)
        multi.start()
        time.sleep(0.15)
        multi.stop()
        self.assertGreater(multi.total_units(), 0)

    def test_gpu_score_and_clock_stability_and_store(self) -> None:
        g_score_720, g_fps = compute_gpu_score(600, 10.0, gpu_enabled=True, gpu_resolution="720p")
        g_score_1080, _ = compute_gpu_score(600, 10.0, gpu_enabled=True, gpu_resolution="1080p")
        g_score_1440, _ = compute_gpu_score(600, 10.0, gpu_enabled=True, gpu_resolution="1440p")
        self.assertEqual(g_fps, 60.0)
        self.assertEqual(g_score_720, 6000)
        self.assertEqual(g_score_1080, 13500)
        self.assertEqual(g_score_1440, 24000)
        self.assertEqual(compute_gpu_score(600, 10.0, gpu_enabled=False), (0, None))

        # Simulated clock drop from 5000 MHz -> 4000 MHz = 80% stability
        samples = [
            RecordedSample(
                timestamp=1000.0 + i,
                elapsed_sec=float(i),
                process_name=None,
                fps=None,
                fps_1pct_low=None,
                frame_time_ms=None,
                max_frame_time_ms=None,
                cpu_load_pct=100.0,
                cpu_clock_mhz=5000.0 if i < 5 else 4000.0,
                cpu_temp_c=80.0,
            )
            for i in range(10)
        ]
        summary = RecordingSummary(
            label="ThrottleCheck",
            started_at=1000.0,
            ended_at=1010.0,
            target_duration_sec=10.0,
            actual_duration_sec=10.0,
            sample_count=10,
            cpu_clock_avg_mhz=4500.0,
            cpu_temp_avg_c=80.0,
            cpu_temp_max_c=86.0,
            cpu_power_avg_w=65.0,
            samples=samples,
        )
        self.assertEqual(compute_clock_stability(summary), 80.0)

        with tempfile.TemporaryDirectory() as tmp:
            store = StressLeaderboardStore(Path(tmp) / "stress_results.json")
            eng = CPUStressEngine(single_core=True)
            eng._counts = [100]

            r1 = build_stress_result(
                StressTestConfig(name="Stock", duration_sec=300, single_core=True, enable_gpu=False),
                eng,
                gpu_frames=0,
                elapsed_sec=1.0,
                completed=True,
                summary=summary,
            )
            eng._counts = [140]
            r2 = build_stress_result(
                StressTestConfig(name="Boost +200", duration_sec=300, single_core=True, enable_gpu=False),
                eng,
                gpu_frames=0,
                elapsed_sec=1.0,
                completed=True,
                summary=summary,
            )
            store.add(r1)
            store.add(r2)

            ranked = store.ranked("single")
            self.assertEqual(len(ranked), 2)
            self.assertEqual(ranked[0].name, "Boost +200")
            self.assertGreater(ranked[0].total_score, ranked[1].total_score)

            store.rename(r1.id, "Stock Baseline")
            self.assertEqual(store.ranked("all")[1].name, "Stock Baseline")

            store.delete(r2.id)
            self.assertEqual(len(store.ranked("all")), 1)

    def test_ui_stress_tab_runner_stop_and_leaderboard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = AppConfig()
            cfg.log_dir = str(Path(tmp) / "logs")
            app = PerformanceMonitorApp(cfg, Path(tmp) / "config.json", demo_override=True)
            try:
                app.window.show()
                app._switch_page("stress")
                QApplication.processEvents()

                # Launch a CPU-only Single-Core stress test in its dedicated window
                scfg = StressTestConfig(name="Quick 1-Core", duration_sec=60, single_core=True, enable_gpu=False)
                runner = app.launch_stress_test(scfg)
                self.assertTrue(runner.isVisible())

                # Let telemetry & CPU worker tick briefly
                t_end = time.monotonic() + 0.45
                while time.monotonic() < t_end:
                    QApplication.processEvents()
                    time.sleep(0.02)

                # Stop early via Stop button handler
                runner.stop_early()
                QApplication.processEvents()

                self.assertIsNotNone(runner.result)
                self.assertFalse(runner.result.completed)
                self.assertGreater(runner.result.cpu_score, 0)
                self.assertEqual(runner.result.gpu_score, 0)
                self.assertTrue(runner.result.single_core)

                # Save to leaderboard and verify UI refresh
                app._stress_store.add(runner.result)
                app._refresh_stress_leaderboard()
                QApplication.processEvents()
                self.assertEqual(len(app._stress_store.ranked("single")), 1)

                # Close completion dialog if open
                if getattr(app, "_active_stress_result_dlg", None) is not None:
                    app._active_stress_result_dlg.close()

                # Verify GPU-enabled runner window opens, animates live & stops cleanly
                gcfg = StressTestConfig(name="GPU Smoke", duration_sec=30, single_core=True, enable_gpu=True, gpu_resolution="720p")
                grunner = app.launch_stress_test(gcfg)
                t_gl = time.monotonic() + 0.15
                while time.monotonic() < t_gl:
                    QApplication.processEvents()
                    time.sleep(0.01)
                self.assertIsNotNone(grunner._gl_widget)
                self.assertIsNone(grunner._gl_widget.gl_error)
                img1 = grunner._gl_widget.grabFramebuffer().copy()
                center_px = img1.pixelColor(img1.width() // 2, img1.height() // 2)
                self.assertGreater(center_px.red() + center_px.green() + center_px.blue(), 0)
                t_gl2 = time.monotonic() + 0.35
                while time.monotonic() < t_gl2:
                    QApplication.processEvents()
                    time.sleep(0.01)
                img2 = grunner._gl_widget.grabFramebuffer().copy()
                changed = sum(
                    1
                    for x in range(20, max(21, img1.width() - 20), 16)
                    for y in range(20, max(21, img1.height() - 20), 16)
                    if img1.pixelColor(x, y) != img2.pixelColor(x, y)
                )
                self.assertGreater(changed, 0)
                grunner.stop_early()
                QApplication.processEvents()
                self.assertIsNotNone(grunner.result)
                self.assertGreater(grunner.result.gpu_score, 0)
                if getattr(app, "_active_stress_result_dlg", None) is not None:
                    app._active_stress_result_dlg.close()
            finally:
                app.close()
                QApplication.processEvents()


if __name__ == "__main__":
    unittest.main()
