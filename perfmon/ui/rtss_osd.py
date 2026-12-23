"""On-demand RivaTuner Statistics Server (RTSS) Full-Screen OSD controller & shared memory writer.

Writes PerfMon's selected overlay metrics directly into RTSSSharedMemoryV2 per the
official RTSS SDK (FILE_MAP_ALL_ACCESS, surgical slot writes, dwBusy locking for
v2.14+, szOSDEx for v2.7+, and properly closed <C> color tags) so RTSS renders
inside Exclusive Fullscreen (FSE) games. Starts RTSS.exe only when Full-Screen
Mode is enabled, and cleanly stops it when disabled or when PerfMon closes.
"""

from __future__ import annotations

import ctypes
import os
import struct
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable, List, Optional

import psutil

from ..collectors._shm import (
    FILE_MAP_ALL_ACCESS,
    FILE_MAP_READ,
    create_shm_kernel32,
    get_mapped_region_size,
)
from ..config import DetectionThresholds, OverlayConfig
from ..core.runtime_tools import stage_bundled_dir
from ..models import Severity, SpikeCause, SpikeEvent, TelemetrySample


RTSS_SIGNATURE = 0x52545353  # 'RTSS'
RTSS_OSD_OWNER = b"PerfMonOSD"

# Cozy Atelier palette tags defined once at the head of each RTSS OSD payload
_RTSS_COLOR_PALETTE = "<C0=D97757><C1=7C9A82><C2=D4A359><C3=B86B52><C4=EDE6DC><C5=A89F94>"

_SHORT_CAUSE = {
    SpikeCause.THERMAL_THROTTLE_CPU: "CPU THERMAL",
    SpikeCause.THERMAL_THROTTLE_GPU: "GPU THERMAL",
    SpikeCause.CPU_THREAD_BOTTLENECK: "CPU 1-CORE",
    SpikeCause.RAM_PAGEFILE_THRASHING: "RAM THRASH",
    SpikeCause.GPU_STARVATION_STUTTER: "GPU STALL",
    SpikeCause.GPU_BOTTLENECK: "GPU LIMIT",
    SpikeCause.UNCLASSIFIED_STUTTER: "STUTTER",
}


