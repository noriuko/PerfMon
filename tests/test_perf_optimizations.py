"""Regression tests for CPU, GPU, IPC, detector, and UI resource-efficiency optimizations."""

from __future__ import annotations

import ctypes
import struct
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from PySide6.QtWidgets import QApplication, QLabel

from perfmon.collectors import gpu as gpu_mod
from perfmon.collectors.fps import PresentMonCSVParser, PresentMonCollector, RTSS_SIGNATURE
from perfmon.collectors.gpu import GPUSlowMetrics, NVMLGPUCollector
from perfmon.collectors.lhm import _ensure_lhm_headless_config
from perfmon.collectors.pdh import ERROR_SUCCESS, PDH_FMT_COUNTERVALUE_DOUBLE, WindowsPDHCollector
from perfmon.config import AppConfig, DetectionThresholds, OverlayConfig
from perfmon.core.buffer import TelemetryRingBuffer
from perfmon.core.detector import LagSpikeDetector
from perfmon.models import FPSSnapshot, SpikeCause, TelemetrySample
from perfmon.ui.app import PerformanceMonitorApp
from perfmon.ui.rtss_osd import RTSSOverlayController
from perfmon.ui.stress_runner import GPUStressGLWidget


class TestPerfOptimizations(unittest.TestCase):
    def test_presentmon_command_flags_and_fast_app_extract(self) -> None:
        # Without target_process: emits --no_console_stats, --no_track_display, --no_track_input, and --exclude
        pm = PresentMonCollector(exe_path=None, target_process=None)
        pm.exe_path = Path("C:/Fake/PresentMon.exe")
        cmd = pm._build_command()
        self.assertIn("--no_console_stats", cmd)
        self.assertIn("--no_track_display", cmd)
        self.assertIn("--no_track_input", cmd)
        self.assertIn("--exclude", cmd)
        self.assertNotIn("--process_name", cmd)
        # Ensure known desktop app is excluded
        dwm_idx = cmd.index("dwm.exe")
        self.assertEqual(cmd[dwm_idx - 1], "--exclude")

        # With target_process: uses --process_name instead of --exclude
        pm_target = PresentMonCollector(exe_path=None, target_process="Cyberpunk2077.exe")
        pm_target.exe_path = Path("C:/Fake/PresentMon.exe")
        cmd_t = pm_target._build_command()
        self.assertIn("--process_name", cmd_t)
        self.assertNotIn("--exclude", cmd_t)
        self.assertEqual(cmd_t[cmd_t.index("--process_name") + 1], "Cyberpunk2077.exe")

        # Fast app extraction handles unquoted column 0 and quoted names with commas
        parser = PresentMonCSVParser()
        self.assertTrue(parser.parse_header("Application,ProcessID,FrameTime,CPUBusy,GPUBusy"))
        self.assertEqual(parser.extract_app_fast("dwm.exe,1234,8.3,1.0,2.0"), "dwm.exe")
        self.assertEqual(parser.extract_app_fast('"My, Game.exe",42,10.0,4.0,6.0'), "My, Game.exe")

        # Also works when Application is not column 0
        parser2 = PresentMonCSVParser()
        self.assertTrue(parser2.parse_header("ProcessID,Application,FrameTime"))
        self.assertEqual(parser2.extract_app_fast("99,Valorant.exe,6.9"), "Valorant.exe")

    def test_nvml_skips_dead_and_idle_throttle_queries(self) -> None:
        fake_pynvml = mock.MagicMock()
        fake_pynvml.NVML_CLOCK_GRAPHICS = 0
        fake_pynvml.NVML_CLOCK_MEM = 2
        fake_pynvml.NVML_TEMPERATURE_GPU = 0
        fake_pynvml.nvmlClocksThrottleReasonSwThermalSlowdown = 0x20
        fake_pynvml.nvmlClocksThrottleReasonHwThermalSlowdown = 0x40
        fake_pynvml.nvmlDeviceGetUtilizationRates.return_value = SimpleNamespace(gpu=2)
        fake_pynvml.nvmlDeviceGetClockInfo.return_value = 300
        fake_pynvml.nvmlDeviceGetTemperature.return_value = 42
        fake_pynvml.nvmlDeviceGetPowerUsage.return_value = 8500
        fake_pynvml.nvmlDeviceGetCurrentClocksThrottleReasons.return_value = 0

        with mock.patch.object(gpu_mod, "pynvml", fake_pynvml):
            col = NVMLGPUCollector.__new__(NVMLGPUCollector)
            col.active = True
            col.backend = "NVML"
            col.detail = "mock"
            col.gpu_name = "Mock GPU"
            col._handle = object()
            col._last_slow = GPUSlowMetrics(gpu_temp_c=42.0, gpu_power_w=8.5)

            fast_idle = col.collect_fast()
            self.assertEqual(fast_idle.gpu_load_pct, 2.0)
            self.assertEqual(fast_idle.gpu_clock_mhz, 300.0)
            self.assertIsNone(fast_idle.gpu_mem_clock_mhz)
            # NVML_CLOCK_MEM must never be queried
            for call in fake_pynvml.nvmlDeviceGetClockInfo.call_args_list:
                self.assertNotEqual(call.args[1], fake_pynvml.NVML_CLOCK_MEM)
            # Throttle reasons skipped when cool and idle
            fake_pynvml.nvmlDeviceGetCurrentClocksThrottleReasons.assert_not_called()

            # Under load, throttle reasons IS queried
            fake_pynvml.nvmlDeviceGetUtilizationRates.return_value = SimpleNamespace(gpu=85)
            col.collect_fast()
            fake_pynvml.nvmlDeviceGetCurrentClocksThrottleReasons.assert_called_once()

            # collect_slow must not call nvmlDeviceGetMemoryInfo
            slow = col.collect_slow()
            self.assertEqual(slow.gpu_temp_c, 42.0)
            self.assertEqual(slow.gpu_power_w, 8.5)
            self.assertIsNone(slow.gpu_vram_used_mb)
            self.assertIsNone(slow.gpu_vram_total_mb)
            fake_pynvml.nvmlDeviceGetMemoryInfo.assert_not_called()

    def test_pdh_omits_pages_input_caches_base_mhz_and_disables_gpu_fallback(self) -> None:
        pdh = WindowsPDHCollector(include_gpu_fallback=False)
        try:
            self.assertNotIn("pages_input", pdh._counters)
        finally:
            pdh.close()

        # Mocked PDH instance verifying caching of cpu_base_mhz, flags, and disable_gpu_fallback
        mock_pdh_lib = mock.MagicMock()
        mock_pdh_lib.PdhCollectQueryData.return_value = ERROR_SUCCESS
        mock_pdh_lib.PdhRemoveCounter.return_value = ERROR_SUCCESS

        c = WindowsPDHCollector.__new__(WindowsPDHCollector)
        c._pdh = mock_pdh_lib
        c._query = ctypes.c_void_p(1)
        base_handle = ctypes.c_void_p(10)
        perf_handle = ctypes.c_void_p(20)
        gpu_handle = ctypes.c_void_p(30)
        c._counters = {"page_reads": ctypes.c_void_p(5), "cpu_base_mhz": base_handle, "cpu_perf_pct": perf_handle}
        c._wildcard_counters = {"gpu_3d": gpu_handle}
        c._cached_base_mhz = None
        c.active = True
        c.gpu_3d_counter_registered = True

        values = {"page_reads": 3.0, "cpu_base_mhz": 3600.0, "cpu_perf_pct": 125.0}
        with (
            mock.patch.object(c, "_read_double", side_effect=lambda k, _f=0: values.get(k)) as mock_rd,
            mock.patch.object(c, "_read_wildcard_sum", return_value=72.0) as mock_wc,
        ):
            m1 = c.collect(collect_cpu_clock=True, collect_gpu_fallback=False)
            self.assertAlmostEqual(m1.effective_cpu_mhz, 4500.0, places=1)
            self.assertEqual(c._cached_base_mhz, 3600.0)
            self.assertNotIn("cpu_base_mhz", c._counters)
            mock_pdh_lib.PdhRemoveCounter.assert_called_once_with(base_handle)
            mock_wc.assert_not_called()

            mock_rd.reset_mock()
            m2 = c.collect(collect_cpu_clock=False, collect_gpu_fallback=False)
            self.assertIsNone(m2.effective_cpu_mhz)
            # Only page_reads should have been queried
            self.assertEqual([call.args[0] for call in mock_rd.call_args_list], ["page_reads"])

        c.disable_gpu_fallback()
        self.assertFalse(c.gpu_3d_counter_registered)
        self.assertNotIn("gpu_3d", c._wildcard_counters)
        mock_pdh_lib.PdhRemoveCounter.assert_called_with(gpu_handle)

    def test_lhm_config_prunes_bloat_and_skips_unchanged_rewrite(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            exe = Path(tmp) / "LibreHardwareMonitor.exe"
            exe.write_bytes(b"")
            cfg_path = Path(tmp) / "LibreHardwareMonitor.config"
            cfg_path.write_text(
                '<?xml version="1.0" encoding="utf-8"?>\n'
                "<configuration>\n  <appSettings>\n"
                '    <add key="/intelcpu/0/load/0/values" value="H4sIAAAA" />\n'
                '    <add key="/intelcpu/0/load/0/plot" value="true" />\n'
                '    <add key="theme" value="dark" />\n'
                "  </appSettings>\n</configuration>\n",
                encoding="utf-8",
            )
            _ensure_lhm_headless_config(exe, "http://localhost:8085/data.json", enable_gpu=False)
            txt = cfg_path.read_text(encoding="utf-8")
            self.assertNotIn("/values", txt)
            self.assertNotIn("/plot", txt)
            self.assertIn('key="plotMenuItem" value="false"', txt)
            self.assertIn('key="logSensorsMenuItem" value="false"', txt)
            self.assertIn('key="theme" value="dark"', txt)

            with mock.patch("perfmon.collectors.lhm.atomic_write_text") as mock_write:
                _ensure_lhm_headless_config(exe, "http://localhost:8085/data.json", enable_gpu=False)
                mock_write.assert_not_called()

    def test_rtss_osd_caches_mapping_and_closes_before_stop(self) -> None:
        osd_off = 128
        entry_sz = 512 + 4096
        raw_buf = (ctypes.c_char * (osd_off + entry_sz * 3))()
        struct.pack_into(
            "<9Ii",
            raw_buf,
            0,
            RTSS_SIGNATURE,
            0x0002000F,
            320,
            64,
            0,
            entry_sz,
            osd_off,
            3,
            1,
            0,
        )
        base_addr = ctypes.addressof(raw_buf)
        fake_k32 = mock.MagicMock()
        fake_k32.OpenFileMappingW.return_value = 99
        fake_k32.MapViewOfFile.return_value = base_addr

        ctrl = RTSSOverlayController()
        ctrl._kernel32 = fake_k32
        ctrl._enabled = True
        ctrl._cfg = OverlayConfig(enabled=True, fullscreen_rtss=True)
        ctrl._thresholds = DetectionThresholds()

        with mock.patch("perfmon.ui.rtss_osd.get_mapped_region_size", return_value=len(raw_buf)):
            self.assertTrue(ctrl._write_osd_direct("FPS 100"))
            self.assertTrue(ctrl._write_osd_direct("FPS 120"))
            self.assertTrue(ctrl._is_rtss_running())
            # Opened & mapped only once across multiple ticks
            self.assertEqual(fake_k32.OpenFileMappingW.call_count, 1)
            self.assertEqual(fake_k32.MapViewOfFile.call_count, 1)
            self.assertIsNotNone(ctrl._cached_slot_offset)

            ctrl.stop()
            fake_k32.UnmapViewOfFile.assert_called_once_with(base_addr)
            fake_k32.CloseHandle.assert_called_once_with(99)
            self.assertIsNone(ctrl._p_map)
            self.assertIsNone(ctrl._h_map)

    def test_detector_lazy_baseline_stats_skips_sorts_on_healthy_ticks(self) -> None:
        buf = TelemetryRingBuffer(max_seconds=20.0, fast_interval_ms=250)
        det = LagSpikeDetector(DetectionThresholds(), enable_hw_only_alerts=True)
        for i in range(12):
            s = TelemetrySample(
                timestamp=1000.0 + i * 0.25,
                monotonic_ts=10.0 + i * 0.25,
                cpu_load_pct=40.0,
                cpu_clock_mhz=4500.0,
                cpu_temp_c=65.0,
                gpu_load_pct=85.0,
                gpu_clock_mhz=2500.0,
                gpu_temp_c=68.0,
                ram_used_pct=55.0,
                fps=FPSSnapshot(source="presentmon", process_name="Game.exe", fps=120.0, frame_time_ms=8.3, max_frame_time_ms=9.5),
            )
            buf.append(s)

        smooth = TelemetrySample(
            timestamp=1004.0,
            monotonic_ts=14.0,
            cpu_load_pct=41.0,
            cpu_clock_mhz=4500.0,
            cpu_temp_c=66.0,
            gpu_load_pct=84.0,
            gpu_clock_mhz=2500.0,
            gpu_temp_c=68.0,
            ram_used_pct=55.0,
            fps=FPSSnapshot(source="presentmon", process_name="Game.exe", fps=120.0, frame_time_ms=8.3, max_frame_time_ms=9.0),
        )
        buf.append(smooth)
        with mock.patch.object(buf, "baseline_stats", wraps=buf.baseline_stats) as mock_bs:
            self.assertIsNone(det.analyze(buf, smooth))
            mock_bs.assert_not_called()

        # Healthy desktop idle (no FPS) also skips baseline_stats
        idle = TelemetrySample(
            timestamp=1004.25,
            monotonic_ts=14.25,
            cpu_load_pct=5.0,
            cpu_clock_mhz=2200.0,
            cpu_temp_c=45.0,
            gpu_load_pct=2.0,
            gpu_clock_mhz=300.0,
            gpu_temp_c=40.0,
            ram_used_pct=40.0,
            fps=FPSSnapshot(source="none"),
        )
        buf.append(idle)
        with mock.patch.object(buf, "baseline_stats", wraps=buf.baseline_stats) as mock_bs:
            self.assertIsNone(det.analyze(buf, idle))
            mock_bs.assert_not_called()

        # Actual spike computes baseline_stats and classifies accurately
        spike = TelemetrySample(
            timestamp=1004.5,
            monotonic_ts=14.5,
            cpu_load_pct=75.0,
            cpu_clock_mhz=3200.0,
            cpu_temp_c=92.0,
            gpu_load_pct=85.0,
            gpu_clock_mhz=2500.0,
            gpu_temp_c=69.0,
            ram_used_pct=55.0,
            fps=FPSSnapshot(source="presentmon", process_name="Game.exe", fps=22.0, frame_time_ms=30.0, max_frame_time_ms=52.0),
        )
        buf.append(spike)
        with mock.patch.object(buf, "baseline_stats", wraps=buf.baseline_stats) as mock_bs:
            ev = det.analyze(buf, spike)
            self.assertIsNotNone(ev)
            self.assertEqual(ev.cause, SpikeCause.THERMAL_THROTTLE_CPU)
            mock_bs.assert_called_once()

    def test_app_label_stylesheet_cache_and_pause_event(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = AppConfig()
            cfg.log_dir = str(Path(tmp) / "logs")
            app = PerformanceMonitorApp(cfg, Path(tmp) / "config.json", demo_override=True)
            try:
                lbl = QLabel(app.window)
                pill = QLabel(app.window)
                with (
                    mock.patch.object(lbl, "setStyleSheet", wraps=lbl.setStyleSheet) as mock_lbl_css,
                    mock.patch.object(pill, "setStyleSheet", wraps=pill.setStyleSheet) as mock_pill_css,
                ):
                    app._set_lbl(lbl, "120", "#2A2421")
                    app._set_lbl(lbl, "121", "#2A2421")
                    app._set_lbl(lbl, "122", "#2A2421")
                    self.assertEqual(mock_lbl_css.call_count, 1)
                    self.assertEqual(lbl.text(), "122")
                    app._set_lbl(lbl, "45", "#B86B52")
                    self.assertEqual(mock_lbl_css.call_count, 2)

                    app._set_pill(pill, "8.3 ms", "#EDE0D4", "#D97757")
                    app._set_pill(pill, "9.1 ms", "#EDE0D4", "#D97757")
                    self.assertEqual(mock_pill_css.call_count, 1)
                    self.assertEqual(pill.text(), "9.1 ms")
                    app._set_pill(pill, "42.0 ms", "#E9DCD1", "#B86B52")
                    self.assertEqual(mock_pill_css.call_count, 2)

                # Pause clears _unpaused_event; Resume sets it
                self.assertTrue(app._unpaused_event.is_set())
                app._toggle_pause()
                self.assertTrue(app._paused)
                self.assertFalse(app._unpaused_event.is_set())
                app._toggle_pause()
                self.assertFalse(app._paused)
                self.assertTrue(app._unpaused_event.is_set())

                # Stopping collector while paused must always unblock _unpaused_event
                app._toggle_pause()
                self.assertFalse(app._unpaused_event.is_set())
                app._stop_collector()
                self.assertTrue(app._unpaused_event.is_set())
            finally:
                app.close()
                QApplication.processEvents()

    def test_gpu_stress_timer_backs_off_when_hidden(self) -> None:
        _ = QApplication.instance() or QApplication([])
        glw = GPUStressGLWidget(resolution="720p")
        try:
            glw.start_workload()
            self.assertEqual(glw._loop_timer.interval(), 0)
            # Widget is hidden -> _tick_frame backs timer off to 200ms
            glw._tick_frame()
            self.assertEqual(glw._loop_timer.interval(), 200)
            # When visible and not minimized -> restores 0ms interval and schedules repaint
            with (
                mock.patch.object(glw, "isVisible", return_value=True),
                mock.patch.object(glw, "update") as mock_upd,
            ):
                glw._tick_frame()
                self.assertEqual(glw._loop_timer.interval(), 0)
                mock_upd.assert_called_once()
        finally:
            glw.stop_workload()


if __name__ == "__main__":
    unittest.main()
