"""Tests for PySide6 Base App vs. Optional Overlay separation, customizable items, fixed-width stability, and Cozy theme."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from PySide6.QtCore import Qt, QThread
from PySide6.QtWidgets import QApplication

from perfmon.config import AppConfig
from perfmon.models import FPSSnapshot, Severity, SpikeCause, SpikeEvent, TelemetrySample
from perfmon.ui.app import PerformanceMonitorApp


def _sample_tiny() -> TelemetrySample:
    return TelemetrySample(
        timestamp=1000.0,
        cpu_load_pct=3.0,
        cpu_per_core_pct=[2.0, 4.0, 1.0, 3.0],
        cpu_max_core_pct=4.0,
        cpu_max_core_idx=1,
        cpu_clock_mhz=800.0,
        cpu_temp_c=38.0,
        ram_used_pct=12.4,
        ram_used_gb=3.9,
        ram_total_gb=32.0,
        page_reads_per_sec=0.0,
        gpu_load_pct=2.0,
        gpu_clock_mhz=210.0,
        gpu_temp_c=34.0,
        fps=FPSSnapshot(
            source="demo",
            process_name="a.exe",
            fps=9.0,
            fps_avg=11.0,
            fps_1pct_low=8.0,
            frame_time_ms=1.1,
            max_frame_time_ms=1.2,
        ),
    )


def _sample_huge() -> TelemetrySample:
    return TelemetrySample(
        timestamp=1001.0,
        cpu_load_pct=100.0,
        cpu_per_core_pct=[100.0] * 16,
        cpu_max_core_pct=100.0,
        cpu_max_core_idx=15,
        cpu_clock_mhz=5950.0,
        cpu_temp_c=99.0,
        ram_used_pct=99.8,
        ram_used_gb=127.6,
        ram_total_gb=128.0,
        page_reads_per_sec=9850.0,
        gpu_load_pct=100.0,
        gpu_clock_mhz=3150.0,
        gpu_temp_c=94.0,
        fps=FPSSnapshot(
            source="demo",
            process_name="VeryLongGameExecutableName.exe",
            fps=999.0,
            fps_avg=842.0,
            fps_1pct_low=480.0,
            frame_time_ms=125.4,
            max_frame_time_ms=245.8,
        ),
    )


class TestBaseAppAndOverlay(unittest.TestCase):
    def test_base_app_not_topmost_and_overlay_customizable_and_fixed_width(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            cfg = AppConfig()
            cfg.log_dir = str(Path(tmp) / "logs")
            app = PerformanceMonitorApp(cfg, cfg_path, demo_override=True)
            try:
                app.window.show()
                QApplication.processEvents()

                # 1. Base App must NOT be always-on-top, per-core bar chart is removed,
                # and TelemetryWorker runs as a LowPriority QThread
                self.assertFalse(bool(app.window.windowFlags() & Qt.WindowType.WindowStaysOnTopHint))
                self.assertFalse(hasattr(app, "_cores_canvas"))
                self.assertIsInstance(app._worker, QThread)
                self.assertTrue(app._worker.isRunning())
                self.assertEqual(app._worker.priority(), QThread.Priority.LowPriority)

                # Test switching between Overview and Settings pages
                app._switch_page("settings")
                QApplication.processEvents()
                app._switch_page("overview")
                QApplication.processEvents()

                # 2. Optional overlay starts OFF by default
                self.assertFalse(app.overlay.is_visible)

                # 3. Enable overlay via in-app toolbar toggle
                app._toggle_overlay_button()
                QApplication.processEvents()
                self.assertTrue(app.overlay.is_visible)
                self.assertTrue(bool(app.overlay._win.windowFlags() & Qt.WindowType.WindowStaysOnTopHint))

                # 4. Corner overlay stays strictly fixed-width across tiny -> huge values & spike alerts
                app._ov_chips["show_fps_avg"].setCheckedSilent(True)
                app._ov_chips["show_spikes"].setCheckedSilent(True)
                app._apply_overlay_live()
                QApplication.processEvents()

                app.overlay.update_sample(_sample_tiny())
                QApplication.processEvents()
                w1, h1 = app.overlay._win.width(), app.overlay._win.height()

                app.overlay.update_sample(_sample_huge())
                app.overlay.notify_spike(
                    SpikeEvent(
                        timestamp=1001.0,
                        cause=SpikeCause.RAM_PAGEFILE_THRASHING,
                        severity=Severity.CRITICAL,
                        summary="RAM 99.8% + 9850 hard page reads/s",
                        frame_time_ms=245.8,
                        fps=999.0,
                    )
                )
                QApplication.processEvents()
                w2, h2 = app.overlay._win.width(), app.overlay._win.height()
                self.assertEqual((w1, h1), (w2, h2))
                self.assertEqual((w1, h1), app.overlay.current_geometry_size)

                # 5. Disabling items (spikes, RAM, GPU, CPU) shrinks the overlay significantly
                full_lw, full_lh = app.overlay.current_logical_size
                for key in ("show_spikes", "show_ram", "show_gpu_load", "show_gpu_temp", "show_cpu_load", "show_cpu_temp"):
                    app._ov_chips[key].setCheckedSilent(False)
                app._apply_overlay_live()
                QApplication.processEvents()
                mini_lw, mini_lh = app.overlay.current_logical_size
                self.assertLess(mini_lh, full_lh)

                # 6. Switch overlay layout to Micro Bar and verify shrinking + fixed width across swings
                app._seg_ov_layout.setValue("bar", emit=False)
                app._apply_overlay_live()
                QApplication.processEvents()
                bw1, bh1 = app.overlay._win.width(), app.overlay._win.height()
                bar_mini_lw, bar_mini_lh = app.overlay.current_logical_size
                self.assertEqual(bar_mini_lh, 26)

                app.overlay.update_sample(_sample_tiny())
                QApplication.processEvents()
                bw2, bh2 = app.overlay._win.width(), app.overlay._win.height()
                self.assertEqual((bw1, bh1), (bw2, bh2))

                # Adding CPU/GPU back expands the Micro Bar cleanly
                app._ov_chips["show_cpu_load"].setCheckedSilent(True)
                app._ov_chips["show_cpu_temp"].setCheckedSilent(True)
                app._apply_overlay_live()
                QApplication.processEvents()
                bar_more_lw, _ = app.overlay.current_logical_size
                self.assertGreater(bar_more_lw, bar_mini_lw)

                # 7. Toggle Live Telemetry Graph off -> verify hidden & persisted
                self.assertTrue(app._chart_card.isVisible())
                app._sw_show_graph.setCheckedSilent(False)
                app._apply_graph_visibility()
                QApplication.processEvents()
                self.assertFalse(app._chart_card.isVisible())

                # 8. Modify settings in-app & save -> reload from config.json
                app._seg_run_mode.setValue("live", emit=False)
                app._num_edits["ft_min"].setText("42.5")
                app._num_edits["core_sat"].setText("97")
                app._sw_ov_click_through.setCheckedSilent(True)
                # Test background opacity slider (0..100%) and one-click No Background toggle
                app._op_slider.setValue(30)
                QApplication.processEvents()
                self.assertAlmostEqual(app.config.overlay.opacity, 0.30)
                self.assertTrue(app.config.overlay.show_background)
                app._toggle_overlay_background()
                QApplication.processEvents()
                self.assertFalse(app.config.overlay.show_background)
                self.assertAlmostEqual(app.overlay._win.windowOpacity(), 1.0)
                app._apply_and_save_settings()

                reloaded = AppConfig.load(cfg_path)
                self.assertEqual(reloaded.ui.run_mode, "live")
                self.assertFalse(reloaded.ui.show_graph)
                self.assertAlmostEqual(reloaded.thresholds.frame_time_abs_min_ms, 42.5)
                self.assertAlmostEqual(reloaded.thresholds.cpu_single_core_pct, 97.0)
                self.assertTrue(reloaded.overlay.enabled)
                self.assertEqual(reloaded.overlay.layout, "bar")
                self.assertTrue(reloaded.overlay.click_through)
                self.assertAlmostEqual(reloaded.overlay.opacity, 0.30)
                self.assertFalse(reloaded.overlay.show_background)
                self.assertTrue(reloaded.overlay.show_fps_avg)
                self.assertFalse(reloaded.overlay.show_spikes)
                self.assertFalse(reloaded.overlay.show_ram)

                # 9. Toggle Full-Screen Mode (RTSS) on/off -> mutually exclusive with native overlay & persists
                app._sw_ov_enabled.setCheckedSilent(True)
                app._sw_ov_rtss.setCheckedSilent(True)
                app._apply_overlay_live()
                QApplication.processEvents()
                self.assertFalse(app.overlay.is_visible)
                self.assertTrue(app.rtss_osd.is_enabled)
                self.assertIn("RTSS", app._btn_overlay.text())

                # Turning Full-Screen Mode off stops RTSS and restores native overlay
                app._sw_ov_rtss.setCheckedSilent(False)
                app._apply_overlay_live()
                QApplication.processEvents()
                self.assertFalse(app.rtss_osd.is_enabled)
                self.assertTrue(app.overlay.is_visible)

                # Turn Full-Screen Mode back on and verify turning Overlay OFF stops RTSS
                app._sw_ov_rtss.setCheckedSilent(True)
                app._apply_overlay_live()
                QApplication.processEvents()
                self.assertTrue(app.rtss_osd.is_enabled)
                app._sw_ov_enabled.setCheckedSilent(False)
                app._apply_overlay_live()
                QApplication.processEvents()
                self.assertFalse(app.rtss_osd.is_enabled)
                self.assertFalse(app.overlay.is_visible)

                reloaded_rtss = AppConfig.load(cfg_path)
                self.assertTrue(reloaded_rtss.overlay.fullscreen_rtss)

                # 10. Cozy Atelier Light Mode default -> Cozy Dark Mode toggle & persistence
                self.assertEqual(app._theme.name, "light")
                self.assertEqual(app._theme.bg_canvas, "#FAF7F2")
                self.assertEqual(app._theme.bg_card, "#F2ECE1")

                # Canonical 48x28 ToggleSwitch geometry
                sw = app._switches[0]
                self.assertEqual(sw.width(), 48)
                self.assertEqual(sw.height(), 28)

                # Toggle to Cozy Dark Mode
                app._toggle_theme()
                QApplication.processEvents()
                self.assertEqual(app._theme.name, "dark")
                self.assertEqual(app._theme.bg_canvas, "#1C1917")
                self.assertEqual(app._theme.bg_card, "#26221F")
                reloaded_dark = AppConfig.load(cfg_path)
                self.assertEqual(reloaded_dark.ui.theme, "dark")
            finally:
                app.close()
                QApplication.processEvents()


if __name__ == "__main__":
    unittest.main()
