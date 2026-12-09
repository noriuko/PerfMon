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
from pathlib import Path
from typing import Optional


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
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        stamp_file.write_text(fp, encoding="utf-8")
        return dst.resolve()
    except Exception:
        # If dst already exists and is locked by a running instance, reuse it!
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
                    if not d_file.is_file() or d_file.stat().st_size != s_file.stat().st_size:
                        shutil.copy2(s_file, d_file)
                except Exception:
                    pass
        stamp_file.write_text(fp, encoding="utf-8")
        return dst_dir.resolve()
    except Exception:
        return dst_dir.resolve() if (dst_dir / sentinel_file).is_file() else src_dir.resolve()
