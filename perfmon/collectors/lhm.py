"""CPU temperature, per-core clocks, and fallback GPU sensors via LibreHardwareMonitor.

Supports three modes automatically (in priority order):
  1. Existing LibreHardwareMonitor HTTP server (http://localhost:8085/data.json).
  2. Direct LibreHardwareMonitorLib.dll via pythonnet (if installed + Administrator).
  3. Auto-launching bundled/local LibreHardwareMonitor.exe silently (minimized to tray,
     CPU & GPU sensors only, local HTTP server enabled) with automatic hot-reconnect
     and clean shutdown when PerfMon exits.
"""

from __future__ import annotations

import http.client
import json
import os
import re
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

from ..core.runtime_tools import stage_bundled_dir
from .pdh import is_windows_admin


@dataclass
class LHMMetrics:
    cpu_temp_c: Optional[float] = None
    cpu_power_w: Optional[float] = None
    cpu_avg_clock_mhz: Optional[float] = None
    cpu_max_clock_mhz: Optional[float] = None
    cpu_per_core_clock_mhz: List[float] = field(default_factory=list)
    cpu_per_core_temp_c: List[float] = field(default_factory=list)
    cpu_core_labels: List[str] = field(default_factory=list)
    # Fallback GPU fields for AMD/Intel GPUs when NVML is unavailable
    gpu_name: Optional[str] = None
    gpu_load_pct: Optional[float] = None
    gpu_clock_mhz: Optional[float] = None
    gpu_temp_c: Optional[float] = None
    gpu_power_w: Optional[float] = None


_NUM_RE = re.compile(r"([-+]?\d+(?:[.,]\d+)?)")


def _parse_sensor_float(text: str) -> Optional[float]:
    if not text:
        return None
    match = _NUM_RE.search(text)
    if not match:
        return None
    try:
        return float(match.group(1).replace(",", "."))
    except ValueError:
        return None


def _search_roots(configured_path: Optional[str]) -> List[Path]:
    roots: List[Path] = []
    if configured_path:
        p = Path(configured_path)
        roots.append(p.parent if p.suffix else p)

    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        staged_lhm = stage_bundled_dir("tools/lhm", "LibreHardwareMonitor.exe")
        if staged_lhm is not None:
            roots.append(staged_lhm)
        mp = Path(meipass)
        roots.extend([mp / "tools" / "lhm", mp / "tools", mp])

    if getattr(sys, "frozen", False):
        exe_dir = Path(sys.executable).resolve().parent
        roots.extend([exe_dir / "tools" / "lhm", exe_dir / "tools", exe_dir])

    cwd = Path.cwd()
    roots.extend(
        [
            cwd / "tools" / "lhm",
            cwd / "tools",
            cwd,
            Path(r"C:\Program Files\LibreHardwareMonitor"),
            Path(r"C:\Program Files (x86)\LibreHardwareMonitor"),
        ]
    )
    return roots


def _discover_lhm_dll(configured_path: Optional[str]) -> Optional[Path]:
    if configured_path:
        p = Path(configured_path)
        if p.is_file() and p.suffix.lower() == ".dll":
            return p.resolve()
    for root in _search_roots(configured_path):
        cand = root / "LibreHardwareMonitorLib.dll"
        if cand.is_file():
            return cand.resolve()
    return None


def _discover_lhm_exe(configured_path: Optional[str]) -> Optional[Path]:
    if configured_path:
        p = Path(configured_path)
        if p.is_file() and p.suffix.lower() == ".exe":
            return p.resolve()
    for root in _search_roots(configured_path):
        cand = root / "LibreHardwareMonitor.exe"
        if cand.is_file():
            return cand.resolve()
    return None


