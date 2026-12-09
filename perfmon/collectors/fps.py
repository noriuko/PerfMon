"""Anti-cheat-safe external Game FPS & Frame-Time collectors.

Supports two zero-injection Windows sources:
  Option A: Intel PresentMon CLI (ETW-based, supports DX9/11/12, Vulkan, OpenGL).
            Handles both PresentMon 1.x (MsBetweenPresents) and 2.x (FrameTime) CSV schemas.
  Option B: RivaTuner Statistics Server (RTSS) Shared Memory (RTSSSharedMemoryV2).
"""

from __future__ import annotations

import csv
import ctypes
import math
import os
import shutil
import struct
import subprocess
import threading
import time
from collections import deque
from ctypes import wintypes
from pathlib import Path
from typing import Deque, Dict, List, Optional, Tuple

from ..core.runtime_tools import stage_bundled_file
from ..models import FPSSnapshot


# ---------------------------------------------------------------------------
# Win32 helpers (foreground window PID & RTSS shared memory check)
# ---------------------------------------------------------------------------

def get_foreground_pid() -> Optional[int]:
    """Return the process ID of the current foreground Windows window."""
    try:
        user32 = ctypes.windll.user32
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return None
        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        return int(pid.value) if pid.value else None
    except Exception:
        return None


def _slowest_tail_mean(sorted_vals: List[float], tail_fraction: float) -> float:
    """Mean of the slowest `tail_fraction` of frame times (industry-standard 1% / 0.1% low)."""
    n = len(sorted_vals)
    count = max(1, int(math.ceil(n * tail_fraction)))
    tail = sorted_vals[-count:]
    return sum(tail) / len(tail)


class FrameTimeAccumulator:
    """Thread-safe rolling accumulator for raw per-frame times (ms)."""

    def __init__(self, window_seconds: float = 10.0, max_frames: int = 4000) -> None:
        self._lock = threading.Lock()
        self._window_seconds = window_seconds
        self._rolling: Deque[Tuple[float, float]] = deque(maxlen=max_frames)
        self._since_last_poll: Deque[float] = deque(maxlen=2000)
        self._last_process_name: Optional[str] = None
        self._last_pid: Optional[int] = None
        self._last_frame_ts: float = 0.0

    def add_frame(
        self,
        frame_time_ms: float,
        process_name: Optional[str] = None,
        pid: Optional[int] = None,
        ts: Optional[float] = None,
    ) -> None:
        if not (0.2 <= frame_time_ms <= 5000.0):
            return
        now = ts if ts is not None else time.time()
        with self._lock:
            self._rolling.append((now, frame_time_ms))
            self._since_last_poll.append(frame_time_ms)
            if process_name:
                self._last_process_name = process_name
            if pid is not None:
                self._last_pid = pid
            self._last_frame_ts = now

    def snapshot(self, source: str, stale_timeout_sec: float = 2.5) -> FPSSnapshot:
        now = time.time()
        cutoff = now - self._window_seconds
        with self._lock:
            while self._rolling and self._rolling[0][0] < cutoff:
                self._rolling.popleft()

            recent = list(self._since_last_poll)
            self._since_last_poll.clear()

            if not self._rolling or (now - self._last_frame_ts) > stale_timeout_sec:
                return FPSSnapshot(source=source)

            all_fts = [ft for _, ft in self._rolling]
            proc = self._last_process_name
            pid = self._last_pid

        sorted_fts = sorted(all_fts)
        mean_all = sum(all_fts) / len(all_fts)
        low_1pct_ft = _slowest_tail_mean(sorted_fts, 0.01)
        low_0_1pct_ft = _slowest_tail_mean(sorted_fts, 0.001)

        if recent:
            window_mean = sum(recent) / len(recent)
            window_max = max(recent)
            count = len(recent)
        else:
            window_mean = mean_all
            window_max = all_fts[-1]
            count = 0

        return FPSSnapshot(
            source=source,
            process_name=proc,
            process_id=pid,
            fps=round(1000.0 / window_mean, 1) if window_mean > 0 else None,
            fps_avg=round(1000.0 / mean_all, 1) if mean_all > 0 else None,
            fps_1pct_low=round(1000.0 / low_1pct_ft, 1) if low_1pct_ft > 0 else None,
            fps_0_1pct_low=round(1000.0 / low_0_1pct_ft, 1) if low_0_1pct_ft > 0 else None,
            frame_time_ms=round(window_mean, 2),
            max_frame_time_ms=round(window_max, 2),
            sample_count=count,
        )


