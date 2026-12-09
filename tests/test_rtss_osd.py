"""Unit tests for RTSS SharedMemoryV2 OSD writer, text formatter, and on-demand lifecycle."""

from __future__ import annotations

import struct
import unittest
from pathlib import Path

from perfmon.config import DetectionThresholds, OverlayConfig
from perfmon.models import FPSSnapshot, Severity, SpikeCause, SpikeEvent, TelemetrySample
from perfmon.ui.rtss_osd import (
    RTSS_OSD_OWNER,
    RTSS_SIGNATURE,
    RTSSOverlayController,
    format_rtss_osd_text,
    release_osd_slot_in_buffer,
    write_osd_slot_in_buffer,
)


def _build_rtss_shm_buffer(version: int = 0x0002000F, osd_entry_sz: int = 4608, osd_arr_sz: int = 4) -> bytearray:
    """Create a synthetic RTSSSharedMemoryV2 header + OSD array."""
    osd_arr_off = 128
    buf = bytearray(osd_arr_off + osd_entry_sz * osd_arr_sz)
    struct.pack_into(
        "<9I",
        buf,
        0,
        RTSS_SIGNATURE,
        version,
        320,         # dwAppEntrySize
        64,          # dwAppArrOffset
        0,           # dwAppArrSize
        osd_entry_sz,
        osd_arr_off,
        osd_arr_sz,
        10,          # dwOSDFrame
    )
    return buf


def _make_sample() -> TelemetrySample:
    return TelemetrySample(
        timestamp=1000.0,
        cpu_load_pct=42.0,
        cpu_clock_mhz=4650.0,
        cpu_temp_c=68.0,
        ram_used_pct=61.0,
        ram_used_gb=19.5,
        ram_total_gb=32.0,
        gpu_load_pct=91.0,
        gpu_clock_mhz=2640.0,
        gpu_temp_c=71.0,
        fps=FPSSnapshot(
            source="presentmon",
            process_name="Game.exe",
            fps=124.0,
            fps_avg=118.0,
            fps_1pct_low=94.0,
            frame_time_ms=8.1,
            max_frame_time_ms=8.6,
        ),
    )


class _DummyProc:
    def __init__(self) -> None:
        self.terminated = False
        self.killed = False
        self._rc = None

    def poll(self):
        return self._rc

    def terminate(self) -> None:
        self.terminated = True
        self._rc = 0

    def wait(self, timeout=None) -> int:
        return 0

    def kill(self) -> None:
        self.killed = True
        self._rc = -9


