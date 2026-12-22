"""Stages bundled PyInstaller tools into a persistent LocalAppData runtime folder.

Running PresentMon, LibreHardwareMonitor, or RTSS directly from PyInstaller's
temporary _MEI directory causes Windows file locks (especially from RTSSHooks64.dll
or ETW/WinRing0 shutdown) that trigger 'Failed to remove temporary directory' on exit.
Syncing bundled tools once into %LOCALAPPDATA%\\PerfMon\\runtime keeps _MEI 100% free.
"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Optional

from .io_utils import atomic_write_text, log_exception


def _runtime_root() -> Path:
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA")
        root = Path(base) / "PerfMon" / "runtime" if base else Path.home() / "AppData" / "Local" / "PerfMon" / "runtime"
    else:
        root = Path.home() / ".local" / "share" / "perfmon" / "runtime"
    root.mkdir(parents=True, exist_ok=True)
    return root


def _exe_fingerprint() -> str:
    """Return a stable version stamp for the current frozen executable."""
    try:
        st = Path(sys.executable).resolve().stat()
        return f"{st.st_size}_{int(st.st_mtime)}"
    except Exception:
        return "dev"


def _copy_file_atomic(src: Path, dst: Path) -> None:
    """Copy `src` to `dst` via sibling temp file + os.replace to avoid partial binaries."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Optional[Path] = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=str(dst.parent),
            prefix=f".{dst.name}.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_path = Path(fh.name)
        shutil.copy2(src, tmp_path)
        os.replace(str(tmp_path), str(dst))
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


def _files_match(src: Path, dst: Path) -> bool:
    if not dst.is_file():
        return False
    s_st = src.stat()
    d_st = dst.stat()
    return s_st.st_size == d_st.st_size and int(s_st.st_mtime) == int(d_st.st_mtime)


def stage_bundled_file(rel_path: str) -> Optional[Path]:
    """If running frozen and `rel_path` exists in _MEIPASS, copy to persistent runtime dir."""
    meipass = getattr(sys, "_MEIPASS", None)
    if not meipass:
        return None
    src = Path(meipass) / rel_path
    if not src.is_file():
        return None

    dst = _runtime_root() / rel_path
    stamp_file = dst.parent / f".{dst.name}.stamp"
    fp = _exe_fingerprint()

    if dst.is_file() and stamp_file.is_file():
        try:
            if stamp_file.read_text(encoding="utf-8").strip() == fp:
                return dst.resolve()
        except Exception:
            pass

    try:
        _copy_file_atomic(src, dst)
        atomic_write_text(stamp_file, fp, encoding="utf-8")
        return dst.resolve()
    except Exception as exc:
        log_exception("stage_bundled_file", exc)
        # If dst already exists and is locked by a running instance, reuse it
        return dst.resolve() if dst.is_file() else src.resolve()


def stage_bundled_dir(rel_dir: str, sentinel_file: str) -> Optional[Path]:
    """If running frozen and `rel_dir` exists in _MEIPASS, sync to persistent runtime dir."""
    meipass = getattr(sys, "_MEIPASS", None)
    if not meipass:
        return None
    src_dir = Path(meipass) / rel_dir
    if not (src_dir / sentinel_file).is_file():
        return None

    dst_dir = _runtime_root() / rel_dir
    stamp_file = dst_dir / ".runtime.stamp"
    fp = _exe_fingerprint()

    if (dst_dir / sentinel_file).is_file() and stamp_file.is_file():
        try:
            if stamp_file.read_text(encoding="utf-8").strip() == fp:
                return dst_dir.resolve()
        except Exception:
            pass

    had_error = False
    try:
        dst_dir.mkdir(parents=True, exist_ok=True)
        # Copy files individually so a locked DLL (e.g. RTSSHooks64.dll) doesn't abort the sync
        for root_str, _dirs, files in os.walk(src_dir):
            rel_sub = Path(root_str).relative_to(src_dir)
            target_sub = dst_dir / rel_sub
            target_sub.mkdir(parents=True, exist_ok=True)
            for fname in files:
                s_file = Path(root_str) / fname
                d_file = target_sub / fname
                # Preserve user/headless LHM config if already present
                if fname.lower() == "librehardwaremonitor.config" and d_file.is_file():
                    continue
                try:
                    if not _files_match(s_file, d_file):
                        _copy_file_atomic(s_file, d_file)
                except Exception as exc:
                    had_error = True
                    log_exception(f"stage_bundled_dir({fname})", exc)
        # Only persist stamp when every file synced cleanly so next launch retries failures
        if not had_error:
            atomic_write_text(stamp_file, fp, encoding="utf-8")
        return dst_dir.resolve() if (dst_dir / sentinel_file).is_file() else src_dir.resolve()
    except Exception as exc:
        log_exception("stage_bundled_dir", exc)
        return dst_dir.resolve() if (dst_dir / sentinel_file).is_file() else src_dir.resolve()