# ---------------------------------------------------------------------------
# Option A: Intel PresentMon CLI CSV Parser & Collector
# ---------------------------------------------------------------------------

class PresentMonCSVParser:
    """Parses PresentMon 1.x and 2.x CSV header and data rows."""

    def __init__(self) -> None:
        self.col_app: Optional[int] = None
        self.col_pid: Optional[int] = None
        self.col_ft: Optional[int] = None
        self.ready = False

    def parse_header(self, line: str) -> bool:
        row = next(csv.reader([line]), [])
        if not row:
            return False
        cols = {name.strip().lower(): idx for idx, name in enumerate(row)}
        # PresentMon 2.x prefers "frametime", 1.x & 2.x both expose "msbetweenpresents"
        ft_idx = None
        for key in ("frametime", "msbetweenpresents", "msbetweenappstart"):
            if key in cols:
                ft_idx = cols[key]
                break
        if ft_idx is None:
            return False

        self.col_ft = ft_idx
        self.col_app = cols.get("application")
        self.col_pid = cols.get("processid")
        self.ready = True
        return True

    def parse_row(self, line: str) -> Optional[Tuple[Optional[str], Optional[int], float]]:
        if not self.ready or self.col_ft is None:
            return None
        row = next(csv.reader([line]), [])
        if len(row) <= self.col_ft:
            return None
        try:
            ft_ms = float(row[self.col_ft])
        except ValueError:
            return None
        app = row[self.col_app].strip() if (self.col_app is not None and self.col_app < len(row)) else None
        pid: Optional[int] = None
        if self.col_pid is not None and self.col_pid < len(row):
            try:
                pid = int(row[self.col_pid])
            except ValueError:
                pid = None
        return (app, pid, ft_ms)


def discover_presentmon_exe(configured_path: Optional[str] = None) -> Optional[Path]:
    import sys

    candidates: List[Path] = []
    if configured_path:
        candidates.append(Path(configured_path))

    search_dirs: List[Path] = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        mp_tools = Path(meipass) / "tools"
        if mp_tools.is_dir():
            for match in sorted(mp_tools.glob("PresentMon*.exe")):
                staged = stage_bundled_file(f"tools/{match.name}")
                if staged is not None:
                    candidates.append(staged)
        search_dirs.extend([mp_tools, Path(meipass)])
    if getattr(sys, "frozen", False):
        exe_dir = Path(sys.executable).resolve().parent
        search_dirs.extend([exe_dir, exe_dir / "tools", exe_dir / "tools" / "presentmon"])

    cwd = Path.cwd()
    search_dirs.extend([cwd, cwd / "tools", cwd / "tools" / "presentmon"])

    for folder in search_dirs:
        if folder.is_dir():
            for match in sorted(folder.glob("PresentMon*.exe")):
                candidates.append(match)
    for name in ("PresentMon.exe", "PresentMon-2.6.1-x64.exe", "PresentMon-2.3.1-x64.exe", "PresentMonConsole.exe"):
        found = shutil.which(name)
        if found:
            candidates.append(Path(found))
    candidates.extend(
        [
            Path(r"C:\Program Files\Intel\PresentMon\PresentMon.exe"),
            Path(r"C:\Program Files\Intel\PresentMon\PresentMonConsole.exe"),
        ]
    )
    for path in candidates:
        if path.is_file():
            return path.resolve()
    return None