class TestRTSSOSD(unittest.TestCase):
    def test_write_and_release_v215_osd_ex_preserves_other_slots(self) -> None:
        buf = _build_rtss_shm_buffer(version=0x0002000F, osd_entry_sz=512 + 4096, osd_arr_sz=4)
        osd_off = 128
        entry_sz = 512 + 4096

        # Pre-populate Slot 0 (RTSS internal) and Slot 1 (Afterburner)
        slot0 = osd_off
        buf[slot0 : slot0 + 8] = b"RTSSCore"
        buf[slot0 + 256 : slot0 + 260] = b"RTSS"

        slot1 = osd_off + entry_sz
        buf[slot1 : slot1 + 6] = b"ABData"
        buf[slot1 + 256 : slot1 + 267] = b"Afterburner"

        # Claim Slot 2 for PerfMonOSD
        ok = write_osd_slot_in_buffer(buf, "FPS 124 | CPU 42%")
        self.assertTrue(ok)

        # Frame counter incremented 10 -> 11
        osd_frame = struct.unpack_from("<I", buf, 32)[0]
        self.assertEqual(osd_frame, 11)

        # Slot 0 and Slot 1 untouched
        self.assertTrue(bytes(buf[slot0 : slot0 + 8]).startswith(b"RTSSCore"))
        self.assertTrue(bytes(buf[slot1 + 256 : slot1 + 267]).startswith(b"Afterburner"))

        # Slot 2 owns PerfMonOSD and wrote szOSDEx (with szOSD cleared)
        slot2 = osd_off + 2 * entry_sz
        self.assertEqual(bytes(buf[slot2 + 256 : slot2 + 256 + len(RTSS_OSD_OWNER)]), RTSS_OSD_OWNER)
        self.assertEqual(buf[slot2], 0)
        ex_text = bytes(buf[slot2 + 512 : slot2 + 512 + 32]).split(b"\x00", 1)[0]
        self.assertEqual(ex_text, b"FPS 124 | CPU 42%")

        # Second write reuses Slot 2 in-place
        ok2 = write_osd_slot_in_buffer(buf, "FPS 144")
        self.assertTrue(ok2)
        self.assertEqual(struct.unpack_from("<I", buf, 32)[0], 12)
        slot3 = osd_off + 3 * entry_sz
        self.assertEqual(buf[slot3 + 256], 0)

        # Release zeros Slot 2 completely
        rel = release_osd_slot_in_buffer(buf)
        self.assertTrue(rel)
        self.assertEqual(struct.unpack_from("<I", buf, 32)[0], 13)
        self.assertEqual(buf[slot2 + 256], 0)
        self.assertEqual(buf[slot2 + 512], 0)
        # Slot 1 still intact
        self.assertTrue(bytes(buf[slot1 + 256 : slot1 + 267]).startswith(b"Afterburner"))

    def test_write_legacy_v20_sz_osd(self) -> None:
        buf = _build_rtss_shm_buffer(version=0x00020000, osd_entry_sz=512, osd_arr_sz=3)
        self.assertTrue(write_osd_slot_in_buffer(buf, "FPS 90"))
        slot1 = 128 + 512
        self.assertEqual(bytes(buf[slot1 : slot1 + 6]), b"FPS 90")
        self.assertEqual(bytes(buf[slot1 + 256 : slot1 + 256 + len(RTSS_OSD_OWNER)]), RTSS_OSD_OWNER)
        self.assertTrue(release_osd_slot_in_buffer(buf))
        self.assertEqual(buf[slot1], 0)
        self.assertEqual(buf[slot1 + 256], 0)

    def test_format_osd_text_custom_metrics_and_layouts(self) -> None:
        sample = _make_sample()
        th = DetectionThresholds()
        cfg = OverlayConfig(
            layout="bar",
            show_fps=True,
            show_fps_avg=True,
            show_fps_1pct=False,
            show_frame_time=False,
            show_cpu_load=True,
            show_cpu_clock=False,
            show_cpu_temp=True,
            show_gpu_load=False,
            show_gpu_clock=False,
            show_gpu_temp=False,
            show_ram=False,
            show_spikes=False,
        )
        bar_txt = format_rtss_osd_text(sample, cfg, th)
        self.assertIn("124", bar_txt)
        self.assertIn("AVG", bar_txt)
        self.assertIn("118", bar_txt)
        self.assertIn("42%", bar_txt)
        self.assertIn("68°C", bar_txt)
        self.assertIn("<C0>FPS<C>", bar_txt)
        self.assertIn("<C2>CPU<C>", bar_txt)
        self.assertNotIn("GPU", bar_txt)
        self.assertNotIn("RAM", bar_txt)
        self.assertNotIn("\n", bar_txt)

        cfg.layout = "corner"
        cfg.show_spikes = True
        ev = SpikeEvent(
            timestamp=1000.0,
            cause=SpikeCause.RAM_PAGEFILE_THRASHING,
            severity=Severity.CRITICAL,
            summary="thrash",
            frame_time_ms=64.0,
        )
        corner_txt = format_rtss_osd_text(sample, cfg, th, active_event=ev)
        self.assertIn("\n", corner_txt)
        self.assertIn("SPIKE: RAM THRASH 64ms<C>", corner_txt)

    def test_dw_busy_lock_respected_and_cleared(self) -> None:
        buf = _build_rtss_shm_buffer(version=0x0002000F, osd_entry_sz=512 + 4096, osd_arr_sz=3)
        # Simulate RTSS renderer holding dwBusy bit 0
        struct.pack_into("<i", buf, 36, 1)
        self.assertFalse(write_osd_slot_in_buffer(buf, "FPS 120"))
        # Frame counter must remain unchanged
        self.assertEqual(struct.unpack_from("<I", buf, 32)[0], 10)

        # Clear lock -> write succeeds and resets dwBusy back to 0
        struct.pack_into("<i", buf, 36, 0)
        self.assertTrue(write_osd_slot_in_buffer(buf, "FPS 120"))
        self.assertEqual(struct.unpack_from("<i", buf, 36)[0], 0)
        self.assertEqual(struct.unpack_from("<I", buf, 32)[0], 11)

    def test_status_state_machine_waiting_ready_hooked_and_write_fail(self) -> None:
        shm_up = {"running": True}
        write_ok = {"ok": True}
        hooked = {"app": None}

        ctrl = RTSSOverlayController(
            discover_fn=lambda _p: Path("C:/Fake/RTSS.exe"),
            spawn_fn=lambda _exe: _DummyProc(),
            is_shm_available_fn=lambda: shm_up["running"],
            write_shm_fn=lambda _txt: write_ok["ok"],
            release_shm_fn=lambda: True,
            hooked_app_fn=lambda: hooked["app"],
        )

        th = DetectionThresholds()
        ctrl.apply_config(OverlayConfig(enabled=True, fullscreen_rtss=True), th)
        ctrl.update_sample(_make_sample())
        self.assertTrue(ctrl.active)
        self.assertIn("3D / fullscreen games", ctrl.status_text)

        # When a 3D game is hooked, status updates to show the game name
        hooked["app"] = "Cyberpunk2077.exe"
        ctrl.update_sample(_make_sample())
        self.assertEqual(ctrl.status_text, "RTSS OSD live in Cyberpunk2077.exe")

        # If write fails, active drops to False and warns clearly
        write_ok["ok"] = False
        ctrl._last_write_ok = False
        ctrl.update_sample(_make_sample())
        self.assertFalse(ctrl.active)
        self.assertTrue(ctrl.status_is_warn)
        self.assertIn("OSD write failed", ctrl.status_text)

        # If RTSS closes externally while enabled, never leave stale 'active' status
        shm_up["running"] = False
        ctrl.update_sample(_make_sample())
        self.assertFalse(ctrl.active)
        self.assertEqual(ctrl.status_text, "Waiting for RTSS...")

    def test_on_demand_lifecycle_starts_and_stops_rtss(self) -> None:
        spawned: list[_DummyProc] = []
        written: list[str] = []
        released: list[bool] = []
        shm_up = {"running": False}

        def fake_spawn(_exe: Path) -> _DummyProc:
            p = _DummyProc()
            spawned.append(p)
            shm_up["running"] = True
            return p

        ctrl = RTSSOverlayController(
            discover_fn=lambda _p: Path("C:/Fake/RTSS.exe"),
            spawn_fn=fake_spawn,
            is_shm_available_fn=lambda: shm_up["running"],
            write_shm_fn=lambda txt: (written.append(txt), True)[1],
            release_shm_fn=lambda: (released.append(True), True)[1],
        )

        th = DetectionThresholds()
        # Disabled -> never starts RTSS
        ctrl.apply_config(OverlayConfig(enabled=True, fullscreen_rtss=False), th)
        self.assertEqual(len(spawned), 0)
        self.assertFalse(ctrl.is_enabled)

        # Enabled -> spawns RTSS and writes OSD
        cfg_on = OverlayConfig(enabled=True, fullscreen_rtss=True)
        ctrl.apply_config(cfg_on, th)
        self.assertEqual(len(spawned), 1)
        self.assertTrue(ctrl.we_started_rtss)
        ctrl.update_sample(_make_sample())
        self.assertTrue(ctrl.active)
        self.assertEqual(len(written), 1)

        # Disabled -> releases OSD slot and terminates our spawned RTSS
        ctrl.apply_config(OverlayConfig(enabled=True, fullscreen_rtss=False), th)
        self.assertFalse(ctrl.is_enabled)
        self.assertFalse(ctrl.active)
        self.assertTrue(spawned[0].terminated)
        self.assertEqual(len(released), 1)

    def test_external_rtss_is_not_killed_on_stop(self) -> None:
        spawned: list[_DummyProc] = []
        released: list[bool] = []

        ctrl = RTSSOverlayController(
            discover_fn=lambda _p: Path("C:/Fake/RTSS.exe"),
            spawn_fn=lambda _exe: (spawned.append(_DummyProc()), spawned[-1])[1],
            is_shm_available_fn=lambda: True,  # Already running externally
            write_shm_fn=lambda _txt: True,
            release_shm_fn=lambda: (released.append(True), True)[1],
        )

        th = DetectionThresholds()
        ctrl.apply_config(OverlayConfig(enabled=True, fullscreen_rtss=True), th)
        self.assertEqual(len(spawned), 0)
        self.assertFalse(ctrl.we_started_rtss)
        self.assertTrue(ctrl.active)

        ctrl.stop()
        self.assertFalse(ctrl.active)
        self.assertEqual(len(released), 1)


if __name__ == "__main__":
    unittest.main()
