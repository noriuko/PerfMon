# PerfMon — Lightweight Windows Performance Monitor, Spike Analyzer, Recorder & Stress Tester

A lightweight Python/PySide6 desktop performance monitor that runs quietly in the background while automatically classifying **why** a game lag spike or micro-stutter happened — complete with an optional DPI-aware overlay, on-demand RTSS Full-Screen OSD, timed benchmark recording with side-by-side comparison, CPU/GPU stress testing, and a Cozy Atelier Light/Dark UI.

## Key Features

- **4 Dedicated Views**
  - **Overview:** 4 bento KPI cards (FPS, CPU, GPU, Memory), rolling 20s live telemetry area chart (dual `%` / `ms` Y-axes, toggleable series, spike markers), and classified lag-spike feed with CSV export.
  - **Full:** Live CPU/GPU/combined wattage, core-to-core thermal and clock spread, and aligned per-core clocks, temperatures, and loads.
  - **Stress:** Built-in Multi-Core / Single-Core native-C CPU stress engine + optional fixed-resolution (`720p` / `1080p` / `1440p`) OpenGL Mandelbulb GPU raymarching shader, thermal safety auto-stop (CPU ≥ 98 °C / GPU ≥ 92 °C), live telemetry recording, and a ranked local leaderboard.
  - **Settings:** Full in-app control for Overlay, Full-Screen RTSS OSD, Live/Demo mode, FPS source, CPU clock mode, Recording hotkey & defaults, all 17 lag-spike thresholds, and Light / Cozy Dark theme.
- **Separated Base App, System Tray & Optional In-Game Overlay**
  - **Base App:** Standard non-topmost desktop window with optional system tray icon for quiet background operation.
  - **Qt Overlay (Fixed-Width, DPI-Aware):** Off by default. Automatically sizes to tightly fit only the enabled metrics (`Compact Corner` or `Micro Bar`) using `QFontMetrics`, locking dimensions so fluctuating numbers never jitter. Supports **Click-Through**, background opacity (`0%–100%`) / **No Background**, drag-to-move, and multi-monitor corner snapping.
  - **Full-Screen Mode (RTSS OSD):** On-demand `RTSSSharedMemoryV2` OSD writer for Exclusive Fullscreen games — launches RTSS only while enabled and cleanly stops it when disabled or when PerfMon exits (never killing an externally started RTSS).
- **Benchmark Recording & Side-by-Side Comparison**
  - Record timed runs (`5s`–`60m`) from the header pill or a **global Win32 hotkey** (default `Ctrl+Alt+F10`, anti-cheat-friendly `RegisterHotKey`) with audio cues and optional non-focus-stealing completion toast.
  - Tracks **true raw per-frame times** (via compact `array('f')`) for accurate session **average FPS**, **1% Low**, **0.1% Low**, **99th percentile**, and **max frame time**.
  - Auto-saves CSV reports and supports CSV/TXT/JSON export plus an in-app side-by-side Run Comparison tool (`Target B` vs `Baseline A`).
- **Tiered Hardware Polling**
  - **Fast cadence (250 ms default):** Overall & per-core CPU load (`psutil`), hard page faults (`\Memory\Page Reads/sec`) and effective CPU turbo clock via Win32 `pdh.dll`, GPU load/clocks/throttle flags via NVML (with LHM / LUID-grouped PDH 3D fallback for AMD/Intel GPUs), and Game FPS / frame time.
  - **Slow cadence (1000 ms default):** Physical RAM, GPU temp/power/VRAM, and CPU temp/power/per-core clocks via **HWiNFO64 Shared Memory** (`HWiNFO_SENS_SM2`, prioritized automatically on AMD Ryzen laptops), **LibreHardwareMonitor HTTP server** (`http://localhost:8085/data.json`), or **LibreHardwareMonitorLib.dll** (Admin).
- **Anti-Cheat-Safe Game FPS Capture**
  - **Intel PresentMon CLI (`PresentMon.exe`):** ETW-based DX9/11/12, Vulkan, and OpenGL capture supporting 1.x & 2.x CSV schemas (including `CPUBusy`, `GPUBusy`, and `Dropped` columns) with per-PID stream isolation and a built-in desktop/browser/IDE ignore list.
  - **RTSS Shared Memory (`RTSSSharedMemoryV2`):** Zero-injection cached shared-memory reader with frame-advance deduplication.
- **4 Heuristic Lag-Spike Classifiers**
  1. **Thermal Throttling (CPU & GPU):** High temp + load + clock drop vs. spike-resistant rolling baseline (plus NVML thermal throttle flags).
  2. **CPU Single-Core Bottleneck:** Logical core saturation (`≥95%`) or PresentMon 2.x `CPUBusy > GPUBusy` dominance.
  3. **RAM / Pagefile Thrashing:** High physical RAM usage (`≥90%`) + hard page-read spike.
  4. **GPU Bottleneck vs. GPU Starvation:** Separates sustained GPU-bound spikes (`≥98%` / `GPUBusy`-bound) from sudden GPU load drops (shader compilation, asset streaming, or CPU stalls).

## Quick Start

Double-click [run.bat](run.bat) (or [run_admin.bat](run_admin.bat) for ring-0 CPU sensors / ETW PresentMon) or run:

```powershell
.\.venv\Scripts\python.exe main.py
```

Config, logs, recordings, and stress leaderboard data are stored in `%LOCALAPPDATA%\PerfMon` by default (override with `--config`).

## Optional External Tools & Caveats

- **PresentMon (game FPS without RTSS):** Run `.\tools\setup_externals.ps1 -DownloadPresentMon` or place `PresentMon*.exe` in `tools\`.
- **RTSS:** Keep MSI Afterburner / RivaTuner Statistics Server running, or place it in `tools\rtss\`.
- **HWiNFO64 (recommended for Ryzen per-core temps):** Enable *Settings → Shared Memory Support*.
- **LibreHardwareMonitor:** Launch `LibreHardwareMonitor.exe` with *Options → Remote Web Server → Run* (port `8085`), or run `.\tools\setup_externals.ps1 -DownloadLHM`. *Caveat:* Unlike PresentMon/RTSS, ring-0 hardware drivers (such as WinRing0 used by older LHM builds) may be flagged by Windows Defender or strict kernel-level anti-cheats (e.g., Vanguard).

## Building Portable Exe

```powershell
.\tools\build_exe.ps1
```

Uses [PerfMon.spec](PerfMon.spec) with relative paths and filters out non-Windows runtimes, `.pdb`/`.xml` debug files, RTSS SDK source, and bundled VC++ redistributables.

## Running Tests

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```
