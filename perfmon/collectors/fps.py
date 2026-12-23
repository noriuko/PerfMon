"""Anti-cheat-safe external Game FPS & Frame-Time collectors.

Supports two zero-injection Windows sources:
  Option A: Intel PresentMon CLI (ETW-based, supports DX9/11/12, Vulkan, OpenGL).
            Handles both PresentMon 1.x (MsBetweenPresents) and 2.x (FrameTime) CSV schemas,
            plus optional CPUBusy / GPUBusy / Dropped columns.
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
from typing import Deque, Dict, Iterable, List, Optional, Set, Tuple

from ..core.io_utils import log_exception
from ..core.runtime_tools import stage_bundled_file
from ..models import FPSSnapshot
from ._shm import FILE_MAP_READ, create_shm_kernel32, get_mapped_region_size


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
    """Thread-safe rolling accumulator for raw per-frame times (ms) with per-process reset."""

    def __init__(self, window_seconds: float = 10.0, max_frames: int = 4000) -> None:
        self._lock = threading.Lock()
        self._window_seconds = window_seconds
        self._rolling: Deque[Tuple[float, float]] = deque(maxlen=max_frames)
        self._since_last_poll: Deque[float] = deque(maxlen=2000)
        self._cpu_busy_recent: List[float] = []
        self._gpu_busy_recent: List[float] = []
        self._dropped_recent: int = 0
        self._last_process_name: Optional[str] = None
        self._last_pid: Optional[int] = None
        self._last_frame_ts: float = 0.0
        # Cache 1%/0.1% low sort when rolling buffer is large
        self._last_tail_calc_ts: float = 0.0
        self._cached_mean_all: Optional[float] = None
        self._cached_low_1pct_ft: Optional[float] = None
        self._cached_low_0_1pct_ft: Optional[float] = None

    def _reset_locked(self) -> None:
        self._rolling.clear()
        self._since_last_poll.clear()
        self._cpu_busy_recent.clear()
        self._gpu_busy_recent.clear()
        self._dropped_recent = 0
        self._last_tail_calc_ts = 0.0
        self._cached_mean_all = None
        self._cached_low_1pct_ft = None
        self._cached_low_0_1pct_ft = None

    def add_frame(
        self,
        frame_time_ms: float,
        process_name: Optional[str] = None,
        pid: Optional[int] = None,
        ts: Optional[float] = None,
        cpu_busy_ms: Optional[float] = None,
        gpu_busy_ms: Optional[float] = None,
        dropped: bool = False,
    ) -> None:
        if not (0.2 <= frame_time_ms <= 5000.0):
            return
        now = ts if ts is not None else time.monotonic()
        with self._lock:
            # Prevent blending frame times when switching games/apps
            switched_pid = (pid is not None and self._last_pid is not None and pid != self._last_pid)
            switched_name = (
                pid is None
                and process_name
                and self._last_process_name
                and process_name.lower() != self._last_process_name.lower()
            )
            if switched_pid or switched_name:
                self._reset_locked()

            self._rolling.append((now, frame_time_ms))
            self._since_last_poll.append(frame_time_ms)
            if cpu_busy_ms is not None and math.isfinite(cpu_busy_ms) and cpu_busy_ms >= 0.0:
                if len(self._cpu_busy_recent) < 2000:
                    self._cpu_busy_recent.append(cpu_busy_ms)
            if gpu_busy_ms is not None and math.isfinite(gpu_busy_ms) and gpu_busy_ms >= 0.0:
                if len(self._gpu_busy_recent) < 2000:
                    self._gpu_busy_recent.append(gpu_busy_ms)
            if dropped:
                self._dropped_recent += 1

            if process_name:
                self._last_process_name = process_name
            if pid is not None:
                self._last_pid = pid
            self._last_frame_ts = now

    def snapshot(self, source: str, stale_timeout_sec: float = 2.5, now: Optional[float] = None) -> FPSSnapshot:
        cur_now = now if now is not None else time.monotonic()
        cutoff = cur_now - self._window_seconds
        with self._lock:
            while self._rolling and self._rolling[0][0] < cutoff:
                self._rolling.popleft()

            recent = list(self._since_last_poll)
            self._since_last_poll.clear()
            cpu_busys = self._cpu_busy_recent
            gpu_busys = self._gpu_busy_recent
            self._cpu_busy_recent = []
            self._gpu_busy_recent = []
            dropped_count = self._dropped_recent
            self._dropped_recent = 0

            if not self._rolling or (cur_now - self._last_frame_ts) > stale_timeout_sec:
                return FPSSnapshot(source=source)

            proc = self._last_process_name
            pid = self._last_pid
            need_tail_sort = (
                self._cached_low_1pct_ft is None
                or len(self._rolling) <= 200
                or (cur_now - self._last_tail_calc_ts) >= 0.5
            )
            all_fts = [ft for _, ft in self._rolling] if need_tail_sort else None
            cached_mean = self._cached_mean_all
            cached_1pct = self._cached_low_1pct_ft
            cached_0_1pct = self._cached_low_0_1pct_ft

        if all_fts is not None:
            sorted_fts = sorted(all_fts)
            mean_all = sum(all_fts) / len(all_fts)
            low_1pct_ft = _slowest_tail_mean(sorted_fts, 0.01)
            low_0_1pct_ft = _slowest_tail_mean(sorted_fts, 0.001)
            with self._lock:
                self._last_tail_calc_ts = cur_now
                self._cached_mean_all = mean_all
                self._cached_low_1pct_ft = low_1pct_ft
                self._cached_low_0_1pct_ft = low_0_1pct_ft
        else:
            mean_all = cached_mean or 0.0
            low_1pct_ft = cached_1pct or mean_all
            low_0_1pct_ft = cached_0_1pct or mean_all

        if recent:
            window_mean = sum(recent) / len(recent)
            window_max: Optional[float] = round(max(recent), 2)
            count = len(recent)
        else:
            # No new frames completed in this poll window -> avoid repeating a stale spike as max_frame_time_ms
            window_mean = mean_all
            window_max = None
            count = 0

        avg_cpu_busy = round(sum(cpu_busys) / len(cpu_busys), 2) if cpu_busys else None
        avg_gpu_busy = round(sum(gpu_busys) / len(gpu_busys), 2) if gpu_busys else None

        return FPSSnapshot(
            source=source,
            process_name=proc,
            process_id=pid,
            fps=round(1000.0 / window_mean, 1) if window_mean > 0 else None,
            fps_avg=round(1000.0 / mean_all, 1) if mean_all > 0 else None,
            fps_1pct_low=round(1000.0 / low_1pct_ft, 1) if low_1pct_ft > 0 else None,
            fps_0_1pct_low=round(1000.0 / low_0_1pct_ft, 1) if low_0_1pct_ft > 0 else None,
            frame_time_ms=round(window_mean, 2) if window_mean > 0 else None,
            max_frame_time_ms=window_max,
            sample_count=count,
            raw_frame_times_ms=recent,
            cpu_busy_ms=avg_cpu_busy,
            gpu_busy_ms=avg_gpu_busy,
            dropped_frames=dropped_count,
        )


# ---------------------------------------------------------------------------
# Option A: Intel PresentMon CLI CSV Parser & Collector
# ---------------------------------------------------------------------------

def _split_csv_fast(line: str) -> List[str]:
    """Fast-path CSV splitter avoiding csv.reader allocations on unquoted PresentMon rows."""
    if '"' not in line:
        return line.split(",")
    return next(csv.reader([line]), [])


def _opt_float_col(row: List[str], idx: Optional[int]) -> Optional[float]:
    if idx is None or idx >= len(row):
        return None
    raw = row[idx].strip()
    if not raw or raw == "NA":
        return None
    try:
        val = float(raw)
        return val if math.isfinite(val) else None
    except ValueError:
        return None


class PresentMonCSVParser:
    """Parses PresentMon 1.x and 2.x CSV header and data rows."""

    def __init__(self) -> None:
        self.col_app: Optional[int] = None
        self.col_pid: Optional[int] = None
        self.col_ft: Optional[int] = None
        self.col_cpu_busy: Optional[int] = None
        self.col_gpu_busy: Optional[int] = None
        self.col_dropped: Optional[int] = None
        self.ready = False

    def parse_header(self, line: str) -> bool:
        row = _split_csv_fast(line)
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
        self.col_cpu_busy = cols.get("cpubusy")
        self.col_gpu_busy = cols.get("gpubusy") or cols.get("gputime")
        self.col_dropped = cols.get("dropped")
        self.ready = True
        return True

    def extract_app_fast(self, line: str) -> Optional[str]:
        """Extract the Application column without splitting/parsing numeric fields."""
        if not self.ready or self.col_app is None:
            return None
        if self.col_app == 0 and not line.startswith('"'):
            comma = line.find(",")
            return (line[:comma] if comma != -1 else line).strip() or None
        row = _split_csv_fast(line)
        if self.col_app < len(row):
            return row[self.col_app].strip() or None
        return None

    def parse_row_ext(
        self, line: str
    ) -> Optional[Tuple[Optional[str], Optional[int], float, Optional[float], Optional[float], bool]]:
        if not self.ready or self.col_ft is None:
            return None
        row = _split_csv_fast(line)
        if len(row) <= self.col_ft:
            return None
        try:
            ft_ms = float(row[self.col_ft])
        except ValueError:
            return None
        if not math.isfinite(ft_ms):
            return None
        app = row[self.col_app].strip() if (self.col_app is not None and self.col_app < len(row)) else None
        pid: Optional[int] = None
        if self.col_pid is not None and self.col_pid < len(row):
            try:
                pid = int(row[self.col_pid])
            except ValueError:
                pid = None
        cpu_busy = _opt_float_col(row, self.col_cpu_busy)
        gpu_busy = _opt_float_col(row, self.col_gpu_busy)
        dropped = False
        if self.col_dropped is not None and self.col_dropped < len(row):
            d_raw = row[self.col_dropped].strip().lower()
            dropped = d_raw in ("1", "true")
        return (app, pid, ft_ms, cpu_busy, gpu_busy, dropped)

    def parse_row(self, line: str) -> Optional[Tuple[Optional[str], Optional[int], float]]:
        ext = self.parse_row_ext(line)
        if ext is None:
            return None
        return (ext[0], ext[1], ext[2])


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

    _IGNORED_APPS: Set[str] = {
        "dwm.exe",
        "explorer.exe",
        "python.exe",
        "pythonw.exe",
        "perfmon.exe",
        "searchhost.exe",
        "shellexperiencehost.exe",
        "startmenuexperiencehost.exe",
        "textinputhost.exe",
        "lockapp.exe",
        "applicationframehost.exe",
        "msedgewebview2.exe",
        "antigravity.exe",
        "chrome.exe",
        "msedge.exe",
        "firefox.exe",
        "brave.exe",
        "opera.exe",
        "discord.exe",
        "slack.exe",
        "teams.exe",
        "ms-teams.exe",
        "spotify.exe",
        "code.exe",
        "devenv.exe",
        "windowsterminal.exe",
        "wt.exe",
        "powershell.exe",
        "cmd.exe",
        "notepad.exe",
        "conhost.exe",
    }

    def __init__(
        self,
        exe_path: Optional[str] = None,
        target_process: Optional[str] = None,
        extra_ignored_apps: Optional[Iterable[str]] = None,
    ) -> None:
        self.exe_path = discover_presentmon_exe(exe_path)
        self.target_process = target_process
        self._ignored_apps: Set[str] = set(self._IGNORED_APPS)
        if extra_ignored_apps:
            for item in extra_ignored_apps:
                low = str(item).strip().lower()
                if low:
                    self._ignored_apps.add(low)
        self._acc = FrameTimeAccumulator()
        self._proc: Optional[subprocess.Popen] = None
        self._thread: Optional[threading.Thread] = None
        self._stderr_thread: Optional[threading.Thread] = None
        self._stderr_lines: Deque[str] = deque(maxlen=32)
        self._stop_event = threading.Event()
        self.active = False
        self.detail = "PresentMon.exe not found"

    def _build_command(self) -> List[str]:
        assert self.exe_path is not None
        cmd = [
            str(self.exe_path),
            "--output_stdout",
            "--stop_existing_session",
            "--session_name",
            "PerfMonFPS",
            "--no_console_stats",
            "--no_track_display",
            "--no_track_input",
        ]
        if self.target_process:
            cmd.extend(["--process_name", self.target_process])
        else:
            for app in sorted(self._ignored_apps):
                cmd.extend(["--exclude", app])
        return cmd

    def start(self) -> bool:
        if self.exe_path is None:
            self.detail = "PresentMon.exe not found (optional — see tools/setup_externals.ps1)"
            return False

        cmd = self._build_command()

        creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            self._proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                creationflags=creation_flags,
            )
        except Exception as exc:
            self.detail = f"Failed to start PresentMon ({exc})"
            log_exception("PresentMonCollector.start", exc)
            return False

        self._stderr_lines.clear()
        self._stop_event.clear()
        self._stderr_thread = threading.Thread(
            target=self._drain_stderr_loop, name="PresentMonStderr", daemon=True
        )
        self._stderr_thread.start()
        self._thread = threading.Thread(target=self._reader_loop, name="PresentMonReader", daemon=True)
        self._thread.start()
        self.active = True
        self.detail = f"PresentMon ({self.exe_path.name})"
        return True

    def _drain_stderr_loop(self) -> None:
        proc = self._proc
        if proc is None or proc.stderr is None:
            return
        try:
            for raw_line in proc.stderr:
                line = raw_line.strip()
                if line:
                    self._stderr_lines.append(line)
        except Exception:
            pass

    def _reader_loop(self) -> None:
        proc = self._proc
        if proc is None or proc.stdout is None:
            return
        parser = PresentMonCSVParser()
        fg_pid_cache: Optional[int] = None
        last_fg_check = 0.0
        last_fg_frame_ts = 0.0
        target_lower = self.target_process.strip().lower() if self.target_process else None
        target_exact = bool(target_lower and target_lower.endswith(".exe"))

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

                if parser.col_app is not None:
                    fast_app = parser.extract_app_fast(line)
                    fast_low = fast_app.lower() if fast_app else ""
                    if target_lower:
                        if not fast_low:
                            continue
                        if target_exact:
                            if fast_low != target_lower:
                                continue
                        elif target_lower not in fast_low:
                            continue
                    elif fast_low in self._ignored_apps:
                        continue

                parsed = parser.parse_row_ext(line)
                if parsed is None:
                    continue
                app, pid, ft_ms, cpu_busy, gpu_busy, dropped = parsed
                app_low = app.lower() if app else ""

                # Filter to target process, or smart foreground/active-game tracking
                if target_lower:
                    if not app_low:
                        continue
                    if target_exact:
                        if app_low != target_lower:
                            continue
                    elif target_lower not in app_low:
                        continue
                else:
                    if app_low in self._ignored_apps:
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
                        # Otherwise foreground window is NOT presenting (e.g. user clicked PerfMon
                        # on a second monitor while game runs borderless) -> allow active 3D app through

                self._acc.add_frame(
                    ft_ms,
                    process_name=app,
                    pid=pid,
                    cpu_busy_ms=cpu_busy,
                    gpu_busy_ms=gpu_busy,
                    dropped=dropped,
                )
        except Exception as exc:
            if not self._stop_event.is_set():
                log_exception("PresentMonCollector._reader_loop", exc)
        finally:
            if not self._stop_event.is_set():
                err_text = "\n".join(self._stderr_lines).strip()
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
        proc = self._proc
        self._proc = None
        if proc is not None:
            try:
                proc.terminate()
                proc.wait(timeout=1.5)
            except Exception:
                try:
                    proc.kill()
                    proc.wait(timeout=1.0)
                except Exception:
                    pass
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        if self._stderr_thread is not None and self._stderr_thread.is_alive():
            self._stderr_thread.join(timeout=0.5)
        self._thread = None
        self._stderr_thread = None
        if proc is not None:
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
    if arr_offset < 36 or entry_size < 284 or arr_size == 0 or arr_size > 2048:
        return None

    target_lower = target_process.strip().lower() if target_process else None
    best_candidate: Optional[Tuple[int, int, str, int, float, Optional[float]]] = None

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

        dt_ms = (time1 - time0) & 0xFFFFFFFF
        avg_fps: Optional[float] = None
        if 0 < dt_ms < 0x80000000 and frames > 0:
            avg_fps = (frames * 1000.0) / float(dt_ms)

        ft_ms = frame_time_us / 1000.0 if frame_time_us > 0 else (1000.0 / avg_fps if avg_fps else 0.0)
        if not (0.2 <= ft_ms <= 5000.0):
            continue

        if target_lower and target_lower not in exe_name.lower():
            continue

        # Priority: exact foreground PID > most recent timestamp (wrap-safe)
        priority = 1 if (preferred_pid and pid == preferred_pid) else 0
        if best_candidate is None:
            best_candidate = (priority, time1, exe_name, pid, ft_ms, avg_fps)
        else:
            b_pri, b_t1 = best_candidate[0], best_candidate[1]
            newer = ((time1 - b_t1) & 0xFFFFFFFF) < 0x80000000 and time1 != b_t1
            if priority > b_pri or (priority == b_pri and newer):
                best_candidate = (priority, time1, exe_name, pid, ft_ms, avg_fps)

    if best_candidate is None:
        return None
    _, _, exe_name, pid, ft_ms, avg_fps = best_candidate
    return (exe_name, pid, ft_ms, avg_fps)


class RTSSCollector:
    """Reads live FPS and frame times from RTSSSharedMemoryV2 via a cached Win32 mapping."""

    def __init__(self, target_process: Optional[str] = None, sample_hz: float = 40.0) -> None:
        self.target_process = target_process
        self._sample_interval = 1.0 / max(10.0, sample_hz)
        self._idle_interval = 0.25
        self._acc = FrameTimeAccumulator()
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.active = False
        self.detail = "RTSSSharedMemoryV2 not detected"
        self._kernel32 = None
        self._h_map = None
        self._p_map: Optional[int] = None
        self._map_size: int = 0
        self._last_seen_by_pid: Dict[int, Tuple[int, int]] = {}
        self._fg_pid_cache: Optional[int] = None
        self._last_fg_check: float = 0.0
        self._last_app_slot: Optional[int] = None
        self._last_full_scan: float = 0.0
        self._last_active_ts: float = 0.0

    def _ensure_mapping(self) -> bool:
        if os.name != "nt":
            return False
        if self._kernel32 is None:
            self._kernel32 = create_shm_kernel32()
        k32 = self._kernel32
        if k32 is None:
            return False
        if self._h_map and self._p_map:
            return True

        self._close_mapping()
        h_map = k32.OpenFileMappingW(FILE_MAP_READ, False, "RTSSSharedMemoryV2")
        if not h_map:
            return False
        p_map = k32.MapViewOfFile(h_map, FILE_MAP_READ, 0, 0, 0)
        if not p_map:
            k32.CloseHandle(h_map)
            return False
        region_sz = get_mapped_region_size(k32, p_map)
        if region_sz < 36:
            k32.UnmapViewOfFile(p_map)
            k32.CloseHandle(h_map)
            return False
        self._h_map = h_map
        self._p_map = p_map
        self._map_size = region_sz
        return True

    def _close_mapping(self) -> None:
        k32 = self._kernel32
        if k32 is not None:
            if self._p_map:
                try:
                    k32.UnmapViewOfFile(self._p_map)
                except Exception:
                    pass
            if self._h_map:
                try:
                    k32.CloseHandle(self._h_map)
                except Exception:
                    pass
        self._p_map = None
        self._h_map = None
        self._map_size = 0
        self._last_app_slot = None
        self._last_full_scan = 0.0

    def _read_rtss_slot(
        self, p_map: int, map_sz: int, arr_offset: int, entry_size: int, idx: int, target_lower: Optional[str]
    ) -> Optional[Tuple[int, str, int, float, int, int]]:
        off = arr_offset + idx * entry_size
        if off + 284 > map_sz:
            return None
        base = p_map + off
        pid = ctypes.c_uint32.from_address(base).value
        if pid == 0:
            return None
        _flags, time0, time1, frames, frame_time_us = struct.unpack_from(
            "<5I", ctypes.string_at(base + 264, 20), 0
        )
        if frame_time_us == 0 and frames == 0:
            return None
        dt_ms = (time1 - time0) & 0xFFFFFFFF
        avg_fps = (frames * 1000.0) / float(dt_ms) if (0 < dt_ms < 0x80000000 and frames > 0) else None
        ft_ms = frame_time_us / 1000.0 if frame_time_us > 0 else (1000.0 / avg_fps if avg_fps else 0.0)
        if not (0.2 <= ft_ms <= 5000.0):
            return None

        raw_name = ctypes.string_at(base + 4, 260).split(b"\x00", 1)[0]
        full_name = raw_name.decode("mbcs", errors="ignore") if os.name == "nt" else raw_name.decode("utf-8", errors="ignore")
        exe_name = os.path.basename(full_name) if full_name else f"PID {pid}"
        if target_lower and target_lower not in exe_name.lower():
            return None
        return (time1, exe_name, pid, ft_ms, time1, frames)

    def _read_active_app_in_place(
        self, preferred_pid: Optional[int]
    ) -> Optional[Tuple[str, int, float, int, int]]:
        """Read active app entry directly from cached mapped view without copying MBs of SHM."""
        if not self._ensure_mapping() or not self._p_map:
            return None
        try:
            p_map = self._p_map
            map_sz = self._map_size
            hdr = ctypes.string_at(p_map, 36)
            sig, ver, entry_size, arr_offset, arr_size = struct.unpack_from("<5I", hdr, 0)
            if sig != RTSS_SIGNATURE or ver < 0x00020000:
                self._close_mapping()
                return None
            if arr_offset < 36 or entry_size < 284 or arr_size == 0 or arr_size > 2048:
                return None

            target_lower = self.target_process.strip().lower() if self.target_process else None
            now_mono = time.monotonic()

            # Fast path: re-check the last active slot before scanning all arr_size entries
            if (
                self._last_app_slot is not None
                and 0 <= self._last_app_slot < arr_size
                and (now_mono - self._last_full_scan) < 0.5
            ):
                fast = self._read_rtss_slot(p_map, map_sz, arr_offset, entry_size, self._last_app_slot, target_lower)
                if fast is not None:
                    _t1, exe_name, pid, ft_ms, time1, frames = fast
                    if not preferred_pid or pid == preferred_pid:
                        return (exe_name, pid, ft_ms, time1, frames)

            self._last_full_scan = now_mono
            best: Optional[Tuple[int, int, str, int, float, int, int, int]] = None

            for idx in range(arr_size):
                off = arr_offset + idx * entry_size
                if off + 284 > map_sz:
                    break
                entry = self._read_rtss_slot(p_map, map_sz, arr_offset, entry_size, idx, target_lower)
                if entry is None:
                    continue
                time1, exe_name, pid, ft_ms, _t1_dup, frames = entry
                priority = 1 if (preferred_pid and pid == preferred_pid) else 0
                if best is None:
                    best = (priority, time1, exe_name, pid, ft_ms, time1, frames, idx)
                else:
                    b_pri, b_t1 = best[0], best[1]
                    newer = ((time1 - b_t1) & 0xFFFFFFFF) < 0x80000000 and time1 != b_t1
                    if priority > b_pri or (priority == b_pri and newer):
                        best = (priority, time1, exe_name, pid, ft_ms, time1, frames, idx)

            if best is None:
                self._last_app_slot = None
                return None
            _, _, exe_name, pid, ft_ms, time1, frames, best_idx = best
            self._last_app_slot = best_idx
            return (exe_name, pid, ft_ms, time1, frames)
        except Exception as exc:
            log_exception("RTSSCollector._read_active_app_in_place", exc)
            self._close_mapping()
            return None

    def probe(self) -> bool:
        if not self._ensure_mapping() or not self._p_map:
            return False
        try:
            sig, ver = struct.unpack_from("<2I", ctypes.string_at(self._p_map, 8), 0)
            ok = (sig == RTSS_SIGNATURE and ver >= 0x00020000)
            if not ok:
                self._close_mapping()
            return ok
        except Exception:
            self._close_mapping()
            return False

    def start(self) -> bool:
        if not self.probe():
            self.detail = "RTSS not running (RTSSSharedMemoryV2 unavailable)"
            return False
        self._stop_event.clear()
        self._last_seen_by_pid.clear()
        self._thread = threading.Thread(target=self._poll_loop, name="RTSSReader", daemon=True)
        self._thread.start()
        self.active = True
        self.detail = "RTSSSharedMemoryV2 active"
        return True

    def _poll_loop(self) -> None:
        while not self._stop_event.is_set():
            now = time.monotonic()
            if now - self._last_fg_check >= 0.25:
                self._fg_pid_cache = get_foreground_pid()
                self._last_fg_check = now

            parsed = self._read_active_app_in_place(preferred_pid=self._fg_pid_cache)
            if parsed is not None:
                exe_name, pid, ft_ms, time1, frames = parsed
                # Deduplicate: only add a frame sample when RTSS actually advances time1/frames
                prev = self._last_seen_by_pid.get(pid)
                marker = (time1, frames)
                if prev != marker:
                    self._last_active_ts = now
                    self._last_seen_by_pid[pid] = marker
                    if len(self._last_seen_by_pid) > 64:
                        self._last_seen_by_pid.clear()
                        self._last_seen_by_pid[pid] = marker
                    self._acc.add_frame(ft_ms, process_name=exe_name, pid=pid, ts=now)
            wait_sec = self._sample_interval if (now - self._last_active_ts) < 2.0 else self._idle_interval
            self._stop_event.wait(wait_sec)

    def snapshot(self) -> FPSSnapshot:
        return self._acc.snapshot(source="rtss")

    def close(self) -> None:
        self._stop_event.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=1.5)
        self._thread = None
        self._close_mapping()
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
        extra_ignored_apps: Optional[Iterable[str]] = None,
    ) -> None:
        self._preferred = preferred_source.lower()
        self._presentmon_path = presentmon_path
        self._target_process = target_process
        self._extra_ignored_apps = list(extra_ignored_apps) if extra_ignored_apps else []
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
            pm = PresentMonCollector(
                self._presentmon_path,
                self._target_process,
                extra_ignored_apps=self._extra_ignored_apps,
            )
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
