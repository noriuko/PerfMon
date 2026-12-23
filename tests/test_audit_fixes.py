"""Regression tests covering bugs and performance fixes from the codebase audit."""

from __future__ import annotations

import json
import os
import struct
import sys
import tempfile
import time
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest import mock

from PySide6.QtWidgets import QApplication

from perfmon.collectors.fps import FrameTimeAccumulator, PresentMonCSVParser
from perfmon.collectors.hwinfo import (
    HWINFO_SIGNATURE,
    SENSOR_TYPE_CLOCK,
    SENSOR_TYPE_TEMP,
    parse_hwinfo_shared_mem,
)
from perfmon.collectors.lhm import LibreHardwareMonitorCollector, _ensure_lhm_headless_config
from perfmon.config import AppConfig, DetectionThresholds, OverlayConfig
from perfmon.core.buffer import TelemetryRingBuffer
from perfmon.core.detector import LagSpikeDetector
from perfmon.core.recorder import (
    LoadedRecording,
    SessionRecorder,
    compare_recordings,
)
from perfmon.core.runtime_tools import stage_bundled_dir
from perfmon.core.stress import (
    CPUStressEngine,
    StressLeaderboardStore,
    StressTestConfig,
    build_stress_result,
)
from perfmon.models import FPSSnapshot, SpikeCause, TelemetrySample
from perfmon.ui.app import PerformanceMonitorApp
from perfmon.ui.hud import InGameOverlayWindow