def format_rtss_osd_text(
    sample: TelemetrySample,
    cfg: OverlayConfig,
    thresholds: DetectionThresholds,
    active_event: Optional[SpikeEvent] = None,
) -> str:
    """Format enabled overlay metrics into RTSS OSD markup text with closed <C> tags."""
    lines: List[str] = []

    # FPS line
    fps_parts: List[str] = []
    ft = sample.fps.max_frame_time_ms or sample.fps.frame_time_ms
    ft_spike = bool(ft is not None and ft >= thresholds.frame_time_abs_min_ms)
    if cfg.show_fps:
        if sample.fps.fps is not None:
            col = "<C3>" if ft_spike else "<C4>"
            fps_parts.append(f"{col}{sample.fps.fps:.0f}<C> <C5>fps<C>")
        else:
            fps_parts.append("<C5>--- fps<C>")
    if cfg.show_fps_avg:
        avg_v = sample.fps.fps_avg if sample.fps.fps_avg is not None else sample.fps.fps
        if avg_v is not None:
            fps_parts.append(f"<C5>AVG<C> <C4>{avg_v:.0f}<C>")
        else:
            fps_parts.append("<C5>AVG ---<C>")
    if cfg.show_fps_1pct:
        if sample.fps.fps_1pct_low is not None:
            col = "<C2>" if sample.fps.fps_1pct_low < 45.0 else "<C4>"
            fps_parts.append(f"<C5>1%<C> {col}{sample.fps.fps_1pct_low:.0f}<C>")
        else:
            fps_parts.append("<C5>1% ---<C>")
    if cfg.show_frame_time:
        if ft is not None:
            col = "<C3>" if ft_spike else "<C4>"
            fps_parts.append(f"{col}{ft:.1f}ms<C>")
        else:
            fps_parts.append("<C5>--.-ms<C>")
    if fps_parts:
        lines.append("<C0>FPS<C>  " + "  ".join(fps_parts))

    # CPU line
    cpu_parts: List[str] = []
    if cfg.show_cpu_load:
        col = "<C2>" if sample.cpu_load_pct >= 88.0 else "<C4>"
        cpu_parts.append(f"{col}{sample.cpu_load_pct:.0f}%<C>")
    if cfg.show_cpu_clock:
        if sample.cpu_clock_mhz:
            cpu_parts.append(f"<C4>{sample.cpu_clock_mhz / 1000.0:.2f}G<C>")
        else:
            cpu_parts.append("<C5>-.--G<C>")
    if cfg.show_cpu_temp:
        if sample.cpu_temp_c is not None:
            col = (
                "<C3>"
                if sample.cpu_temp_c >= thresholds.cpu_thermal_temp_c
                else ("<C2>" if sample.cpu_temp_c >= 78.0 else "<C4>")
            )
            cpu_parts.append(f"{col}{sample.cpu_temp_c:.0f}°C<C>")
        else:
            cpu_parts.append("<C5>--°C<C>")
    if cfg.show_cpu_power:
        if sample.cpu_power_w is not None:
            cpu_parts.append(f"<C4>{sample.cpu_power_w:.0f}W<C>")
        else:
            cpu_parts.append("<C5>--W<C>")
    if cpu_parts:
        lines.append("<C2>CPU<C>  " + "  ".join(cpu_parts))

    # GPU line
    gpu_parts: List[str] = []
    if cfg.show_gpu_load:
        if sample.gpu_load_pct is not None:
            gpu_parts.append(f"<C4>{sample.gpu_load_pct:.0f}%<C>")
        else:
            gpu_parts.append("<C5>--%<C>")
    if cfg.show_gpu_clock:
        if sample.gpu_clock_mhz is not None:
            gpu_parts.append(f"<C4>{sample.gpu_clock_mhz:.0f}M<C>")
        else:
            gpu_parts.append("<C5>----M<C>")
    if cfg.show_gpu_temp:
        if sample.gpu_temp_c is not None:
            col = (
                "<C3>"
                if sample.gpu_temp_c >= thresholds.gpu_thermal_temp_c
                else ("<C2>" if sample.gpu_temp_c >= 78.0 else "<C4>")
            )
            gpu_parts.append(f"{col}{sample.gpu_temp_c:.0f}°C<C>")
        else:
            gpu_parts.append("<C5>--°C<C>")
    if cfg.show_gpu_power:
        if sample.gpu_power_w is not None:
            gpu_parts.append(f"<C4>{sample.gpu_power_w:.0f}W<C>")
        else:
            gpu_parts.append("<C5>--W<C>")
    if gpu_parts:
        lines.append("<C1>GPU<C>  " + "  ".join(gpu_parts))

    # RAM line
    if cfg.show_ram:
        ram_col = (
            "<C3>"
            if sample.ram_used_pct >= thresholds.ram_high_pct
            else ("<C2>" if sample.ram_used_pct >= 82.0 else "<C4>")
        )
        if cfg.layout == "bar":
            lines.append(f"<C5>RAM<C>  {ram_col}{sample.ram_used_pct:.0f}%<C>")
        else:
            lines.append(f"<C5>RAM<C>  {ram_col}{sample.ram_used_pct:.0f}%<C>  <C4>{sample.ram_used_gb:.1f}G<C>")

    # Fallback if user unchecked every metric and spikes
    if not lines and not cfg.show_spikes:
        if sample.fps.fps is not None:
            lines.append(f"<C0>FPS<C>  <C4>{sample.fps.fps:.0f}<C> <C5>fps<C>")
        else:
            lines.append("<C0>FPS<C>  <C5>--- fps<C>")

    # Spike status line
    if cfg.show_spikes:
        if active_event is not None:
            short = _SHORT_CAUSE.get(active_event.cause, "SPIKE")
            col = (
                "<C3>"
                if active_event.severity == Severity.CRITICAL
                else ("<C2>" if active_event.severity == Severity.WARNING else "<C0>")
            )
            ft_s = f" {active_event.frame_time_ms:.0f}ms" if active_event.frame_time_ms is not None else ""
            lines.append(f"{col}SPIKE: {short}{ft_s}<C>")
        else:
            lines.append("<C1>OK<C>")

    sep = " <C5>|<C> " if cfg.layout == "bar" else "\n"
    return _RTSS_COLOR_PALETTE + sep.join(lines)


def _encode_rtss_text(text: str, max_bytes: int) -> bytes:
    """Encode OSD text to cp1252/latin-safe NUL-terminated bytes fitting max_bytes."""
    raw = text.encode("cp1252", errors="replace")
    if len(raw) >= max_bytes:
        raw = raw[: max(0, max_bytes - 1)]
    return raw + b"\x00"


