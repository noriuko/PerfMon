# -*- mode: python ; coding: utf-8 -*-


a = Analysis(
    ['main.py'],
    pathex=[],
    binaries=[('C:/Users/klulc/OneDrive/Desktop/APPS/Performance Monitor/tools/PresentMon-2.6.1-x64.exe', 'tools')],
    datas=[('C:/Users/klulc/OneDrive/Desktop/APPS/Performance Monitor/tools/lhm', 'tools/lhm'), ('C:/Users/klulc/OneDrive/Desktop/APPS/Performance Monitor/tools/rtss', 'tools/rtss'), ('C:/Users/klulc/OneDrive/Desktop/APPS/Performance Monitor/assets/perfmon.ico', 'assets')],
    hiddenimports=['pynvml', 'psutil'],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=['pytest', 'IPython'],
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
    name='PerfMon',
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
    icon=['C:/Users/klulc/OneDrive/Desktop/APPS/Performance Monitor/assets/perfmon.ico'],
)