class PresentMonCollector:
    """Runs PresentMon.exe in headless stdout mode in a background reader thread."""

    def __init__(
        self,
        exe_path: Optional[str] = None,
        target_process: Optional[str] = None,
    ) -> None:
        self.exe_path = discover_presentmon_exe(exe_path)
        self.target_process = target_process
        self._acc = FrameTimeAccumulator()
        self._proc: Optional[subprocess.Popen] = None
        self._thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()
        self.active = False
        self.detail = "PresentMon.exe not found"

    def start(self) -> bool:
        if self.exe_path is None:
            self.detail = "PresentMon.exe not found (optional — see tools/setup_externals.ps1)"
            return False

        cmd = [
            str(self.exe_path),
            "--output_stdout",
            "--stop_existing_session",
            "--session_name",
            "PerfMonFPS",
        ]
        if self.target_process:
            cmd.extend(["--process_name", self.target_process])

        creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            self._proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
                creationflags=creation_flags,
            )
        except Exception as exc:
            self.detail = f"Failed to start PresentMon ({exc})"
            return False

        self._stop_event.clear()
        self._thread = threading.Thread(target=self._reader_loop, name="PresentMonReader", daemon=True)
        self._thread.start()
        self.active = True
        self.detail = f"PresentMon ({self.exe_path.name})"
        return True

    _IGNORED_APPS = {
        "dwm.exe",
        "explorer.exe",
        "python.exe",
        "pythonw.exe",
        "searchhost.exe",
        "shellexperiencehost.exe",
        "startmenuexperiencehost.exe",
        "textinputhost.exe",
        "lockapp.exe",
        "applicationframehost.exe",
    }

    def _reader_loop(self) -> None:
        proc = self._proc
        if proc is None or proc.stdout is None:
            return
        parser = PresentMonCSVParser()
        fg_pid_cache: Optional[int] = None
        last_fg_check = 0.0
        last_fg_frame_ts = 0.0
        target_lower = self.target_process.lower() if self.target_process else None

        try:
            for raw_line in proc.stdout:
                if self._stop_event.is_set():
                    break
                line = raw_line.strip()
                if not line:
                    continue
                if not parser.ready:
                    parser.parse_header(line)
                    continue

                parsed = parser.parse_row(line)
                if parsed is None:
                    continue
                app, pid, ft_ms = parsed
                app_low = app.lower() if app else ""

                # Filter to target process, or smart foreground/active-game tracking
                if target_lower:
                    if not app_low or target_lower not in app_low:
                        continue
                else:
                    if app_low in self._IGNORED_APPS:
                        continue
                    now = time.monotonic()
                    if now - last_fg_check >= 0.5:
                        fg_pid_cache = get_foreground_pid()
                        last_fg_check = now
                    if fg_pid_cache and pid:
                        if pid == fg_pid_cache:
                            last_fg_frame_ts = now
                        elif (now - last_fg_frame_ts) < 2.0:
                            # Foreground window is actively presenting frames; ignore background apps
                            continue
                        # Otherwise, foreground window is NOT presenting (e.g. user clicked PerfMon
                        # on a second monitor while game runs borderless) -> allow active 3D app through

                self._acc.add_frame(ft_ms, process_name=app, pid=pid)
        except Exception:
            pass
        finally:
            if not self._stop_event.is_set():
                err_text = ""
                if proc.stderr:
                    try:
                        err_text = proc.stderr.read().strip()
                    except Exception:
                        err_text = ""
                low_err = err_text.lower()
                if "access denied" in low_err or "administrative" in low_err or "performance log users" in low_err:
                    short_err = "Run as Administrator (ETW access denied)"
                elif err_text:
                    short_err = err_text.splitlines()[-1][:80]
                else:
                    short_err = "exited (check Admin rights)"
                self.active = False
                self.detail = f"PresentMon: {short_err}"

    def snapshot(self) -> FPSSnapshot:
        return self._acc.snapshot(source="presentmon")

    def close(self) -> None:
        self._stop_event.set()
        if self._proc is not None:
            proc = self._proc
            self._proc = None
            try:
                proc.terminate()
                proc.wait(timeout=1.5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
            for stream in (proc.stdout, proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except Exception:
                        pass
        self.active = False


# ---------------------------------------------------------------------------
# Option B: RTSS Shared Memory (RTSSSharedMemoryV2) Reader
# ---------------------------------------------------------------------------

RTSS_SIGNATURE = 0x52545353  # 'RTSS'
FILE_MAP_READ = 0x0004


def parse_rtss_shared_memory_buffer(
    raw: bytes,
    preferred_pid: Optional[int] = None,
    target_process: Optional[str] = None,
) -> Optional[Tuple[str, int, float, Optional[float]]]:
    """Parse an RTSSSharedMemoryV2 byte buffer.

    Returns (process_name, pid, frame_time_ms, avg_fps) for the best active 3D app,
    or None if no active app entry is present.
    """
    if len(raw) < 36:
        return None
    sig, ver, entry_size, arr_offset, arr_size = struct.unpack_from("<5I", raw, 0)
    if sig != RTSS_SIGNATURE or ver < 0x00020000:
        return None
    if entry_size < 284 or arr_size == 0 or arr_size > 2048:
        return None

    target_lower = target_process.lower() if target_process else None
    best_candidate: Optional[Tuple[int, str, int, float, Optional[float]]] = None

    for idx in range(arr_size):
        base = arr_offset + idx * entry_size
        if base + 284 > len(raw):
            break
        pid = struct.unpack_from("<I", raw, base)[0]
        if pid == 0:
            continue

        raw_name = raw[base + 4 : base + 264]
        name_bytes = raw_name.split(b"\x00", 1)[0]
        full_name = name_bytes.decode("mbcs", errors="ignore") if os.name == "nt" else name_bytes.decode("utf-8", errors="ignore")
        exe_name = os.path.basename(full_name) if full_name else f"PID {pid}"

        _flags, time0, time1, frames, frame_time_us = struct.unpack_from("<5I", raw, base + 264)
        if frame_time_us == 0 and frames == 0:
            continue

        avg_fps: Optional[float] = None
        if time1 > time0 and frames > 0:
            avg_fps = (frames * 1000.0) / float(time1 - time0)

        ft_ms = frame_time_us / 1000.0 if frame_time_us > 0 else (1000.0 / avg_fps if avg_fps else 0.0)
        if not (0.2 <= ft_ms <= 5000.0):
            continue

        if target_lower and target_lower not in exe_name.lower():
            continue

        # Priority: exact foreground PID > most recent timestamp (time1)
        priority = 1 if (preferred_pid and pid == preferred_pid) else 0
        rank = priority * 10_000_000_000 + time1
        if best_candidate is None or rank > best_candidate[0]:
            best_candidate = (rank, exe_name, pid, ft_ms, avg_fps)

    if best_candidate is None:
        return None
    _, exe_name, pid, ft_ms, avg_fps = best_candidate
    return (exe_name, pid, ft_ms, avg_fps)


class RTSSCollector:
    """Reads live FPS and frame times from RTSSSharedMemoryV2 via Win32 OpenFileMapping."""

    def __init__(self, target_process: Optional[str] = None, sample_hz: float = 40.0) -> None:
        self.target_process = target_process
        self._sample_interval = 1.0 / max(10.0, sample_hz)
        self._acc = FrameTimeAccumulator()
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.active = False
        self.detail = "RTSSSharedMemoryV2 not detected"
        self._kernel32 = None

    def _read_shared_memory_once(self) -> Optional[bytes]:
        if os.name != "nt":
            return None
        try:
            if self._kernel32 is None:
                k32 = ctypes.WinDLL("kernel32", use_last_error=True)
                k32.OpenFileMappingW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
                k32.OpenFileMappingW.restype = wintypes.HANDLE
                k32.MapViewOfFile.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, ctypes.c_size_t]
                k32.MapViewOfFile.restype = ctypes.c_void_p
                k32.UnmapViewOfFile.argtypes = [ctypes.c_void_p]
                k32.UnmapViewOfFile.restype = wintypes.BOOL
                k32.CloseHandle.argtypes = [wintypes.HANDLE]
                k32.CloseHandle.restype = wintypes.BOOL
                self._kernel32 = k32

            h_map = self._kernel32.OpenFileMappingW(FILE_MAP_READ, False, "RTSSSharedMemoryV2")
            if not h_map:
                return None
            try:
                # Map header first to learn exact total size
                p_hdr = self._kernel32.MapViewOfFile(h_map, FILE_MAP_READ, 0, 0, 36)
                if not p_hdr:
                    return None
                try:
                    hdr = ctypes.string_at(p_hdr, 36)
                finally:
                    self._kernel32.UnmapViewOfFile(p_hdr)

                sig, ver, entry_size, arr_offset, arr_size = struct.unpack_from("<5I", hdr, 0)
                if sig != RTSS_SIGNATURE or ver < 0x00020000:
                    return None
                total_bytes = min(arr_offset + entry_size * arr_size, 8 * 1024 * 1024)
                p_all = self._kernel32.MapViewOfFile(h_map, FILE_MAP_READ, 0, 0, total_bytes)
                if not p_all:
                    return None
                try:
                    return ctypes.string_at(p_all, total_bytes)
                finally:
                    self._kernel32.UnmapViewOfFile(p_all)
            finally:
                self._kernel32.CloseHandle(h_map)
        except Exception:
            return None

    def probe(self) -> bool:
        return self._read_shared_memory_once() is not None

    def start(self) -> bool:
        if not self.probe():
            self.detail = "RTSS not running (RTSSSharedMemoryV2 unavailable)"
            return False
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._poll_loop, name="RTSSReader", daemon=True)
        self._thread.start()
        self.active = True
        self.detail = "RTSSSharedMemoryV2 active"
        return True

    def _poll_loop(self) -> None:
        while not self._stop_event.is_set():
            raw = self._read_shared_memory_once()
            if raw is not None:
                fg_pid = get_foreground_pid()
                parsed = parse_rtss_shared_memory_buffer(
                    raw, preferred_pid=fg_pid, target_process=self.target_process
                )
                if parsed is not None:
                    exe_name, pid, ft_ms, _avg_fps = parsed
                    self._acc.add_frame(ft_ms, process_name=exe_name, pid=pid)
            self._stop_event.wait(self._sample_interval)

    def snapshot(self) -> FPSSnapshot:
        return self._acc.snapshot(source="rtss")

    def close(self) -> None:
        self._stop_event.set()
        self.active = False