def write_osd_slot_in_buffer(
    buf: bytearray,
    text: str,
    owner: bytes = RTSS_OSD_OWNER,
) -> bool:
    """Claim or update an OSD slot (slots 1..N-1) inside an RTSSSharedMemoryV2 buffer."""
    if len(buf) < 36:
        return False

    (
        sig,
        ver,
        _app_entry_sz,
        _app_arr_off,
        _app_arr_sz,
        osd_entry_sz,
        osd_arr_off,
        osd_arr_sz,
        osd_frame,
    ) = struct.unpack_from("<9I", buf, 0)

    if sig != RTSS_SIGNATURE or ver < 0x00020000:
        return False
    if osd_entry_sz < 512 or osd_arr_sz < 2 or osd_arr_sz > 256:
        return False
    if osd_arr_off + osd_arr_sz * osd_entry_sz > len(buf):
        return False

    owner_clean = owner.split(b"\x00", 1)[0][:255]
    owner_nul = owner_clean + b"\x00"

    target_base: Optional[int] = None
    first_free_base: Optional[int] = None

    # Never touch slot 0 (reserved for RTSS itself); scan slots 1 .. osd_arr_sz - 1
    for idx in range(1, osd_arr_sz):
        base = osd_arr_off + idx * osd_entry_sz
        slot_owner = bytes(buf[base + 256 : base + 512]).split(b"\x00", 1)[0]
        if slot_owner == owner_clean:
            target_base = base
            break
        if not slot_owner and first_free_base is None:
            first_free_base = base

    if target_base is None:
        target_base = first_free_base
    if target_base is None:
        return False

    use_dw_busy = ver >= 0x0002000E and len(buf) >= 40
    if use_dw_busy:
        dw_busy = struct.unpack_from("<i", buf, 36)[0]
        if dw_busy & 1:
            return False
        struct.pack_into("<i", buf, 36, 1)

    try:
        # Write szOSDOwner (256 bytes at base + 256)
        buf[target_base + 256 : target_base + 512] = b"\x00" * 256
        buf[target_base + 256 : target_base + 256 + len(owner_nul)] = owner_nul

        # Write szOSDEx (4096 bytes at base + 512) for RTSS >= 2.7, else szOSD (256 bytes at base + 0)
        if ver >= 0x00020007 and osd_entry_sz >= 512 + 4096:
            buf[target_base : target_base + 256] = b"\x00" * 256
            encoded = _encode_rtss_text(text, 4096)
            buf[target_base + 512 : target_base + 512 + 4096] = b"\x00" * 4096
            buf[target_base + 512 : target_base + 512 + len(encoded)] = encoded
        else:
            encoded = _encode_rtss_text(text, 256)
            buf[target_base : target_base + 256] = b"\x00" * 256
            buf[target_base : target_base + len(encoded)] = encoded
    finally:
        if use_dw_busy:
            struct.pack_into("<i", buf, 36, 0)

    # Increment dwOSDFrame at byte offset 32
    struct.pack_into("<I", buf, 32, (osd_frame + 1) & 0xFFFFFFFF)
    return True


def release_osd_slot_in_buffer(
    buf: bytearray,
    owner: bytes = RTSS_OSD_OWNER,
) -> bool:
    """Clear and release the OSD slot owned by `owner` inside RTSSSharedMemoryV2."""
    if len(buf) < 36:
        return False

    (
        sig,
        ver,
        _app_entry_sz,
        _app_arr_off,
        _app_arr_sz,
        osd_entry_sz,
        osd_arr_off,
        osd_arr_sz,
        osd_frame,
    ) = struct.unpack_from("<9I", buf, 0)

    if sig != RTSS_SIGNATURE or ver < 0x00020000:
        return False
    if osd_entry_sz < 512 or osd_arr_sz < 2 or osd_arr_sz > 256:
        return False
    if osd_arr_off + osd_arr_sz * osd_entry_sz > len(buf):
        return False

    owner_clean = owner.split(b"\x00", 1)[0][:255]
    released = False
    for idx in range(1, osd_arr_sz):
        base = osd_arr_off + idx * osd_entry_sz
        slot_owner = bytes(buf[base + 256 : base + 512]).split(b"\x00", 1)[0]
        if slot_owner == owner_clean:
            buf[base : base + 256] = b"\x00" * 256
            buf[base + 256 : base + 512] = b"\x00" * 256
            if ver >= 0x00020007 and osd_entry_sz >= 512 + 4096:
                buf[base + 512 : base + 512 + 4096] = b"\x00" * 4096
            released = True

    if released:
        struct.pack_into("<I", buf, 32, (osd_frame + 1) & 0xFFFFFFFF)
    return released


