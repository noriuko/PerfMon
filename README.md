# PerfMon — Lightweight Windows Performance Monitor & Lag-Spike Detector

A lightweight Python performance monitor that runs quietly in the background while automatically classifying **why** a game lag spike or micro-stutter happened — with an optional, ultra-compact, DPI-aware in-game overlay.

## Key Features

- **Separated Base App & Optional In-Game Overlay**
  - **Base App:** Normal desktop window (never always-on-top) that stays quietly behind your games collecting telemetry, graphing a rolling 20-second window, tracking per-core saturation, and logging every classified lag spike to disk.
  - **Optional In-Game Overlay (DPI-Aware & Fixed-Width):** Off by default and toggled with one click from the Base App toolbar or Settings tab. Rendered on a strictly fixed-geometry Per-Monitor V2 DPI-scaled canvas so it **never changes width or height** when numbers fluctuate.
    - **Compact Corner (`196 × 96` logical px):** Ultra-small 4-row stacked corner readout + slim inline spike alert strip.
    - **Micro Bar (`412 × 26` logical px):** Single slim top/bottom edge telemetry strip.
    - Supports **Click-Through** mode, opacity slider (`40%–100%`), drag-to-reposition, and one-click corner snapping.
- **All Modes & Settings Inside the App (No Console Needed)**
  - Just double-click `run.bat` (or run `python main.py`). Inside the app you can switch between **Live Hardware** and **Demo Simulation** modes, toggle/configure the **In-Game Overlay**, pause/resume collection, pick FPS sources (`Auto` / `PresentMon` / `RTSS` / `None`), browse for `PresentMon.exe` or `LibreHardwareMonitorLib.dll`, target a specific game executable, tune every detection threshold and polling interval, and export CSV reports.
- **Tiered Hardware Polling**
  - **Fast cadence (250 ms default):** Overall & per-core CPU load (`psutil`), effective CPU turbo clock & hard page faults (`\Memory\Page Reads/sec` via direct Win32 `pdh.dll`), GPU load & clocks (`nvidia-ml-py` / NVML, with LHM/PDH 3D fallback for AMD/Intel GPUs), and live Game FPS / frame time.
  - **Slow cadence (1000 ms default):** Physical RAM usage, GPU temperature / power / VRAM, and CPU temperature & per-core clocks via `LibreHardwareMonitorLib.dll` (Admin) or LibreHardwareMonitor's local HTTP server (`http://localhost:8085/data.json`).
- **Anti-Cheat-Safe Game FPS Capture**
  - **Intel PresentMon CLI (`PresentMon.exe`):** ETW-based DX9/11/12, Vulkan, and OpenGL frame-time capture (auto-supports both 1.x and 2.x CSV schemas), computing average FPS, **1% Low**, **0.1% Low**, and peak frame time.
  - **RTSS Shared Memory (`RTSSSharedMemoryV2`):** Zero-injection shared-memory reader automatically detected when MSI Afterburner / RTSS is running.
- **4 Heuristic Lag-Spike Classifiers**
  1. **Thermal Throttling (CPU & GPU):** High temperature + sharp clock speed drop vs. 10s rolling average (plus NVML thermal throttle flags).
  2. **CPU Single-Core Bottleneck:** Logical core saturation (`≥95%`) during a frame-time spike even when total CPU load looks low.
  3. **RAM / Pagefile Thrashing:** High physical RAM usage (`≥90%`) + spike in Windows hard page faults (`\Memory\Page Reads/sec`).
  4. **GPU Bottleneck vs. GPU Starvation:** Separates sustained `98–100%` GPU-bound dips from sudden GPU load drops (CPU, shader compilation, or asset streaming stalls).

## Quick Start

Double-click [run.bat](run.bat) or run:

```powershell
.\.venv\Scripts\python.exe main.py
```

Everything — including **Overlay ON/OFF**, **Live vs. Demo mode**, **FPS sources**, **Overlay layout/opacity/click-through**, and **all spike detection thresholds** — is controlled directly inside the app and saved to `config.json`.

## Optional External Tools (FPS & CPU Temps)

- **PresentMon (for game FPS without RTSS):** Run `.\tools\setup_externals.ps1 -DownloadPresentMon` or browse to `PresentMon.exe` in the app's *Settings, Overlay & Modes* tab.
- **RTSS:** Simply keep MSI Afterburner / RivaTuner Statistics Server running — detected automatically.
- **CPU Temperatures:** Either launch `LibreHardwareMonitor.exe` with *Options → Remote Web Server → Run* (port `8085`, no admin needed for PerfMon), or run `.\tools\setup_externals.ps1 -DownloadLHM`, install `pythonnet`, and run PerfMon as Administrator.

## Running Tests

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```