# ---------------------------------------------------------------------------
# Unified FPS Collector Manager
# ---------------------------------------------------------------------------

class FPSCollectorManager:
    """Automatically selects and manages PresentMon or RTSS (with hot-detection for RTSS)."""

    def __init__(
        self,
        preferred_source: str = "auto",
        presentmon_path: Optional[str] = None,
        target_process: Optional[str] = None,
    ) -> None:
        self._preferred = preferred_source.lower()
        self._presentmon_path = presentmon_path
        self._target_process = target_process
        self._pm: Optional[PresentMonCollector] = None
        self._rtss: Optional[RTSSCollector] = None
        self.backend = "None"
        self.detail = "No FPS source active"
        self._last_rtss_probe = 0.0
        self._init_source()

    def _init_source(self) -> None:
        if self._preferred == "none":
            self.backend = "Disabled"
            self.detail = "Disabled by config"
            return

        if self._preferred in ("auto", "presentmon"):
            pm = PresentMonCollector(self._presentmon_path, self._target_process)
            if pm.start():
                self._pm = pm
                self.backend = "PresentMon"
                self.detail = pm.detail
                return
            self.detail = pm.detail

        if self._preferred in ("auto", "rtss"):
            rtss = RTSSCollector(self._target_process)
            if rtss.start():
                self._rtss = rtss
                self.backend = "RTSS"
                self.detail = rtss.detail
                return
            if self._preferred == "rtss":
                self.detail = rtss.detail
            else:
                self.detail = "Waiting for PresentMon.exe or RTSS (auto-detecting RTSS)"

    def collect(self) -> FPSSnapshot:
        if self._pm:
            if self._pm.active:
                return self._pm.snapshot()
            # Surface PresentMon exit/error detail immediately
            self.backend = "PresentMon (Error)"
            self.detail = self._pm.detail
        if self._rtss and self._rtss.active:
            return self._rtss.snapshot()

        # Hot-detect RTSS if the user launches MSI Afterburner / RTSS later
        if self._preferred in ("auto", "rtss"):
            now = time.monotonic()
            if now - self._last_rtss_probe >= 5.0:
                self._last_rtss_probe = now
                rtss = RTSSCollector(self._target_process)
                if rtss.start():
                    self._rtss = rtss
                    self.backend = "RTSS"
                    self.detail = rtss.detail
                    return rtss.snapshot()
        return FPSSnapshot(source="none")

    def close(self) -> None:
        if self._pm:
            self._pm.close()
            self._pm = None
        if self._rtss:
            self._rtss.close()
            self._rtss = None