def discover_rtss_exe(configured_path: Optional[str] = None) -> Optional[Path]:
    """Locate RTSS.exe (bundled inside PyInstaller exe, local tools\\rtss, or Program Files)."""
    candidates: List[Path] = []
    if configured_path:
        candidates.append(Path(configured_path))

    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        staged_rtss = stage_bundled_dir("tools/rtss", "RTSS.exe")
        if staged_rtss is not None:
            candidates.append(staged_rtss / "RTSS.exe")
        mp = Path(meipass)
        candidates.extend([mp / "tools" / "rtss" / "RTSS.exe", mp / "RTSS.exe"])

    if getattr(sys, "frozen", False):
        exe_dir = Path(sys.executable).resolve().parent
        candidates.extend([exe_dir / "tools" / "rtss" / "RTSS.exe", exe_dir / "RTSS.exe"])

    cwd = Path.cwd()
    candidates.extend(
        [
            cwd / "tools" / "rtss" / "RTSS.exe",
            Path(r"C:\Program Files (x86)\RivaTuner Statistics Server\RTSS.exe"),
            Path(r"C:\Program Files\RivaTuner Statistics Server\RTSS.exe"),
        ]
    )
    for path in candidates:
        if path.is_file():
            return path.resolve()
    return None


class RTSSOverlayController:
    """Manages RTSS OSD lifecycle: starts RTSS only when enabled and stops it when disabled."""

    def __init__(
        self,
        rtss_path: Optional[str] = None,
        discover_fn: Optional[Callable[[Optional[str]], Optional[Path]]] = None,
        spawn_fn: Optional[Callable[[Path], object]] = None,
        is_shm_available_fn: Optional[Callable[[], bool]] = None,
        write_shm_fn: Optional[Callable[[str], bool]] = None,
        release_shm_fn: Optional[Callable[[], bool]] = None,
        hooked_app_fn: Optional[Callable[[], Optional[str]]] = None,
    ) -> None:
        self._rtss_path = rtss_path
        self._discover_fn = discover_fn or discover_rtss_exe
        self._spawn_fn = spawn_fn
        self._is_shm_available_fn = is_shm_available_fn
        self._write_shm_fn = write_shm_fn
        self._release_shm_fn = release_shm_fn
        self._hooked_app_fn = hooked_app_fn

        self._enabled = False
        self.active = False
        self.status_text = "Stopped (0 RAM/CPU)"
        self.status_is_warn = False
        self.hooked_app: Optional[str] = None

        self._we_started_rtss = False
        self._spawned_proc: Optional[object] = None
        self._cfg: Optional[OverlayConfig] = None
        self._thresholds: Optional[DetectionThresholds] = None
        self._last_sample: Optional[TelemetrySample] = None
        self._last_text: Optional[str] = None
        self._last_write_ok: bool = False
        self._last_win32_err: int = 0
        self._active_event: Optional[SpikeEvent] = None
        self._active_event_ts: float = 0.0
        self._last_hook_poll_mono: float = 0.0
        self._kernel32 = None
        self._h_map = None
        self._p_map: Optional[int] = None
        self._map_size: int = 0
        self._cached_slot_offset: Optional[int] = None

    @property
    def is_enabled(self) -> bool:
        return self._enabled

    @property
    def we_started_rtss(self) -> bool:
        return self._we_started_rtss

    # ------------------------------------------------------------------
    # Win32 Shared Memory Operations (Never Creates Phantom Mapping)
    # ------------------------------------------------------------------

    def _get_kernel32(self):
        if self._kernel32 is None:
            self._kernel32 = create_shm_kernel32()
        return self._kernel32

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
        self._cached_slot_offset = None

    def _ensure_mapping(self) -> bool:
        k32 = self._get_kernel32()
        if k32 is None:
            return False
        if self._h_map and self._p_map:
            return True
        self._last_win32_err = 0
        h_map = k32.OpenFileMappingW(FILE_MAP_ALL_ACCESS, False, "RTSSSharedMemoryV2")
        if not h_map:
            self._last_win32_err = ctypes.get_last_error()
            return False
        p_map = k32.MapViewOfFile(h_map, FILE_MAP_ALL_ACCESS, 0, 0, 0)
        if not p_map:
            self._last_win32_err = ctypes.get_last_error()
            k32.CloseHandle(h_map)
            return False
        region_sz = get_mapped_region_size(k32, p_map)
        if region_sz < 40:
            k32.UnmapViewOfFile(p_map)
            k32.CloseHandle(h_map)
            return False
        self._h_map = h_map
        self._p_map = p_map
        self._map_size = region_sz
        self._cached_slot_offset = None
        return True

    def _is_rtss_running(self) -> bool:
        if self._is_shm_available_fn is not None:
            return self._is_shm_available_fn()
        if self._spawned_proc is not None:
            poll_fn = getattr(self._spawned_proc, "poll", None)
            if callable(poll_fn) and poll_fn() is not None:
                self._close_mapping()
                return False
        if self._h_map and self._p_map:
            try:
                if ctypes.c_uint32.from_address(self._p_map).value == RTSS_SIGNATURE:
                    return True
            except Exception:
                pass
            self._close_mapping()
            return False
        if self._ensure_mapping():
            try:
                if ctypes.c_uint32.from_address(self._p_map).value == RTSS_SIGNATURE:
                    return True
            except Exception:
                pass
            self._close_mapping()
            return False
        # Preserve err=5 detection when RTSS runs elevated and FILE_MAP_ALL_ACCESS is denied
        if self._last_win32_err == 5:
            k32 = self._get_kernel32()
            if k32 is not None:
                h_ro = k32.OpenFileMappingW(FILE_MAP_READ, False, "RTSSSharedMemoryV2")
                if h_ro:
                    k32.CloseHandle(h_ro)
                    return True
        return False

    @staticmethod
    def _scan_hooked_3d_app(p_map: int, hdr_vals: tuple, region_sz: int) -> Optional[str]:
        """Return the most recently active 3D game exe hooked by RTSS, if any."""
        _sig, _ver, app_entry_sz, app_arr_off, app_arr_sz = hdr_vals[:5]
        if app_arr_off < 36 or app_entry_sz < 284 or app_arr_sz == 0 or app_arr_sz > 2048:
            return None
        best_time = -1
        best_name: Optional[str] = None
        for idx in range(app_arr_sz):
            off = app_arr_off + idx * app_entry_sz
            if off + 284 > region_sz:
                break
            base = p_map + off
            pid = ctypes.c_uint32.from_address(base).value
            if pid == 0:
                continue
            time0, time1, frames, ft_us = struct.unpack_from("<4I", ctypes.string_at(base + 268, 16), 0)
            if frames == 0 and ft_us == 0:
                continue
            raw_name = ctypes.string_at(base + 4, 260).split(b"\x00", 1)[0]
            exe = os.path.basename(raw_name.decode("mbcs", errors="ignore")) if raw_name else f"PID {pid}"
            if int(time1) >= best_time:
                best_time = int(time1)
                best_name = exe
        return best_name

    def _poll_hooked_3d_app(self) -> Optional[str]:
        if self._hooked_app_fn is not None:
            return self._hooked_app_fn()
        if self._h_map and self._p_map and self._map_size >= 36:
            try:
                hdr_vals = struct.unpack_from("<9I", ctypes.string_at(self._p_map, 36), 0)
                if hdr_vals[0] == RTSS_SIGNATURE and hdr_vals[1] >= 0x00020000:
                    return self._scan_hooked_3d_app(self._p_map, hdr_vals, self._map_size)
            except Exception:
                self._close_mapping()
                return None
        k32 = self._get_kernel32()
        if k32 is None:
            return None
        h_map = k32.OpenFileMappingW(FILE_MAP_READ, False, "RTSSSharedMemoryV2")
        if not h_map:
            return None
        try:
            p_map = k32.MapViewOfFile(h_map, FILE_MAP_READ, 0, 0, 0)
            if not p_map:
                return None
            try:
                region_sz = get_mapped_region_size(k32, p_map)
                if region_sz < 36:
                    return None
                hdr_vals = struct.unpack_from("<9I", ctypes.string_at(p_map, 36), 0)
                if hdr_vals[0] != RTSS_SIGNATURE or hdr_vals[1] < 0x00020000:
                    return None
                return self._scan_hooked_3d_app(p_map, hdr_vals, region_sz)
            finally:
                k32.UnmapViewOfFile(p_map)
        except Exception:
            return None
        finally:
            k32.CloseHandle(h_map)

    def _write_osd_direct(self, text: str) -> bool:
        if not self._ensure_mapping() or not self._p_map:
            return False
        try:
            p_map = self._p_map
            region_sz = self._map_size
            hdr_vals = struct.unpack_from("<9Ii", ctypes.string_at(p_map, 40), 0)
            (
                sig,
                ver,
                _app_entry_sz,
                _app_arr_off,
                _app_arr_sz,
                osd_entry_sz,
                osd_arr_off,
                osd_arr_sz,
                _osd_frame,
                _dw_busy,
            ) = hdr_vals

            if sig != RTSS_SIGNATURE or ver < 0x00020000:
                self._close_mapping()
                return False
            if osd_arr_off < 36 or osd_entry_sz < 512 or osd_arr_sz < 2 or osd_arr_sz > 256:
                return False
            if osd_arr_off + osd_arr_sz * osd_entry_sz > region_sz:
                return False

            owner_clean = RTSS_OSD_OWNER
            owner_padded = (owner_clean + b"\x00" * 256)[:256]

            target_base: Optional[int] = None
            cached_off = self._cached_slot_offset
            if cached_off is not None and (cached_off + osd_entry_sz) <= region_sz:
                cand_base = p_map + cached_off
                cand_owner = ctypes.string_at(cand_base + 256, 256).split(b"\x00", 1)[0]
                if cand_owner == owner_clean:
                    target_base = cand_base

            if target_base is None:
                first_free_base: Optional[int] = None
                first_free_off: Optional[int] = None
                # Scan slots 1 .. osd_arr_sz - 1 (slot 0 reserved for primary OSD clients)
                for idx in range(1, osd_arr_sz):
                    slot_off = osd_arr_off + idx * osd_entry_sz
                    slot_base = p_map + slot_off
                    slot_owner = ctypes.string_at(slot_base + 256, 256).split(b"\x00", 1)[0]
                    if slot_owner == owner_clean:
                        target_base = slot_base
                        self._cached_slot_offset = slot_off
                        break
                    if not slot_owner and first_free_base is None:
                        first_free_base = slot_base
                        first_free_off = slot_off

                if target_base is None:
                    target_base = first_free_base
                    self._cached_slot_offset = first_free_off

            if target_base is None:
                return False

            use_dw_busy = ver >= 0x0002000E
            if use_dw_busy:
                busy_ptr = ctypes.c_int32.from_address(p_map + 36)
                if busy_ptr.value & 1:
                    return False
                busy_ptr.value = 1

            try:
                # Claim slot by writing szOSDOwner (256 bytes)
                ctypes.memmove(target_base + 256, owner_padded, 256)

                if ver >= 0x00020007 and osd_entry_sz >= 512 + 4096:
                    ctypes.memset(target_base, 0, 256)
                    encoded = _encode_rtss_text(text, 4096)
                    buf_4k = (encoded + b"\x00" * 4096)[:4096]
                    ctypes.memmove(target_base + 512, buf_4k, 4096)
                else:
                    encoded = _encode_rtss_text(text, 256)
                    buf_256 = (encoded + b"\x00" * 256)[:256]
                    ctypes.memmove(target_base, buf_256, 256)
                # Re-read current dwOSDFrame while holding dwBusy so concurrent updates aren't clobbered
                frame_ptr = ctypes.c_uint32.from_address(p_map + 32)
                frame_ptr.value = (frame_ptr.value + 1) & 0xFFFFFFFF
            finally:
                if use_dw_busy:
                    ctypes.c_int32.from_address(p_map + 36).value = 0

            now_mono = time.monotonic()
            if (now_mono - self._last_hook_poll_mono) >= 2.0:
                self._last_hook_poll_mono = now_mono
                self.hooked_app = self._scan_hooked_3d_app(p_map, hdr_vals, region_sz)
            return True
        except Exception:
            self._close_mapping()
            return False

    def _release_osd_in_view(self, p_map: int, region_sz: int) -> bool:
        if region_sz < 40:
            return False
        (
            sig,
            ver,
            _app_entry_sz,
            _app_arr_off,
            _app_arr_sz,
            osd_entry_sz,
            osd_arr_off,
            osd_arr_sz,
            _osd_frame,
        ) = struct.unpack_from("<9I", ctypes.string_at(p_map, 36), 0)

        if sig != RTSS_SIGNATURE or ver < 0x00020000:
            return False
        if osd_arr_off < 36 or osd_entry_sz < 512 or osd_arr_sz < 2 or osd_arr_sz > 256:
            return False
        if osd_arr_off + osd_arr_sz * osd_entry_sz > region_sz:
            return False

        use_dw_busy = ver >= 0x0002000E
        acquired = False
        if use_dw_busy:
            busy_ptr = ctypes.c_int32.from_address(p_map + 36)
            for _ in range(10):
                if not (busy_ptr.value & 1):
                    busy_ptr.value = 1
                    acquired = True
                    break
                time.sleep(0.002)
            if not acquired:
                return False

        released = False
        try:
            for idx in range(1, osd_arr_sz):
                slot_base = p_map + osd_arr_off + idx * osd_entry_sz
                slot_owner = ctypes.string_at(slot_base + 256, 256).split(b"\x00", 1)[0]
                if slot_owner == RTSS_OSD_OWNER:
                    ctypes.memset(slot_base, 0, 512)
                    if ver >= 0x00020007 and osd_entry_sz >= 512 + 4096:
                        ctypes.memset(slot_base + 512, 0, 4096)
                    released = True

            if released:
                frame_ptr = ctypes.c_uint32.from_address(p_map + 32)
                frame_ptr.value = (frame_ptr.value + 1) & 0xFFFFFFFF
        finally:
            if use_dw_busy and acquired:
                ctypes.c_int32.from_address(p_map + 36).value = 0
        return released

    def _release_osd_direct(self) -> bool:
        if self._h_map and self._p_map:
            try:
                return self._release_osd_in_view(self._p_map, self._map_size)
            except Exception:
                self._close_mapping()
                return False
        k32 = self._get_kernel32()
        if k32 is None:
            return False
        h_map = k32.OpenFileMappingW(FILE_MAP_ALL_ACCESS, False, "RTSSSharedMemoryV2")
        if not h_map:
            return False
        try:
            p_map = k32.MapViewOfFile(h_map, FILE_MAP_ALL_ACCESS, 0, 0, 0)
            if not p_map:
                return False
            try:
                region_sz = get_mapped_region_size(k32, p_map)
                return self._release_osd_in_view(p_map, region_sz)
            finally:
                k32.UnmapViewOfFile(p_map)
        except Exception:
            return False
        finally:
            k32.CloseHandle(h_map)

    def _write_osd(self, text: str) -> bool:
        if self._write_shm_fn is not None:
            ok = self._write_shm_fn(text)
            if ok and self._hooked_app_fn is not None:
                self.hooked_app = self._hooked_app_fn()
            return ok
        return self._write_osd_direct(text)

    def _release_osd(self) -> bool:
        if self._release_shm_fn is not None:
            return self._release_shm_fn()
        return self._release_osd_direct()

    # ------------------------------------------------------------------
    # Lifecycle Management (Start Only When Enabled, Stop When Disabled)
    # ------------------------------------------------------------------

    def _default_spawn_rtss(self, exe: Path) -> subprocess.Popen:
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = 7  # SW_SHOWMINNOACTIVE
        return subprocess.Popen(
            [str(exe)],
            cwd=str(exe.parent),
            startupinfo=si,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    def _format_ready_status(self) -> str:
        if self.hooked_app:
            return f"RTSS OSD live in {self.hooked_app}"
        suffix = " (managed)" if self._we_started_rtss else ""
        return f"RTSS ready — OSD appears inside 3D / fullscreen games{suffix}"

    def start(self, overlay_cfg: OverlayConfig, thresholds: DetectionThresholds) -> None:
        self._cfg = overlay_cfg
        self._thresholds = thresholds
        self._enabled = True
        self._last_text = None
        self._last_write_ok = False
        self.hooked_app = None

        if self._is_rtss_running():
            self._we_started_rtss = False
            self.active = True
            self.status_is_warn = False
            self.hooked_app = self._poll_hooked_3d_app()
            self.status_text = self._format_ready_status()
            return

        if self._spawned_proc is not None and getattr(self._spawned_proc, "poll", lambda: 0)() is None:
            self.active = False
            self.status_is_warn = False
            self.status_text = "Starting RTSS..."
            return

        exe = self._discover_fn(self._rtss_path)
        if exe is None:
            self.active = False
            self.status_is_warn = True
            self.status_text = "RTSS.exe not found — place RTSS in tools\\rtss or install RTSS"
            return

        try:
            spawner = self._spawn_fn or self._default_spawn_rtss
            self._spawned_proc = spawner(exe)
            self._we_started_rtss = True
            self.active = False
            self.status_is_warn = False
            self.status_text = "Starting RTSS..."
        except Exception as exc:
            self._spawned_proc = None
            self._we_started_rtss = False
            self.active = False
            self.status_is_warn = True
            self.status_text = f"Failed to start RTSS ({exc})"

    def stop(self) -> None:
        was_active = self._enabled or self.active or (self._spawned_proc is not None)
        self._enabled = False
        self.active = False
        self._last_text = None
        self._last_write_ok = False
        self._active_event = None
        self.hooked_app = None

        if was_active:
            self._release_osd()

        # Always close our cached section handle BEFORE terminating spawned RTSS
        self._close_mapping()

        if self._we_started_rtss and self._spawned_proc is not None:
            self._terminate_spawned_rtss(self._spawned_proc)

        self._spawned_proc = None
        self._we_started_rtss = False
        self.status_is_warn = False
        self.status_text = "Stopped (0 RAM/CPU)"

    @staticmethod
    def _terminate_spawned_rtss(proc_obj: object) -> None:
        pid = getattr(proc_obj, "pid", None)
        if isinstance(pid, int) and pid > 0:
            try:
                parent = psutil.Process(pid)
                children = parent.children(recursive=True)
                targets = children + [parent]
                for p in targets:
                    try:
                        p.terminate()
                    except Exception:
                        pass
                _gone, alive = psutil.wait_procs(targets, timeout=0.6)
                for p in alive:
                    try:
                        p.kill()
                    except Exception:
                        pass
                return
            except Exception:
                pass

        try:
            term = getattr(proc_obj, "terminate", None)
            if callable(term):
                term()
            wait = getattr(proc_obj, "wait", None)
            if callable(wait):
                wait(timeout=1.5)
        except Exception:
            try:
                kill = getattr(proc_obj, "kill", None)
                if callable(kill):
                    kill()
            except Exception:
                pass

    def apply_config(self, overlay_cfg: OverlayConfig, thresholds: DetectionThresholds) -> None:
        if overlay_cfg.enabled and overlay_cfg.fullscreen_rtss:
            self._cfg = overlay_cfg
            self._thresholds = thresholds
            self._last_text = None
            self._last_write_ok = False
            if not self._enabled:
                self.start(overlay_cfg, thresholds)
            elif self._last_sample is not None:
                self.update_sample(self._last_sample)
        else:
            self.stop()

    def update_sample(self, sample: TelemetrySample) -> None:
        self._last_sample = sample
        if not self._enabled or self._cfg is None or self._thresholds is None:
            return

        if self._active_event is not None and (time.monotonic() - self._active_event_ts) > 5.0:
            self._active_event = None

        if not self._is_rtss_running():
            self.active = False
            self._last_write_ok = False
            self.hooked_app = None
            if self._spawned_proc is not None:
                poll_fn = getattr(self._spawned_proc, "poll", None)
                rc = poll_fn() if callable(poll_fn) else None
                if rc is not None:
                    self._spawned_proc = None
                    self._we_started_rtss = False
                    self.status_is_warn = True
                    self.status_text = f"RTSS exited unexpectedly (code {rc})"
                else:
                    self.status_is_warn = False
                    self.status_text = "Starting RTSS..."
            else:
                self.status_is_warn = False
                self.status_text = "Waiting for RTSS..."
            return

        ev = self._active_event if self._cfg.show_spikes else None
        text = format_rtss_osd_text(sample, self._cfg, self._thresholds, active_event=ev)
        if text != self._last_text or not self._last_write_ok:
            ok = self._write_osd(text)
            if ok:
                self._last_text = text
                self._last_write_ok = True
            else:
                self.active = False
                self._last_write_ok = False
                self.status_is_warn = True
                err_s = f" (err {self._last_win32_err})" if self._last_win32_err else ""
                self.status_text = f"RTSS connected, OSD write failed{err_s}"
                return
        else:
            # Refresh hooked 3D app indicator periodically (every 2s) or immediately when injected fn is used
            now_mono = time.monotonic()
            if self._hooked_app_fn is not None or (now_mono - self._last_hook_poll_mono) >= 2.0:
                self._last_hook_poll_mono = now_mono
                self.hooked_app = self._poll_hooked_3d_app()

        self.active = True
        self.status_is_warn = False
        self.status_text = self._format_ready_status()

    def notify_spike(self, event: SpikeEvent) -> None:
        self._active_event = event
        self._active_event_ts = time.monotonic()
        if self._enabled and self._cfg is not None and self._cfg.show_spikes and self._last_sample is not None:
            self._last_text = None
            self.update_sample(self._last_sample)
