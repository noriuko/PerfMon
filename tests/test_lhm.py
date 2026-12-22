"""Unit tests for LibreHardwareMonitor config generation and data.json sensor parsing."""

from __future__ import annotations

import struct
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from perfmon.collectors.hwinfo import (
    HWINFO_SIGNATURE,
    HWiNFOMetrics,
    SENSOR_TYPE_CLOCK,
    SENSOR_TYPE_POWER,
    SENSOR_TYPE_TEMP,
    parse_hwinfo_shared_mem,
)
from perfmon.collectors.lhm import LHMMetrics, LibreHardwareMonitorCollector, _ensure_lhm_headless_config
from perfmon.collectors.manager import TelemetryCollectorManager
from perfmon.collectors.pdh import WindowsPDHCollector
from perfmon.collectors.system import set_process_below_normal_priority
from perfmon.config import AppConfig


class TestLHMCollector(unittest.TestCase):
    def test_parse_intel_core_ultra_and_igpu_http_tree(self) -> None:
        collector = LibreHardwareMonitorCollector(http_url="", auto_launch=False)
        tree = {
            "Text": "Computer",
            "Children": [
                {
                    "Text": "MY-LAPTOP",
                    "Children": [
                        {
                            "Text": "Intel Core Ultra 7 155H",
                            "ImageURL": "images_icon/cpu.png",
                            "Children": [
                                {
                                    "Text": "Temperatures",
                                    "Children": [
                                        {"Text": "CPU Package", "Value": "64.0 °C", "SensorId": "/intelcpu/0/temperature/0"},
                                        {"Text": "Core Max", "Value": "67.0 °C", "SensorId": "/intelcpu/0/temperature/1"},
                                        {"Text": "CPU Core #1", "Value": "62.5 °C", "SensorId": "/intelcpu/0/temperature/2"},
                                        {"Text": "CPU Core #2", "Value": "67.0 °C", "SensorId": "/intelcpu/0/temperature/3"},
                                        {"Text": "CPU Core #1 Distance to TjMax", "Value": "37.5 °C", "SensorId": "/intelcpu/0/temperature/4"},
                                    ],
                                },
                                {
                                    "Text": "Powers",
                                    "Children": [
                                        {"Text": "CPU Package", "Value": "42.8 W", "SensorId": "/intelcpu/0/power/0"},
                                        {"Text": "CPU Cores", "Value": "34.1 W", "SensorId": "/intelcpu/0/power/1"},
                                    ],
                                },
                                {
                                    "Text": "Clocks",
                                    "Children": [
                                        {"Text": "Core #1", "Value": "4200.0 MHz", "SensorId": "/intelcpu/0/clock/1"},
                                        {"Text": "Core #2", "Value": "4400.0 MHz", "SensorId": "/intelcpu/0/clock/2"},
                                    ],
                                },
                            ],
                        },
                        {
                            "Text": "Intel Arc Graphics",
                            "ImageURL": "images_icon/intel.png",
                            "Children": [
                                {
                                    "Text": "Load",
                                    "Children": [
                                        {"Text": "D3D 3D", "Value": "41.5 %", "SensorId": "/gpu-intel-integrated/0/load/0"},
                                    ],
                                },
                                {
                                    "Text": "Temperatures",
                                    "Children": [
                                        {"Text": "GPU Core", "Value": "58.0 °C", "SensorId": "/gpu-intel-integrated/0/temperature/0"},
                                    ],
                                },
                            ],
                        },
                    ],
                }
            ],
        }
        m = collector._parse_http_tree(tree)
        self.assertEqual(m.cpu_temp_c, 64.0)
        self.assertEqual(m.cpu_power_w, 42.8)
        self.assertEqual(m.cpu_avg_clock_mhz, 4300.0)
        self.assertEqual(m.cpu_max_clock_mhz, 4400.0)
        self.assertEqual(m.cpu_per_core_temp_c, [62.5, 67.0])
        self.assertEqual(m.cpu_core_labels, ["Core #1", "Core #2"])
        self.assertEqual(m.gpu_name, "Intel Arc Graphics")
        self.assertEqual(m.gpu_load_pct, 41.5)
        self.assertEqual(m.gpu_temp_c, 58.0)

    def test_parse_amd_ryzen_tctl_tdie_comma_decimal(self) -> None:
        collector = LibreHardwareMonitorCollector(http_url="", auto_launch=False)
        tree = {
            "Text": "Computer",
            "Children": [
                {
                    "Text": "AMD Ryzen 7 7840HS",
                    "ImageURL": "images_icon/cpu.png",
                    "Children": [
                        {
                            "Text": "Temperatures",
                            "Children": [
                                {"Text": "Core (Tctl/Tdie)", "Value": "71,5 °C", "SensorId": "/amdcpu/0/temperature/2"},
                            ],
                        }
                    ],
                }
            ],
        }
        m = collector._parse_http_tree(tree)
        self.assertEqual(m.cpu_temp_c, 71.5)

    def test_headless_config_generation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_exe = Path(tmp) / "LibreHardwareMonitor.exe"
            fake_exe.write_bytes(b"")
            _ensure_lhm_headless_config(fake_exe, "http://localhost:8085/data.json")
            cfg = (Path(tmp) / "LibreHardwareMonitor.config").read_text(encoding="utf-8")
            self.assertIn('key="runWebServerMenuItem" value="true"', cfg)
            self.assertIn('key="startMinMenuItem" value="true"', cfg)
            self.assertIn('key="listenerPort" value="8085"', cfg)
            self.assertIn('key="listenerIp" value="127.0.0.1"', cfg)

    def test_parse_hwinfo_shared_memory_ryzen_per_core_temps(self) -> None:
        def _cstr(s: str, size: int) -> bytes:
            b = s.encode("utf-8")[: size - 1]
            return b + b"\x00" * (size - len(b))

        sens_fmt = "<II128s128s"
        read_fmt = "<III128s128s16sdddd"
        hdr_fmt = "<IIIqIIIIII"

        sens_bytes = struct.pack(sens_fmt, 1, 0, _cstr("AMD Ryzen 7 5800H: Enhanced", 128), _cstr("", 128))
        readings = [
            (SENSOR_TYPE_TEMP, 0, 1, "CPU (Tctl/Tdie)", "°C", 74.2),
            (SENSOR_TYPE_TEMP, 0, 2, "Core 0 (CCD1)", "°C", 71.0),
            (SENSOR_TYPE_TEMP, 0, 3, "Core 1 (CCD1)", "°C", 73.5),
            (SENSOR_TYPE_TEMP, 0, 4, "Core Distance to TjMax", "°C", 26.5),
            (SENSOR_TYPE_CLOCK, 0, 5, "Core 0 Clock", "MHz", 4400.0),
            (SENSOR_TYPE_CLOCK, 0, 6, "Core 1 Clock", "MHz", 4250.0),
            (SENSOR_TYPE_POWER, 0, 7, "CPU Package Power", "W", 48.6),
        ]
        read_bytes = b"".join(
            struct.pack(read_fmt, rt, si, rid, _cstr(lbl, 128), _cstr("", 128), _cstr(u, 16), val, val, val, val)
            for rt, si, rid, lbl, u, val in readings
        )
        off_sens = struct.calcsize(hdr_fmt)
        sz_sens = struct.calcsize(sens_fmt)
        off_read = off_sens + len(sens_bytes)
        sz_read = struct.calcsize(read_fmt)
        hdr_bytes = struct.pack(
            hdr_fmt,
            HWINFO_SIGNATURE,
            2,
            0,
            0,
            off_sens,
            sz_sens,
            1,
            off_read,
            sz_read,
            len(readings),
        )
        m = parse_hwinfo_shared_mem(hdr_bytes + sens_bytes + read_bytes)
        self.assertIsNotNone(m)
        self.assertEqual(m.cpu_temp_c, 74.2)
        self.assertEqual(m.cpu_power_w, 48.6)
        self.assertEqual(m.cpu_per_core_temp_c, [71.0, 73.5])
        self.assertEqual(m.cpu_per_core_clock_mhz, [4400.0, 4250.0])
        self.assertEqual(m.cpu_max_clock_mhz, 4400.0)
        self.assertEqual(m.cpu_core_labels, ["Core 0", "Core 1"])

    def test_headless_config_disables_gpu_and_storage_when_nvml_active(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_exe = Path(tmp) / "LibreHardwareMonitor.exe"
            fake_exe.write_bytes(b"")
            _ensure_lhm_headless_config(fake_exe, "http://localhost:8085/data.json", enable_gpu=False)
            cfg = (Path(tmp) / "LibreHardwareMonitor.config").read_text(encoding="utf-8")
            self.assertIn('key="gpuMenuItem" value="false"', cfg)
            self.assertIn('key="hddMenuItem" value="false"', cfg)
            self.assertIn('key="storageMenuItem" value="false"', cfg)

    def test_pdh_skips_gpu_3d_counter_when_fallback_disabled(self) -> None:
        pdh = WindowsPDHCollector(include_gpu_fallback=False)
        try:
            self.assertFalse(pdh.gpu_3d_counter_registered)
        finally:
            pdh.close()

    def test_ryzen_prefers_hwinfo_over_lhm_and_skips_redundant_gpu_polling(self) -> None:
        hwinfo_sample = HWiNFOMetrics(
            cpu_temp_c=71.2,
            cpu_power_w=46.5,
            cpu_avg_clock_mhz=4150.0,
            cpu_max_clock_mhz=4400.0,
            cpu_per_core_clock_mhz=[4400.0, 3900.0],
            cpu_per_core_temp_c=[70.0, 72.5],
            cpu_core_labels=["Core 0", "Core 1"],
        )
        lhm_sample = LHMMetrics(
            cpu_temp_c=88.0,
            cpu_power_w=15.0,
            cpu_avg_clock_mhz=3000.0,
            cpu_max_clock_mhz=3200.0,
            cpu_per_core_clock_mhz=[3200.0, 2800.0],
            cpu_per_core_temp_c=[],
            cpu_core_labels=["Core #1", "Core #2"],
        )

        mock_gpu = mock.MagicMock(active=True, backend="NVML", detail="NVML (RTX 3070)")
        mock_gpu.collect_fast.return_value = mock.MagicMock(
            gpu_name="RTX 3070", gpu_load_pct=75.0, gpu_clock_mhz=1800.0, gpu_mem_clock_mhz=7000.0, gpu_thermal_throttle_flag=False
        )
        mock_gpu.collect_slow.return_value = mock.MagicMock(
            gpu_temp_c=68.0, gpu_power_w=115.0, gpu_vram_used_mb=4096.0, gpu_vram_total_mb=8192.0
        )

        mock_hwinfo = mock.MagicMock(active=True, detail="HWiNFO64 (2 core temps)", last_metrics=hwinfo_sample)
        mock_hwinfo.collect.return_value = hwinfo_sample

        mock_lhm = mock.MagicMock(active=False, backend="None", detail="Skipped", last_metrics=lhm_sample)
        mock_fps = mock.MagicMock(backend="None", detail="None")
        mock_fps.collect.return_value = mock.MagicMock()

        with (
            mock.patch("perfmon.collectors.manager.is_amd_ryzen_cpu", return_value=True),
            mock.patch("perfmon.collectors.manager.NVMLGPUCollector", return_value=mock_gpu),
            mock.patch("perfmon.collectors.manager.WindowsPDHCollector") as mock_pdh_cls,
            mock.patch("perfmon.collectors.manager.HWiNFOCollector", return_value=mock_hwinfo),
            mock.patch("perfmon.collectors.manager.LibreHardwareMonitorCollector", return_value=mock_lhm) as mock_lhm_cls,
            mock.patch("perfmon.collectors.manager.FPSCollectorManager", return_value=mock_fps),
        ):
            mgr = TelemetryCollectorManager(AppConfig(), demo_mode=False)
            mock_pdh_cls.assert_called_once_with(include_gpu_fallback=False)
            mock_lhm_cls.assert_called_once()
            _, lhm_kwargs = mock_lhm_cls.call_args
            self.assertFalse(lhm_kwargs["auto_launch"])
            self.assertFalse(lhm_kwargs["enable_gpu"])
            self.assertEqual(mgr.status.lhm_backend, "HWiNFO64")

            sample = mgr.poll()
            self.assertEqual(sample.cpu_temp_c, 71.2)
            self.assertEqual(sample.cpu_power_w, 46.5)
            self.assertEqual(sample.cpu_per_core_temp_c, [70.0, 72.5])
            self.assertEqual(sample.cpu_clock_mhz, 4400.0)
            mock_lhm.collect.assert_not_called()

    def test_set_process_below_normal_priority(self) -> None:
        self.assertTrue(set_process_below_normal_priority())


if __name__ == "__main__":
    unittest.main()