class TestAuditFixes(unittest.TestCase):
    def test_config_load_resilience_and_clamping(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "cfg.json"
            # Non-dict JSON must not crash startup
            p.write_text("[1, 2, 3]", encoding="utf-8")
            cfg = AppConfig.load(p)
            self.assertEqual(cfg.polling.fast_interval_ms, 250)

            # Corrupt types + out-of-range values are safely coerced & clamped
            p.write_text(
                json.dumps(
                    {
                        "polling": {"fast_interval_ms": 500, "slow_interval_ms": 200, "ring_buffer_seconds": -5},
                        "thresholds": {"cpu_thermal_temp_c": "hot", "ram_high_pct": 150.0},
                        "overlay": {"opacity": 2.5, "layout": "unknown"},
                    }
                ),
                encoding="utf-8",
            )
            cfg2 = AppConfig.load(p)
            self.assertEqual(cfg2.polling.fast_interval_ms, 500)
            self.assertGreaterEqual(cfg2.polling.slow_interval_ms, 500)
            self.assertGreaterEqual(cfg2.polling.ring_buffer_seconds, 5)
            self.assertEqual(cfg2.thresholds.cpu_thermal_temp_c, 85.0)
            self.assertEqual(cfg2.thresholds.ram_high_pct, 100.0)
            self.assertEqual(cfg2.overlay.opacity, 1.0)
            self.assertEqual(cfg2.overlay.layout, "corner")

    def test_detector_cold_start_hw_cooldown_and_per_sample_thermal(self) -> None:
        th = DetectionThresholds(spike_cooldown_sec=1.5, hw_only_alert_cooldown_sec=8.0)
        buf = TelemetryRingBuffer(max_seconds=20.0, fast_interval_ms=250)
        det = LagSpikeDetector(th, enable_hw_only_alerts=True)

        # Cold start: first frame >= 35ms with no baseline must NOT fire a spike
        s0 = TelemetrySample(
            timestamp=1000.0,
            monotonic_ts=10.0,
            fps=FPSSnapshot(source="presentmon", process_name="Game.exe", fps=20.0, frame_time_ms=50.0, max_frame_time_ms=50.0),
        )
        buf.append(s0)
        self.assertIsNone(det.analyze(buf, s0))

        # Prime baseline (healthy 4800 MHz CPU clock, no FPS)
        buf.clear()
        det.reset()
        t_m = 20.0
        for i in range(12):
            s = TelemetrySample(
                timestamp=2000.0 + i * 0.25,
                monotonic_ts=t_m,
                cpu_load_pct=60.0,
                cpu_clock_mhz=4800.0,
                cpu_temp_c=72.0,
                ram_used_pct=60.0,
                page_reads_per_sec=1.0,
            )
            buf.append(s)
            t_m += 0.25

        # Temp spike on sample N-1 and clock drop on sample N (low temp) must NOT falsely combine
        sn1 = TelemetrySample(timestamp=2010.0, monotonic_ts=t_m, cpu_load_pct=60.0, cpu_clock_mhz=4800.0, cpu_temp_c=90.0)
        buf.append(sn1)
        self.assertIsNone(det.analyze(buf, sn1))
        t_m += 0.25
        sn2 = TelemetrySample(timestamp=2010.25, monotonic_ts=t_m, cpu_load_pct=60.0, cpu_clock_mhz=3600.0, cpu_temp_c=70.0)
        buf.append(sn2)
        self.assertIsNone(det.analyze(buf, sn2))

        # Simultaneous CPU thermal + RAM thrashing: CPU fires first, next tick RAM must NOT be masked
        t_m += 0.25
        both = TelemetrySample(
            timestamp=2010.5,
            monotonic_ts=t_m,
            cpu_load_pct=80.0,
            cpu_clock_mhz=3600.0,
            cpu_temp_c=92.0,
            ram_used_pct=95.0,
            page_reads_per_sec=220.0,
        )
        buf.append(both)
        ev1 = det.analyze(buf, both)
        self.assertIsNotNone(ev1)
        self.assertEqual(ev1.cause, SpikeCause.THERMAL_THROTTLE_CPU)

        t_m += 0.25
        both2 = TelemetrySample(
            timestamp=2010.75,
            monotonic_ts=t_m,
            cpu_load_pct=80.0,
            cpu_clock_mhz=3600.0,
            cpu_temp_c=92.0,
            ram_used_pct=95.0,
            page_reads_per_sec=220.0,
        )
        buf.append(both2)
        ev2 = det.analyze(buf, both2)
        self.assertIsNotNone(ev2)
        self.assertEqual(ev2.cause, SpikeCause.RAM_PAGEFILE_THRASHING)

    def test_detector_presentmon_cpu_busy_classification(self) -> None:
        buf = TelemetryRingBuffer(max_seconds=20.0, fast_interval_ms=250)
        det = LagSpikeDetector(DetectionThresholds())
        for i in range(10):
            s = TelemetrySample(
                timestamp=1000.0 + i * 0.25,
                monotonic_ts=10.0 + i * 0.25,
                gpu_load_pct=70.0,
                fps=FPSSnapshot(source="presentmon", process_name="Game.exe", fps=100.0, frame_time_ms=10.0, max_frame_time_ms=11.0),
            )
            buf.append(s)
        spike = TelemetrySample(
            timestamp=1003.0,
            monotonic_ts=13.0,
            cpu_load_pct=45.0,
            cpu_max_core_pct=70.0,
            gpu_load_pct=68.0,
            fps=FPSSnapshot(
                source="presentmon",
                process_name="Game.exe",
                fps=25.0,
                frame_time_ms=30.0,
                max_frame_time_ms=48.0,
                cpu_busy_ms=28.0,
                gpu_busy_ms=9.0,
                dropped_frames=1,
            ),
        )
        buf.append(spike)
        ev = det.analyze(buf, spike)
        self.assertIsNotNone(ev)
        self.assertEqual(ev.cause, SpikeCause.CPU_THREAD_BOTTLENECK)
        self.assertEqual(ev.metrics.get("dropped_frames"), 1)

    def test_fps_accumulator_process_isolation_and_no_stale_max(self) -> None:
        acc = FrameTimeAccumulator(window_seconds=10.0)
        acc.add_frame(8.0, process_name="GameA.exe", pid=100, ts=10.0)
        acc.add_frame(8.0, process_name="GameA.exe", pid=100, ts=10.1)
        acc.add_frame(50.0, process_name="GameA.exe", pid=100, ts=10.2)
        snap1 = acc.snapshot(source="presentmon", now=10.25)
        self.assertEqual(snap1.max_frame_time_ms, 50.0)
        self.assertEqual(len(snap1.raw_frame_times_ms), 3)

        # No new frames in next poll -> must NOT repeat 50.0ms as max_frame_time_ms
        snap_idle = acc.snapshot(source="presentmon", now=10.5)
        self.assertEqual(snap_idle.sample_count, 0)
        self.assertIsNone(snap_idle.max_frame_time_ms)

        # Switching PID clears GameA frames completely
        acc.add_frame(16.0, process_name="GameB.exe", pid=200, ts=10.6)
        snap_b = acc.snapshot(source="presentmon", now=10.65)
        self.assertEqual(snap_b.process_name, "GameB.exe")
        self.assertEqual(snap_b.raw_frame_times_ms, [16.0])
        self.assertAlmostEqual(snap_b.fps_avg, 62.5, places=1)

    def test_presentmon_parser_ext_columns_and_quoted_name(self) -> None:
        parser = PresentMonCSVParser()
        header = "Application,ProcessID,FrameTime,CPUBusy,GPUBusy,Dropped"
        self.assertTrue(parser.parse_header(header))
        ext = parser.parse_row_ext('"My, Game.exe",4242,12.5,10.2,4.1,1')
        self.assertEqual(ext, ("My, Game.exe", 4242, 12.5, 10.2, 4.1, True))
        self.assertEqual(parser.parse_row("Fast.exe,99,8.0,3.0,7.5,0"), ("Fast.exe", 99, 8.0))

    def test_lhm_xml_escaping_multi_gpu_alignment_and_http_disconnect(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            exe = Path(tmp) / "LibreHardwareMonitor.exe"
            exe.write_bytes(b"")
            cfg_path = Path(tmp) / "LibreHardwareMonitor.config"
            cfg_path.write_text(
                '<?xml version="1.0" encoding="utf-8"?>\n'
                "<configuration>\n  <appSettings>\n"
                '    <add key="customPath" value="C:\\A&amp;B\\&quot;test&quot;" />\n'
                "  </appSettings>\n</configuration>\n",
                encoding="utf-8",
            )
            _ensure_lhm_headless_config(exe, "http://localhost:8085/data.json")
            # Must remain valid XML with special characters preserved
            tree = ET.parse(cfg_path)
            vals = {e.attrib["key"]: e.attrib["value"] for e in tree.getroot().find("appSettings").findall("add")}
            self.assertEqual(vals["customPath"], 'C:\\A&B\\"test"')

        collector = LibreHardwareMonitorCollector(http_url="", auto_launch=False)
        multi_gpu_tree = {
            "Text": "Computer",
            "Children": [
                {
                    "Text": "AMD Ryzen 9",
                    "ImageURL": "images_icon/cpu.png",
                    "Children": [
                        {
                            "Text": "Clocks",
                            "Children": [
                                {"Text": "CCD1 Core #1", "Value": "4100 MHz", "SensorId": "/amdcpu/0/clock/1"},
                                {"Text": "CCD1 Core #3", "Value": "4300 MHz", "SensorId": "/amdcpu/0/clock/3"},
                            ],
                        },
                        {
                            "Text": "Temperatures",
                            "Children": [
                                {"Text": "CCD1 Core #3", "Value": "75.0 °C", "SensorId": "/amdcpu/0/temperature/3"},
                            ],
                        },
                    ],
                },
                {
                    "Text": "Intel UHD Graphics",
                    "ImageURL": "images_icon/intel.png",
                    "Children": [
                        {"Text": "Load", "Children": [{"Text": "D3D 3D", "Value": "5 %", "SensorId": "/gpu-intel-integrated/0/load/0"}]},
                        {"Text": "Temperatures", "Children": [{"Text": "GPU Core", "Value": "45 °C", "SensorId": "/gpu-intel-integrated/0/temperature/0"}]},
                    ],
                },
                {
                    "Text": "NVIDIA GeForce RTX 4070",
                    "ImageURL": "images_icon/nvidia.png",
                    "Children": [
                        {"Text": "Load", "Children": [{"Text": "GPU Core", "Value": "94 %", "SensorId": "/gpu-nvidia/0/load/0"}]},
                        {"Text": "Temperatures", "Children": [{"Text": "GPU Core", "Value": "72 °C", "SensorId": "/gpu-nvidia/0/temperature/0"}]},
                        {"Text": "Powers", "Children": [{"Text": "GPU Package", "Value": "115 W", "SensorId": "/gpu-nvidia/0/power/0"}]},
                    ],
                },
            ],
        }
        m = collector._parse_http_tree(multi_gpu_tree)
        # Discrete RTX 4070 must win over Intel UHD
        self.assertEqual(m.gpu_name, "NVIDIA GeForce RTX 4070")
        self.assertEqual(m.gpu_load_pct, 94.0)
        self.assertEqual(m.gpu_temp_c, 72.0)
        # Core #3 temp must align with index 1 (Core #3), NOT index 0 (Core #1)
        self.assertEqual(m.cpu_per_core_clock_mhz, [4100.0, 4300.0])
        self.assertEqual(m.cpu_per_core_temp_c, [None, 75.0])

        # HTTP disconnect must clear stale temps and set active = False after 2 failures
        collector.active = True
        collector.backend = "LHM HTTP"
        collector._last_metrics = m
        with mock.patch.object(collector, "_fetch_http_json", return_value=None):
            collector.collect()
            self.assertTrue(collector.active)
            disconnected = collector.collect()
            self.assertFalse(collector.active)
            self.assertIsNone(disconnected.cpu_temp_c)

    def test_hwinfo_filters_mobo_enhanced_and_aligns_cores(self) -> None:
        def _cstr(s: str, size: int) -> bytes:
            b = s.encode("utf-8")[: size - 1]
            return b + b"\x00" * (size - len(b))

        sens_fmt = "<II128s128s"
        read_fmt = "<III128s128s16sdddd"
        hdr_fmt = "<IIIqIIIIII"
        sensors = (
            struct.pack(sens_fmt, 1, 0, _cstr("ASUS Motherboard: Enhanced", 128), _cstr("", 128))
            + struct.pack(sens_fmt, 2, 0, _cstr("AMD Ryzen 7 5800H: Enhanced", 128), _cstr("", 128))
        )
        readings = [
            (SENSOR_TYPE_TEMP, 0, 1, "Core 0 Temp", "°C", 99.0),  # mobo noise -> excluded
            (SENSOR_TYPE_CLOCK, 1, 2, "Core 0 Clock", "MHz", 4200.0),
            (SENSOR_TYPE_CLOCK, 1, 3, "Core 1 Clock", "MHz", 4400.0),
            (SENSOR_TYPE_TEMP, 1, 4, "Core 1 (CCD1)", "°C", 73.0),
        ]
        read_bytes = b"".join(
            struct.pack(read_fmt, rt, si, rid, _cstr(lbl, 128), _cstr("", 128), _cstr(u, 16), val, val, val, val)
            for rt, si, rid, lbl, u, val in readings
        )
        off_sens = struct.calcsize(hdr_fmt)
        off_read = off_sens + len(sensors)
        hdr = struct.pack(
            hdr_fmt, HWINFO_SIGNATURE, 2, 0, 0, off_sens, struct.calcsize(sens_fmt), 2, off_read, struct.calcsize(read_fmt), len(readings)
        )
        m = parse_hwinfo_shared_mem(hdr + sensors + read_bytes)
        self.assertIsNotNone(m)
        self.assertEqual(m.cpu_per_core_clock_mhz, [4200.0, 4400.0])
        self.assertEqual(m.cpu_per_core_temp_c, [None, 73.0])

    def test_recorder_raw_1pct_low_json_parity_labels_and_compare(self) -> None:
        rec = SessionRecorder()
        rec.start(60.0, label="RawTest")
        t0 = rec.started_at
        # 2 polls carrying 100 raw frames: 99 at 10ms, 1 at 50ms -> true 1% low = 20.0 FPS
        # (old max_frame_time_ms approach would treat 10ms vs 50ms over 2 items = 50/50 = 20ms -> 33 FPS)
        s1 = TelemetrySample(
            timestamp=t0 + 0.5,
            cpu_core_labels=["Core 0", "Core 1"],
            cpu_per_core_clock_mhz=[4500.0, 4200.0],
            cpu_per_core_temp_c=[60.0, 82.0],
            gpu_load_pct=92.0,
            gpu_power_w=180.0,
            ram_used_pct=65.0,
            page_reads_per_sec=4.0,
            fps=FPSSnapshot(
                source="presentmon",
                process_name="Game.exe",
                fps=100.0,
                frame_time_ms=10.0,
                max_frame_time_ms=10.0,
                raw_frame_times_ms=[10.0] * 50,
            ),
        )
        s2 = TelemetrySample(
            timestamp=t0 + 1.0,
            cpu_core_labels=["Core 0", "Core 1"],
            cpu_per_core_clock_mhz=[4400.0, 4100.0],
            cpu_per_core_temp_c=[70.0, 70.0],
            gpu_load_pct=99.0,
            gpu_power_w=210.0,
            ram_used_pct=70.0,
            page_reads_per_sec=12.0,
            fps=FPSSnapshot(
                source="presentmon",
                process_name="Game.exe",
                fps=92.6,
                frame_time_ms=10.8,
                max_frame_time_ms=50.0,
                raw_frame_times_ms=[10.0] * 49 + [50.0],
            ),
        )
        rec.record(s1)
        rec.add_pause_duration(5.0)
        rec.record(s2)
        summary = rec.stop()
        self.assertAlmostEqual(summary.fps_1pct_low, 20.0, places=1)
        self.assertEqual(summary.ft_max_ms, 50.0)
        # Hottest core by max temp is Core 1 (82°C max vs Core 0 70°C max)
        summary_dict = dict(summary.summary_rows())
        self.assertIn("Core 1", summary_dict["Hottest Core"])

        with tempfile.TemporaryDirectory() as tmp:
            csv_p = summary.export_csv(Path(tmp) / "run.csv")
            csv_txt = csv_p.read_text(encoding="utf-8")
            self.assertIn("Core0_ClockMHz", csv_txt)
            self.assertIn("Core1_TempC", csv_txt)

            json_p = summary.export_json(Path(tmp) / "run.json")
            payload = json.loads(json_p.read_text(encoding="utf-8"))
            self.assertEqual(payload["metrics"]["gpu_load_max"], 99.0)
            self.assertEqual(payload["metrics"]["gpu_power_max_w"], 210.0)
            self.assertEqual(payload["metrics"]["ram_pct_max"], 70.0)
            self.assertEqual(payload["metrics"]["page_reads_max"], 12.0)
            self.assertEqual(len(payload["samples"]), 2)

        # Power delta is neutral; delta/pct deadzones agree
        ra = LoadedRecording(Path("a.json"), "A", "G", "", "", 10, "GPU", {"cpu_power_avg_w": 50.0, "fps_avg": 100.0})
        rb = LoadedRecording(Path("b.json"), "B", "G", "", "", 10, "GPU", {"cpu_power_avg_w": 65.0, "fps_avg": 100.04})
        _, rows = compare_recordings(ra, rb)
        by_name = {r.metric: r for r in rows}
        self.assertEqual(by_name["CPU Power Avg"].verdict, "neutral")
        self.assertEqual(by_name["FPS Average"].pct_str, "0.0%")

    def test_stress_filter_separation_and_gpu_error_handling(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = StressLeaderboardStore(Path(tmp) / "lb.json")
            eng = CPUStressEngine(single_core=True)
            eng._counts = [100]
            r_cpu = build_stress_result(
                StressTestConfig(name="1C Only", duration_sec=30, single_core=True, enable_gpu=False),
                eng, gpu_frames=0, elapsed_sec=1.0, completed=True, summary=None,
            )
            r_both = build_stress_result(
                StressTestConfig(name="1C + GPU", duration_sec=30, single_core=True, enable_gpu=True),
                eng, gpu_frames=600, elapsed_sec=1.0, completed=True, summary=None,
            )
            r_err = build_stress_result(
                StressTestConfig(name="GL Fail", duration_sec=30, single_core=False, enable_gpu=True),
                eng, gpu_frames=600, elapsed_sec=1.0, completed=False, summary=None, gpu_error="No GL",
            )
            self.assertEqual(r_err.gpu_score, 0)
            self.assertEqual(r_err.gpu_error, "No GL")
            store.save_all([r_cpu, r_both, r_err])
            self.assertEqual([r.name for r in store.ranked("single")], ["1C Only"])
            self.assertEqual([r.name for r in store.ranked("single_gpu")], ["1C + GPU"])

    def test_runtime_tools_no_stamp_on_copy_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_mei = root / "_MEI1"
            fake_local = root / "Local"
            (fake_mei / "tools" / "rtss").mkdir(parents=True)
            (fake_mei / "tools" / "rtss" / "RTSS.exe").write_bytes(b"EXE")
            (fake_mei / "tools" / "rtss" / "locked.dll").write_bytes(b"DLL")

            real_replace = os.replace

            def flaky_replace(src, dst):
                if str(dst).endswith("locked.dll"):
                    raise PermissionError("locked")
                return real_replace(src, dst)

            with (
                mock.patch.object(sys, "_MEIPASS", str(fake_mei), create=True),
                mock.patch.dict(os.environ, {"LOCALAPPDATA": str(fake_local)}),
                mock.patch("perfmon.core.runtime_tools.os.replace", side_effect=flaky_replace),
            ):
                out = stage_bundled_dir("tools/rtss", "RTSS.exe")
                self.assertIsNotNone(out)
                # Stamp must NOT be written when locked.dll failed to copy
                self.assertFalse((fake_local / "PerfMon" / "runtime" / "tools" / "rtss" / ".runtime.stamp").exists())

    def test_app_preserves_hidden_thresholds_demo_log_isolation_and_overlay_skip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            cfg = AppConfig()
            cfg.log_dir = str(Path(tmp) / "logs")
            cfg.thresholds.hw_only_alert_cooldown_sec = 19.5
            cfg.thresholds.gpu_starvation_drop_pct = 41.0
            cfg.save(cfg_path)

            app = PerformanceMonitorApp(cfg, cfg_path, demo_override=True)
            try:
                # Demo mode must not write simulated spikes to real JSONL logs on disk
                self.assertFalse(app._logger.write_disk)
                # stress_results.json stays inside log_dir instead of escaping to log_dir.parent
                self.assertEqual(app._stress_store.path.parent, Path(cfg.log_dir).resolve())
                # Version indicator shown on both main Overview footer and Settings bottom
                self.assertIn("3.3.0", app._version_footer_lbl.text())
                self.assertIn("3.3.0", app._settings_version_lbl.text())
                self.assertFalse(app.config.recording.audio_alerts)

                app._apply_and_save_settings()
                reloaded = AppConfig.load(cfg_path)
                self.assertEqual(reloaded.thresholds.hw_only_alert_cooldown_sec, 19.5)
                self.assertEqual(reloaded.thresholds.gpu_starvation_drop_pct, 41.0)

                # Overlay bar layout reserves enough width and skips redundant repaints
                ov_cfg = OverlayConfig(enabled=True, layout="bar", show_spikes=True)
                ov = InGameOverlayWindow(None, ov_cfg, DetectionThresholds())
                ov.show()
                try:
                    sample = TelemetrySample(
                        timestamp=time.time(),
                        cpu_load_pct=42.0,
                        gpu_load_pct=88.0,
                        fps=FPSSnapshot(source="demo", fps=120.0, fps_1pct_low=90.0),
                    )
                    ov.update_sample(sample)
                    with mock.patch.object(ov._win, "update") as mock_upd:
                        ov.update_sample(sample)
                        mock_upd.assert_not_called()
                finally:
                    ov.hide()
            finally:
                app.close()
                QApplication.processEvents()


if __name__ == "__main__":
    unittest.main()
