"""Unit tests for PresentMon CSV parser (v1 & v2), RTSS SharedMemoryV2 parser, and 1% low math."""

from __future__ import annotations

import struct
import unittest

from perfmon.collectors.fps import (
    FrameTimeAccumulator,
    PresentMonCSVParser,
    RTSS_SIGNATURE,
    parse_rtss_shared_memory_buffer,
)


class TestFPSParsers(unittest.TestCase):
    def test_presentmon_v1_header_and_row(self) -> None:
        parser = PresentMonCSVParser()
        header = "Application,ProcessID,SwapChainAddress,Runtime,SyncInterval,PresentFlags,AllowsTearing,PresentMode,Dropped,TimeInSeconds,MsBetweenPresents,MsBetweenDisplayChange"
        self.assertTrue(parser.parse_header(header))
        row = "Valorant.exe,8420,0x00001234,DXGI,0,0,1,Hardware: Independent Flip,0,12.345,8.33,8.33"
        parsed = parser.parse_row(row)
        self.assertEqual(parsed, ("Valorant.exe", 8420, 8.33))

    def test_presentmon_v2_header_and_row(self) -> None:
        parser = PresentMonCSVParser()
        header = "Application,ProcessID,SwapChainAddress,PresentRuntime,SyncInterval,PresentFlags,AllowsTearing,PresentMode,CPUStartTime,FrameTime,CPUBusy,CPUWait,GPULatency,GPUTime"
        self.assertTrue(parser.parse_header(header))
        row = "Cyberpunk2077.exe,15100,0x1234,D3D12,0,0,1,Hardware: Independent Flip,1.234,11.42,6.1,5.3,0.4,10.9"
        parsed = parser.parse_row(row)
        self.assertEqual(parsed, ("Cyberpunk2077.exe", 15100, 11.42))

    def test_rtss_shared_memory_v2_parsing(self) -> None:
        # Build a realistic RTSSSharedMemoryV2 binary payload with 2 app entries
        entry_size = 320
        arr_offset = 64
        arr_size = 4
        buf = bytearray(arr_offset + entry_size * arr_size)

        # Header: dwSignature, dwVersion (2.15), dwAppEntrySize, dwAppArrOffset, dwAppArrSize
        struct.pack_into("<5I", buf, 0, RTSS_SIGNATURE, 0x0002000F, entry_size, arr_offset, arr_size)

        # Entry 0: background app (PID 4000, 60 FPS)
        base0 = arr_offset
        struct.pack_into("<I", buf, base0, 4000)
        name0 = b"C:\\Games\\Launcher.exe"
        buf[base0 + 4 : base0 + 4 + len(name0)] = name0
        struct.pack_into("<5I", buf, base0 + 264, 0, 1000, 2000, 60, 16667)

        # Entry 1: foreground game (PID 9001, ~120 FPS / 8.333ms)
        base1 = arr_offset + entry_size
        struct.pack_into("<I", buf, base1, 9001)
        name1 = b"C:\\Games\\EldenRing\\eldenring.exe"
        buf[base1 + 4 : base1 + 4 + len(name1)] = name1
        struct.pack_into("<5I", buf, base1 + 264, 0, 1000, 2000, 120, 8333)

        # Prefer foreground PID 9001
        parsed = parse_rtss_shared_memory_buffer(bytes(buf), preferred_pid=9001)
        self.assertIsNotNone(parsed)
        exe, pid, ft_ms, avg_fps = parsed
        self.assertEqual(exe, "eldenring.exe")
        self.assertEqual(pid, 9001)
        self.assertAlmostEqual(ft_ms, 8.333, places=3)
        self.assertAlmostEqual(avg_fps, 120.0, places=1)

    def test_frame_time_accumulator_1pct_low(self) -> None:
        acc = FrameTimeAccumulator(window_seconds=10.0)
        # 99 smooth frames at 10ms + 1 stutter frame at 50ms
        for _ in range(99):
            acc.add_frame(10.0, process_name="TestGame.exe", pid=100)
        acc.add_frame(50.0, process_name="TestGame.exe", pid=100)

        snap = acc.snapshot(source="presentmon")
        self.assertEqual(snap.process_name, "TestGame.exe")
        self.assertAlmostEqual(snap.max_frame_time_ms, 50.0, places=1)
        self.assertIsNotNone(snap.fps_avg)
        self.assertIsNotNone(snap.fps_1pct_low)
        self.assertLess(snap.fps_1pct_low, snap.fps)


if __name__ == "__main__":
    unittest.main()