def _ensure_lhm_headless_config(lhm_exe: Path, http_url: str) -> None:
    """Create or update LibreHardwareMonitor.config so it starts minimized with HTTP enabled."""
    parsed = urlparse(http_url)
    port = str(parsed.port or 8085)
    host = parsed.hostname or "127.0.0.1"
    if host.lower() == "localhost":
        host = "127.0.0.1"

    desired = {
        "startMinMenuItem": "true",
        "minTrayMenuItem": "true",
        "minCloseMenuItem": "false",
        "runWebServerMenuItem": "true",
        "listenerIp": host,
        "listenerPort": port,
        "cpuMenuItem": "true",
        "gpuMenuItem": "true",
        "mainboardMenuItem": "false",
        "ramMenuItem": "false",
        "hddMenuItem": "false",
        "nicMenuItem": "false",
        "fanControllerMenuItem": "false",
        "psuMenuItem": "false",
        "batteryMenuItem": "false",
    }

    cfg_path = lhm_exe.parent / "LibreHardwareMonitor.config"
    existing: Dict[str, str] = {}
    if cfg_path.is_file():
        try:
            tree = ET.parse(cfg_path)
            root = tree.getroot()
            app_settings = root.find("appSettings")
            if app_settings is not None:
                for elem in app_settings.findall("add"):
                    k = elem.attrib.get("key")
                    v = elem.attrib.get("value")
                    if k is not None and v is not None:
                        existing[k] = v
        except Exception:
            existing = {}

    existing.update(desired)

    lines = ['<?xml version="1.0" encoding="utf-8"?>', "<configuration>", "  <appSettings>"]
    for k, v in existing.items():
        lines.append(f'    <add key="{k}" value="{v}" />')
    lines.extend(["  </appSettings>", "</configuration>", ""])
    try:
        cfg_path.write_text("\n".join(lines), encoding="utf-8")
    except Exception:
        pass


