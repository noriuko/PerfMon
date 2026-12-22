# -*- mode: python ; coding: utf-8 -*-
import os
from pathlib import Path

ROOT = Path(SPECPATH).resolve()

binaries = []
for pm in sorted((ROOT / "tools").glob("PresentMon*.exe")):
    binaries.append((str(pm), "tools"))
    break


def _collect_filtered_datas(src_root: Path, dest_prefix: str, skip_dirs: set[str], skip_exts: set[str], skip_names: set[str]):
    items = []
    if not src_root.is_dir():
        return items
    for dirpath, dirnames, filenames in os.walk(src_root):
        dirnames[:] = [d for d in dirnames if d.lower() not in skip_dirs]
        rel = Path(dirpath).relative_to(src_root)
        target_dir = str(Path(dest_prefix) / rel) if str(rel) != "." else dest_prefix
        for fname in filenames:
            low = fname.lower()
            if low in skip_names or Path(low).suffix in skip_exts:
                continue
            items.append((str(Path(dirpath) / fname), target_dir))
    return items


datas = []

# LibreHardwareMonitor: Windows binaries/config only (exclude .pdb, .xml, non-Windows runtimes & extra locales)
lhm_dir = ROOT / "tools" / "lhm"
if (lhm_dir / "LibreHardwareMonitor.exe").is_file():
    datas.extend(
        _collect_filtered_datas(
            lhm_dir,
            "tools/lhm",
            skip_dirs={
                "android-arm", "android-arm64", "android-x64", "android-x86",
                "linux-arm", "linux-arm64", "linux-armel", "linux-bionic-arm64",
                "linux-bionic-x64", "linux-musl-arm", "linux-musl-arm64",
                "linux-musl-x64", "linux-x64", "linux-x86",
                "maccatalyst-arm64", "maccatalyst-x64",
                "osx", "osx-arm64", "osx-x64", "unix",
                "de", "es", "fr", "it", "ja", "pl", "ru", "sv", "tr", "zh-cn", "zh-hant",
            },
            skip_exts={".pdb", ".xml"},
            skip_names=set(),
        )
    )

# RTSS: runtime files only (exclude SDK source, Redist installers, docs & uninstaller)
rtss_dir = ROOT / "tools" / "rtss"
if (rtss_dir / "RTSS.exe").is_file():
    datas.extend(
        _collect_filtered_datas(
            rtss_dir,
            "tools/rtss",
            skip_dirs={"sdk", "redist", "doc", "docs"},
            skip_exts={".pdb", ".log"},
            skip_names={"uninstall.exe"},
        )
    )

icon_path = ROOT / "assets" / "perfmon.ico"
if icon_path.is_file():
    datas.append((str(icon_path), "assets"))

a = Analysis(
    [str(ROOT / "main.py")],
    pathex=[str(ROOT)],
    binaries=binaries,
    datas=datas,
    hiddenimports=["pynvml", "psutil"],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["pytest", "IPython"],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="PerfMon",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    uac_admin=True,
    icon=[str(icon_path)] if icon_path.is_file() else None,
)