class LibreHardwareMonitorCollector:
    """Reads CPU temps/clocks and optional GPU telemetry from LibreHardwareMonitor."""

    def __init__(
        self,
        dll_path: Optional[str] = None,
        http_url: str = "http://localhost:8085/data.json",
        auto_launch: bool = True,
    ) -> None:
        self._dll_path = _discover_lhm_dll(dll_path)
        self._exe_path = _discover_lhm_exe(dll_path)
        self._http_url = http_url
        self._auto_launch = auto_launch
        self._computer = None
        self._sensor_type_enum = None
        self._hw_type_enum = None
        self._spawned_proc: Optional[subprocess.Popen] = None
        self._http_conn: Optional[http.client.HTTPConnection] = None
        self._last_http_retry = 0.0

        self.backend = "None"
        self.detail = "Not active"
        if self._http_conn is not None:
            try:
                self._http_conn.close()
            except Exception:
                pass
            self._http_conn = None

        self.active = False
        self._last_metrics = LHMMetrics()

        # 1. If LHM web server is already running, attach immediately
        if self._try_init_http():
            return
        # 2. Otherwise try direct pythonnet DLL (works on Python 3.11-3.13 + Admin)
        if self._try_init_dll():
            return
        # 3. Otherwise silently auto-launch LibreHardwareMonitor.exe with its HTTP server on
        if self._auto_launch:
            self._try_spawn_lhm_exe()

    def _try_init_dll(self) -> bool:
        if self._dll_path is None:
            self.detail = "LibreHardwareMonitor not found"
            return False

        if not is_windows_admin():
            self.detail = "Run as Administrator for CPU temps"
            return False

        try:
            import clr  # type: ignore

            clr.AddReference(str(self._dll_path))
            from LibreHardwareMonitor import Hardware  # type: ignore

            computer = Hardware.Computer()
            computer.IsCpuEnabled = True
            computer.IsGpuEnabled = True
            computer.IsMemoryEnabled = False
            computer.IsMotherboardEnabled = False
            computer.IsControllerEnabled = False
            computer.IsNetworkEnabled = False
            computer.IsStorageEnabled = False
            computer.Open()

            self._computer = computer
            self._sensor_type_enum = Hardware.SensorType
            self._hw_type_enum = Hardware.HardwareType
            self.backend = "LHM DLL"
            self.detail = f"Ring-0 DLL ({self._dll_path.name})"
            self.active = True
            return True
        except ImportError:
            self.detail = "LHM DLL found (using LHM HTTP server instead of pythonnet)"
            return False
        except Exception as exc:
            self.detail = f"LHM DLL init failed ({exc})"
            return False

    def _fetch_http_json(self, timeout: float = 0.35) -> Optional[Dict[str, Any]]:
        if not self._http_url:
            return None
        parsed = urlparse(self._http_url)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or 8085
        path = parsed.path or "/data.json"
        try:
            if self._http_conn is None:
                self._http_conn = http.client.HTTPConnection(host, port, timeout=timeout)
            self._http_conn.request("GET", path, headers={"User-Agent": "PerfMon/1.0", "Connection": "keep-alive"})
            resp = self._http_conn.getresponse()
            body = resp.read()
            if resp.status == 200:
                data = json.loads(body.decode("utf-8", errors="ignore"))
                if isinstance(data, dict) and "Children" in data:
                    return data
        except Exception:
            if self._http_conn is not None:
                try:
                    self._http_conn.close()
                except Exception:
                    pass
                self._http_conn = None
        return None

    def _try_init_http(self) -> bool:
        data = self._fetch_http_json(timeout=0.3)
        if data is not None:
            self.backend = "LHM HTTP"
            self.detail = f"Connected to {self._http_url}"
            self.active = True
            self._last_metrics = self._parse_http_tree(data)
            return True
        return False

    def _try_spawn_lhm_exe(self) -> bool:
        if self._exe_path is None or os.name != "nt":
            return False
        if not is_windows_admin():
            self.detail = "Run as Administrator to auto-start CPU temp sensor"
            return False

        _ensure_lhm_headless_config(self._exe_path, self._http_url)
        try:
            si = subprocess.STARTUPINFO()
            si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            si.wShowWindow = 7  # SW_SHOWMINNOACTIVE
            self._spawned_proc = subprocess.Popen(
                [str(self._exe_path)],
                cwd=str(self._exe_path.parent),
                startupinfo=si,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            self.detail = "Starting LibreHardwareMonitor sensor server..."
            return True
        except Exception as exc:
            self.detail = f"Failed to start LibreHardwareMonitor.exe ({exc})"
            return False

    def collect(self) -> LHMMetrics:
        if not self.active:
            # Hot-connect once spawned (or user-launched) LHM HTTP server finishes booting
            now = time.monotonic()
            if self._http_url and (now - self._last_http_retry) >= 1.5:
                self._last_http_retry = now
                if self._try_init_http():
                    return self._last_metrics
                if self._spawned_proc is not None and self._spawned_proc.poll() is not None:
                    rc = self._spawned_proc.returncode
                    self._spawned_proc = None
                    self.detail = f"LHM exited (code {rc} — check .NET 10 Desktop Runtime)"
            return self._last_metrics

        if self.backend == "LHM DLL":
            self._last_metrics = self._collect_dll()
        elif self.backend == "LHM HTTP":
            self._last_metrics = self._collect_http()
        return self._last_metrics

    def _collect_dll(self) -> LHMMetrics:
        out = LHMMetrics()
        if self._computer is None:
            return out

        SensorType = self._sensor_type_enum
        HardwareType = self._hw_type_enum
        cpu_temps: Dict[str, float] = {}
        cpu_powers: Dict[str, float] = {}
        cpu_clocks: Dict[str, float] = {}

        try:
            for hw in self._computer.Hardware:
                hw.Update()
                for sub in hw.SubHardware:
                    sub.Update()

                if hw.HardwareType == HardwareType.Cpu:
                    for sensor in hw.Sensors:
                        if sensor.Value is None:
                            continue
                        val = float(sensor.Value)
                        sname = str(sensor.Name)
                        if sensor.SensorType == SensorType.Temperature:
                            cpu_temps[sname] = val
                        elif sensor.SensorType == SensorType.Power:
                            cpu_powers[sname] = val
                        elif sensor.SensorType == SensorType.Clock:
                            if "core" in sname.lower() and val > 100:
                                cpu_clocks[sname] = round(val, 1)

                elif hw.HardwareType in (
                    HardwareType.GpuNvidia,
                    HardwareType.GpuAmd,
                    HardwareType.GpuIntel,
                ):
                    if out.gpu_name is None:
                        out.gpu_name = str(hw.Name)
                    for sensor in hw.Sensors:
                        if sensor.Value is None:
                            continue
                        val = float(sensor.Value)
                        sname = str(sensor.Name).lower()
                        if sensor.SensorType == SensorType.Temperature and ("core" in sname or out.gpu_temp_c is None):
                            out.gpu_temp_c = round(val, 1)
                        elif sensor.SensorType == SensorType.Load and ("core" in sname or "d3d 3d" in sname or out.gpu_load_pct is None):
                            out.gpu_load_pct = round(val, 1)
                        elif sensor.SensorType == SensorType.Clock and "core" in sname:
                            out.gpu_clock_mhz = round(val, 1)
                        elif sensor.SensorType == SensorType.Power and ("package" in sname or "core" in sname or out.gpu_power_w is None):
                            out.gpu_power_w = round(val, 1)
        except Exception:
            return self._last_metrics

        self._finalize_cpu_metrics(out, cpu_temps, cpu_powers, cpu_clocks)
        return out

    def _collect_http(self) -> LHMMetrics:
        data = self._fetch_http_json(timeout=0.35)
        if data is not None:
            return self._parse_http_tree(data)
        return self._last_metrics

    def _parse_http_tree(self, root: Dict[str, Any]) -> LHMMetrics:
        out = LHMMetrics()
        cpu_temps: Dict[str, float] = {}
        cpu_powers: Dict[str, float] = {}
        cpu_clocks: Dict[str, float] = {}

        def walk(node: Dict[str, Any], hw_kind: Optional[str] = None, category: Optional[str] = None) -> None:
            text = str(node.get("Text", ""))
            low = text.lower()
            img = str(node.get("ImageURL", "")).lower()
            sensor_id = str(node.get("SensorId", "")).lower()

            # Determine hardware group (SensorId is authoritative in LHM, followed by ImageURL & Text)
            if sensor_id.startswith(("/intelcpu/", "/amdcpu/", "/cpu/")):
                hw_kind = "cpu"
            elif sensor_id.startswith(("/gpu-", "/nvidiagpu/", "/atigpu/", "/intelgpu/")):
                hw_kind = "gpu"
            elif "cpu.png" in img or (node.get("Children") and ("ryzen" in low or "core ultra" in low or "core i" in low or "xeon" in low or "epyc" in low or "processor" in low)):
                hw_kind = "cpu"
            elif any(tok in img for tok in ("nvidia.png", "ati.png", "intel.png")) or (
                node.get("Children") and any(tok in low for tok in ("geforce", "rtx", "gtx", "radeon", "iris", "uhd graphics", "arc "))
            ):
                hw_kind = "gpu"
                if out.gpu_name is None and node.get("Children") and low not in ("temperatures", "clocks", "load", "powers", "voltages", "data", "factors"):
                    out.gpu_name = text

            if low in ("temperatures", "clocks", "load", "powers"):
                category = low

            # Infer category directly from SensorId when available
            eff_cat = category
            if "/temperature/" in sensor_id:
                eff_cat = "temperatures"
            elif "/clock/" in sensor_id:
                eff_cat = "clocks"
            elif "/load/" in sensor_id:
                eff_cat = "load"
            elif "/power/" in sensor_id:
                eff_cat = "powers"

            value_str = str(node.get("Value", ""))
            val = _parse_sensor_float(value_str)
            if val is not None and eff_cat and not node.get("Children"):
                if hw_kind == "cpu":
                    if eff_cat == "temperatures":
                        cpu_temps[text] = val
                    elif eff_cat == "powers":
                        cpu_powers[text] = val
                    elif eff_cat == "clocks" and "core" in low and val > 100:
                        cpu_clocks[text] = round(val, 1)
                elif hw_kind == "gpu":
                    if eff_cat == "temperatures" and ("core" in low or "package" in low or out.gpu_temp_c is None):
                        out.gpu_temp_c = round(val, 1)
                    elif eff_cat == "load" and ("core" in low or "d3d 3d" in low or out.gpu_load_pct is None):
                        out.gpu_load_pct = round(val, 1)
                    elif eff_cat == "clocks" and ("core" in low or out.gpu_clock_mhz is None):
                        out.gpu_clock_mhz = round(val, 1)
                    elif eff_cat == "powers" and ("package" in low or "core" in low or out.gpu_power_w is None):
                        out.gpu_power_w = round(val, 1)

            for child in node.get("Children", []) or []:
                if isinstance(child, dict):
                    walk(child, hw_kind, category)

        walk(root)
        self._finalize_cpu_metrics(out, cpu_temps, cpu_powers, cpu_clocks)
        return out

    @classmethod
    def _finalize_cpu_metrics(
        cls,
        out: LHMMetrics,
        cpu_temps: Dict[str, float],
        cpu_powers: Dict[str, float],
        cpu_clocks: Dict[str, float],
    ) -> None:
        out.cpu_temp_c = cls._select_best_cpu_temp(cpu_temps)
        out.cpu_power_w = cls._select_best_cpu_power(cpu_powers)

        per_core_clocks = cls._extract_per_core_sensors(cpu_clocks, min_val=100.0, max_val=10000.0, is_clock=True)
        per_core_temps = cls._extract_per_core_sensors(cpu_temps, min_val=5.0, max_val=130.0, is_clock=False)

        if per_core_clocks:
            vals = [v for _, v in per_core_clocks]
            out.cpu_per_core_clock_mhz = vals
            out.cpu_avg_clock_mhz = round(sum(vals) / len(vals), 1)
            out.cpu_max_clock_mhz = round(max(vals), 1)
            out.cpu_core_labels = [lbl for lbl, _ in per_core_clocks]

        if per_core_temps:
            out.cpu_per_core_temp_c = [v for _, v in per_core_temps]
            if not out.cpu_core_labels:
                out.cpu_core_labels = [lbl for lbl, _ in per_core_temps]

    @staticmethod
    def _extract_per_core_sensors(
        sensors: Dict[str, float],
        min_val: float,
        max_val: float,
        is_clock: bool,
    ) -> List[Tuple[str, float]]:
        """Extract ordered individual per-core readings, excluding summary/distance sensors."""
        excluded = ("distance", "tjmax", "average", "avg", "max", "min", "tctl", "tdie", "package", "effective", "bus")
        matched: List[Tuple[Tuple[int, int, str], str, float]] = []
        fallback: List[Tuple[str, float]] = []
        for name, val in sensors.items():
            if not (min_val < val < max_val):
                continue
            low = name.lower()
            if "core" not in low:
                continue
            if any(tok in low for tok in excluded):
                continue
            num_match = re.search(r"(\d+)", name)
            if num_match:
                num = int(num_match.group(1))
                # Sort P-cores before E-cores before generic cores
                tier = 0 if "p-core" in low else (1 if "e-core" in low else 2)
                short_lbl = re.sub(r"^cpu\s+", "", name.strip(), flags=re.IGNORECASE)
                matched.append(((tier, num, low), short_lbl, round(val, 1)))
            elif is_clock:
                fallback.append((name.strip(), round(val, 1)))
        if matched:
            matched.sort(key=lambda item: item[0])
            return [(lbl, val) for _, lbl, val in matched]
        return fallback

    @staticmethod
    def _select_best_cpu_power(cpu_powers: Dict[str, float]) -> Optional[float]:
        if not cpu_powers:
            return None
        preferred = (
            "cpu package",
            "package",
            "cpu ppt",
            "ppt",
            "cpu cores",
            "cores",
        )
        lowered = {k.lower(): v for k, v in cpu_powers.items()}
        for key in preferred:
            for name, val in lowered.items():
                if key in name and 0.0 < val < 600.0:
                    return round(val, 1)
        valid = [v for v in cpu_powers.values() if 0.0 < v < 600.0]
        return round(max(valid), 1) if valid else None

    @staticmethod
    def _select_best_cpu_temp(cpu_temps: Dict[str, float]) -> Optional[float]:
        if not cpu_temps:
            return None
        preferred = (
            "cpu package",
            "core (tctl/tdie)",
            "tctl/tdie",
            "core max",
            "package",
            "core average",
            "ccd1",
        )
        lowered = {k.lower(): v for k, v in cpu_temps.items()}
        for key in preferred:
            for name, val in lowered.items():
                if key in name and 5.0 < val < 130.0:
                    return round(val, 1)
        valid = [v for v in cpu_temps.values() if 5.0 < v < 130.0]
        return round(max(valid), 1) if valid else None

    @property
    def last_metrics(self) -> LHMMetrics:
        return self._last_metrics

    def close(self) -> None:
        if self._computer is not None:
            try:
                self._computer.Close()
            except Exception:
                pass
        self._computer = None

        if self._spawned_proc is not None:
            try:
                self._spawned_proc.terminate()
                self._spawned_proc.wait(timeout=2.0)
            except Exception:
                try:
                    self._spawned_proc.kill()
                except Exception:
                    pass
            self._spawned_proc = None

        if self._http_conn is not None:
            try:
                self._http_conn.close()
            except Exception:
                pass
            self._http_conn = None

        self.active = False
