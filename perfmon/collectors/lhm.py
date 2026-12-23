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
from xml.sax.saxutils import quoteattr

from ..core.io_utils import atomic_write_text, log_exception, log_warning
from ..core.runtime_tools import stage_bundled_dir
from .pdh import is_windows_admin


@dataclass
class LHMMetrics:
    cpu_temp_c: Optional[float] = None
    cpu_power_w: Optional[float] = None
    cpu_avg_clock_mhz: Optional[float] = None
    cpu_max_clock_mhz: Optional[float] = None
    cpu_per_core_clock_mhz: List[Optional[float]] = field(default_factory=list)
    cpu_per_core_temp_c: List[Optional[float]] = field(default_factory=list)
    cpu_core_labels: List[str] = field(default_factory=list)
    # Fallback GPU fields for AMD/Intel GPUs when NVML is unavailable
    gpu_name: Optional[str] = None
    gpu_load_pct: Optional[float] = None
    gpu_clock_mhz: Optional[float] = None
    gpu_temp_c: Optional[float] = None
    gpu_power_w: Optional[float] = None


@dataclass
class _GPUNodeStats:
    name: str
    is_discrete: bool = False
    load_pct: Optional[float] = None
    clock_mhz: Optional[float] = None
    temp_c: Optional[float] = None
    power_w: Optional[float] = None


_NUM_RE = re.compile(r"([-+]?\d+(?:[.,]\d+)?)")
_CORE_NUM_RE = re.compile(r"core\s*#?(\d+)", re.IGNORECASE)
_ANY_NUM_RE = re.compile(r"(\d+)")
_IGPU_TOKENS = ("uhd", "iris", "integrated", "vega", "radeon(tm) graphics", "hd graphics")
_DGPU_TOKENS = ("rtx", "gtx", "geforce", "rx ", "arc a", "arc b", "quadro")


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


def _is_discrete_gpu_name(name: str, sensor_id: str = "") -> bool:
    low = (name or "").lower()
    sid = (sensor_id or "").lower()
    if "integrated" in sid:
        return False
    if "nvidia" in sid or any(tok in low for tok in _DGPU_TOKENS):
        return True
    if any(tok in low for tok in _IGPU_TOKENS):
        return False
    return False


def _pick_best_gpu(candidates: List[_GPUNodeStats]) -> Optional[_GPUNodeStats]:
    if not candidates:
        return None
    if len(candidates) == 1:
        return candidates[0]
    # Prefer discrete GPUs over integrated GPUs, then highest active power/load
    candidates.sort(
        key=lambda g: (
            1 if g.is_discrete else 0,
            1 if (g.load_pct is not None or g.temp_c is not None) else 0,
            g.power_w or 0.0,
            g.load_pct or 0.0,
        ),
        reverse=True,
    )
    return candidates[0]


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


def _ensure_lhm_headless_config(lhm_exe: Path, http_url: str, enable_gpu: bool = True) -> None:
    """Create or update LibreHardwareMonitor.config safely (XML-escaped) for headless HTTP mode."""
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
        "gpuMenuItem": "true" if enable_gpu else "false",
        "mainboardMenuItem": "false",
        "ramMenuItem": "false",
        "hddMenuItem": "false",
        "storageMenuItem": "false",
        "nicMenuItem": "false",
        "fanControllerMenuItem": "false",
        "psuMenuItem": "false",
        "batteryMenuItem": "false",
        "plotMenuItem": "false",
        "logSensorsMenuItem": "false",
    }

    cfg_path = lhm_exe.parent / "LibreHardwareMonitor.config"
    existing: Dict[str, str] = {}
    existing_text: Optional[str] = None
    if cfg_path.is_file():
        try:
            existing_text = cfg_path.read_text(encoding="utf-8")
            root = ET.fromstring(existing_text)
            app_settings = root.find("appSettings")
            if app_settings is not None:
                for elem in app_settings.findall("add"):
                    k = elem.attrib.get("key")
                    v = elem.attrib.get("value")
                    if k is not None and v is not None:
                        # Drop bloated sensor plot/history entries while keeping user settings
                        if k.endswith("/values") or k.endswith("/plot"):
                            continue
                        existing[k] = v
        except Exception as exc:
            log_warning("lhm.config", f"Resetting unreadable {cfg_path}: {exc}")
            existing = {}
            existing_text = None

    existing.update(desired)

    lines = ['<?xml version="1.0" encoding="utf-8"?>', "<configuration>", "  <appSettings>"]
    for k, v in existing.items():
        lines.append(f"    <add key={quoteattr(str(k))} value={quoteattr(str(v))} />")
    lines.extend(["  </appSettings>", "</configuration>", ""])
    rendered = "\n".join(lines)
    if existing_text == rendered:
        return
    try:
        atomic_write_text(cfg_path, rendered, encoding="utf-8")
    except Exception as exc:
        log_exception("_ensure_lhm_headless_config", exc)


class LibreHardwareMonitorCollector:
    """Reads CPU temps/clocks and optional GPU telemetry from LibreHardwareMonitor."""

    def __init__(
        self,
        dll_path: Optional[str] = None,
        http_url: str = "http://localhost:8085/data.json",
        auto_launch: bool = True,
        enable_gpu: bool = True,
        skip_connect: bool = False,
    ) -> None:
        self._dll_path = _discover_lhm_dll(dll_path)
        self._exe_path = _discover_lhm_exe(dll_path)
        self._http_url = http_url
        self._auto_launch = auto_launch
        self._enable_gpu = bool(enable_gpu)
        self._computer = None
        self._sensor_type_enum = None
        self._hw_type_enum = None
        self._spawned_proc: Optional[subprocess.Popen] = None
        self._http_conn: Optional[http.client.HTTPConnection] = None
        self._last_http_retry = 0.0
        self._http_failures = 0
        self._retry_interval_sec = 1.5

        parsed = urlparse(http_url) if http_url else None
        self._url_scheme = (parsed.scheme.lower() if parsed and parsed.scheme else "http")
        self._url_host = (parsed.hostname if parsed and parsed.hostname else "127.0.0.1")
        self._url_port = (parsed.port if parsed and parsed.port else (443 if self._url_scheme == "https" else 8085))
        self._url_path = (parsed.path if parsed and parsed.path else "/data.json")
        if parsed and parsed.query:
            self._url_path = f"{self._url_path}?{parsed.query}"

        self.backend = "None"
        self.detail = "Skipped (HWiNFO64 active)" if skip_connect else "Not active"
        self.active = False
        self._last_metrics = LHMMetrics()

        if skip_connect:
            return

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
            computer.IsGpuEnabled = self._enable_gpu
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
            log_exception("LibreHardwareMonitorCollector._try_init_dll", exc)
            return False

    def _fetch_http_json(self, timeout: float = 0.25) -> Optional[Dict[str, Any]]:
        if not self._http_url:
            return None
        try:
            if self._http_conn is None:
                conn_cls = (
                    http.client.HTTPSConnection
                    if self._url_scheme == "https"
                    else http.client.HTTPConnection
                )
                self._http_conn = conn_cls(self._url_host, self._url_port, timeout=timeout)
            self._http_conn.request(
                "GET",
                self._url_path,
                headers={"User-Agent": "PerfMon/1.0", "Connection": "keep-alive"},
            )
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
        data = self._fetch_http_json(timeout=0.18)
        if data is not None:
            self.backend = "LHM HTTP"
            self.detail = f"Connected to {self._http_url}"
            self.active = True
            self._http_failures = 0
            self._retry_interval_sec = 1.5
            self._last_metrics = self._parse_http_tree(data)
            return True
        return False

    def _try_spawn_lhm_exe(self) -> bool:
        if self._exe_path is None or os.name != "nt":
            return False
        if not is_windows_admin():
            self.detail = "Run as Administrator to auto-start CPU temp sensor"
            return False

        _ensure_lhm_headless_config(self._exe_path, self._http_url, enable_gpu=self._enable_gpu)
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
            self._retry_interval_sec = 1.5
            self.detail = "Starting LibreHardwareMonitor sensor server..."
            return True
        except Exception as exc:
            self.detail = f"Failed to start LibreHardwareMonitor.exe ({exc})"
            log_exception("LibreHardwareMonitorCollector._try_spawn_lhm_exe", exc)
            return False

    def collect(self) -> LHMMetrics:
        if not self.active:
            now = time.monotonic()
            if self._http_url and (now - self._last_http_retry) >= self._retry_interval_sec:
                self._last_http_retry = now
                if self._try_init_http():
                    return self._last_metrics
                if self._spawned_proc is not None and self._spawned_proc.poll() is not None:
                    rc = self._spawned_proc.returncode
                    self._spawned_proc = None
                    self.detail = f"LHM exited (code {rc} — check .NET 10 Desktop Runtime)"
                    self._retry_interval_sec = 10.0
                elif self._spawned_proc is None:
                    # Progressive backoff so failed HTTP probes don't stall fast polling every 1.5s
                    self._retry_interval_sec = min(15.0, self._retry_interval_sec * 1.8)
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
        cpu_temps: Dict[str, Tuple[str, float]] = {}
        cpu_powers: Dict[str, Tuple[str, float]] = {}
        cpu_clocks: Dict[str, Tuple[str, float]] = {}
        gpu_nodes: List[_GPUNodeStats] = []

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
                        sid = str(getattr(sensor, "Identifier", sname))
                        if sensor.SensorType == SensorType.Temperature:
                            cpu_temps[sid] = (sname, val)
                        elif sensor.SensorType == SensorType.Power:
                            cpu_powers[sid] = (sname, val)
                        elif sensor.SensorType == SensorType.Clock:
                            if "core" in sname.lower() and val > 100:
                                cpu_clocks[sid] = (sname, round(val, 1))

                elif hw.HardwareType in (
                    HardwareType.GpuNvidia,
                    HardwareType.GpuAmd,
                    HardwareType.GpuIntel,
                ):
                    gname = str(hw.Name)
                    gstat = _GPUNodeStats(
                        name=gname,
                        is_discrete=(
                            hw.HardwareType == HardwareType.GpuNvidia
                            or _is_discrete_gpu_name(gname)
                        ),
                    )
                    for sensor in hw.Sensors:
                        if sensor.Value is None:
                            continue
                        val = float(sensor.Value)
                        sname = str(sensor.Name).lower()
                        if sensor.SensorType == SensorType.Temperature and ("core" in sname or gstat.temp_c is None):
                            gstat.temp_c = round(val, 1)
                        elif sensor.SensorType == SensorType.Load and ("core" in sname or "d3d 3d" in sname or gstat.load_pct is None):
                            gstat.load_pct = round(val, 1)
                        elif sensor.SensorType == SensorType.Clock and ("core" in sname or gstat.clock_mhz is None):
                            gstat.clock_mhz = round(val, 1)
                        elif sensor.SensorType == SensorType.Power and ("package" in sname or "core" in sname or gstat.power_w is None):
                            gstat.power_w = round(val, 1)
                    gpu_nodes.append(gstat)
        except Exception as exc:
            log_exception("LibreHardwareMonitorCollector._collect_dll", exc)
            return self._last_metrics

        chosen_gpu = _pick_best_gpu(gpu_nodes)
        if chosen_gpu is not None:
            out.gpu_name = chosen_gpu.name
            out.gpu_load_pct = chosen_gpu.load_pct
            out.gpu_clock_mhz = chosen_gpu.clock_mhz
            out.gpu_temp_c = chosen_gpu.temp_c
            out.gpu_power_w = chosen_gpu.power_w

        self._finalize_cpu_metrics(out, cpu_temps, cpu_powers, cpu_clocks)
        return out

    def _collect_http(self) -> LHMMetrics:
        data = self._fetch_http_json(timeout=0.25)
        if data is not None:
            self._http_failures = 0
            return self._parse_http_tree(data)
        self._http_failures += 1
        if self._http_failures >= 2:
            # Mark disconnected instead of serving dangerously frozen temps forever
            self.active = False
            self.detail = "LHM HTTP disconnected — reconnecting..."
            self._retry_interval_sec = 2.0
            return LHMMetrics()
        return self._last_metrics

    def _parse_http_tree(self, root: Dict[str, Any]) -> LHMMetrics:
        out = LHMMetrics()
        cpu_temps: Dict[str, Tuple[str, float]] = {}
        cpu_powers: Dict[str, Tuple[str, float]] = {}
        cpu_clocks: Dict[str, Tuple[str, float]] = {}
        gpu_nodes: Dict[str, _GPUNodeStats] = {}
        seq_counter = 0

        def _gpu_key_from_sensor(sensor_id: str, fallback: str) -> str:
            parts = sensor_id.split("/")
            if len(parts) >= 3:
                return f"{parts[1]}/{parts[2]}"
            return fallback

        def walk(
            node: Dict[str, Any],
            hw_kind: Optional[str] = None,
            category: Optional[str] = None,
            gpu_group: Optional[str] = None,
        ) -> None:
            nonlocal seq_counter
            seq_counter += 1
            text = str(node.get("Text", ""))
            low = text.lower()
            img = str(node.get("ImageURL", "")).lower()
            sensor_id = str(node.get("SensorId", "")).lower()
            has_children = bool(node.get("Children"))

            # Determine hardware group (SensorId is authoritative in LHM, followed by ImageURL & Text)
            if sensor_id.startswith(("/intelcpu/", "/amdcpu/", "/cpu/")):
                hw_kind = "cpu"
            elif sensor_id.startswith(("/gpu-", "/nvidiagpu/", "/atigpu/", "/intelgpu/")):
                hw_kind = "gpu"
            elif "cpu.png" in img or (
                has_children
                and any(tok in low for tok in ("ryzen", "core ultra", "core i", "xeon", "epyc", "processor"))
            ):
                hw_kind = "cpu"
            elif (
                any(tok in img for tok in ("nvidia.png", "ati.png"))
                or (
                    "intel.png" in img
                    and has_children
                    and any(tok in low for tok in ("arc", "iris", "uhd", "hd graphics", "gpu"))
                )
                or (
                    has_children
                    and any(tok in low for tok in ("geforce", "rtx", "gtx", "radeon", "iris", "uhd graphics", "arc "))
                )
            ):
                hw_kind = "gpu"
                if has_children and low not in ("temperatures", "clocks", "load", "powers", "voltages", "data", "factors"):
                    gpu_group = text
                    if text not in gpu_nodes:
                        gpu_nodes[text] = _GPUNodeStats(
                            name=text,
                            is_discrete=_is_discrete_gpu_name(text),
                        )

            if low in ("temperatures", "clocks", "load", "powers"):
                category = low
            elif has_children and low in (
                "voltages",
                "data",
                "smalldata",
                "factors",
                "levels",
                "throughput",
                "fans",
                "controls",
                "timespans",
            ):
                return

            eff_cat = category
            if "/temperature/" in sensor_id:
                eff_cat = "temperatures"
            elif "/clock/" in sensor_id:
                eff_cat = "clocks"
            elif "/load/" in sensor_id:
                eff_cat = "load"
            elif "/power/" in sensor_id:
                eff_cat = "powers"

            if eff_cat and not has_children:
                value_str = str(node.get("Value", ""))
                val = _parse_sensor_float(value_str)
            else:
                val = None
            if val is not None and eff_cat and not has_children:
                key = sensor_id if sensor_id else f"{text}#{seq_counter}"
                if hw_kind == "cpu":
                    if eff_cat == "temperatures":
                        cpu_temps[key] = (text, val)
                    elif eff_cat == "powers":
                        cpu_powers[key] = (text, val)
                    elif eff_cat == "clocks" and "core" in low and val > 100:
                        cpu_clocks[key] = (text, round(val, 1))
                elif hw_kind == "gpu":
                    gkey = gpu_group or _gpu_key_from_sensor(sensor_id, "gpu0")
                    gstat = gpu_nodes.get(gkey)
                    if gstat is None:
                        gstat = _GPUNodeStats(
                            name=gkey,
                            is_discrete=_is_discrete_gpu_name(gkey, sensor_id),
                        )
                        gpu_nodes[gkey] = gstat
                    elif _is_discrete_gpu_name(gstat.name, sensor_id):
                        gstat.is_discrete = True
                    if eff_cat == "temperatures" and ("core" in low or "package" in low or gstat.temp_c is None):
                        gstat.temp_c = round(val, 1)
                    elif eff_cat == "load" and ("core" in low or "d3d 3d" in low or gstat.load_pct is None):
                        gstat.load_pct = round(val, 1)
                    elif eff_cat == "clocks" and ("core" in low or gstat.clock_mhz is None):
                        gstat.clock_mhz = round(val, 1)
                    elif eff_cat == "powers" and ("package" in low or "core" in low or gstat.power_w is None):
                        gstat.power_w = round(val, 1)

            for child in node.get("Children", []) or []:
                if isinstance(child, dict):
                    walk(child, hw_kind, category, gpu_group)

        walk(root)
        chosen_gpu = _pick_best_gpu(list(gpu_nodes.values()))
        if chosen_gpu is not None:
            out.gpu_name = chosen_gpu.name
            out.gpu_load_pct = chosen_gpu.load_pct
            out.gpu_clock_mhz = chosen_gpu.clock_mhz
            out.gpu_temp_c = chosen_gpu.temp_c
            out.gpu_power_w = chosen_gpu.power_w

        self._finalize_cpu_metrics(out, cpu_temps, cpu_powers, cpu_clocks)
        return out

    @classmethod
    def _finalize_cpu_metrics(
        cls,
        out: LHMMetrics,
        cpu_temps: Dict[str, Tuple[str, float]],
        cpu_powers: Dict[str, Tuple[str, float]],
        cpu_clocks: Dict[str, Tuple[str, float]],
    ) -> None:
        out.cpu_temp_c = cls._select_best_cpu_temp(list(cpu_temps.values()))
        out.cpu_power_w = cls._select_best_cpu_power(list(cpu_powers.values()))

        clock_map, clock_fallback = cls._extract_per_core_sensors_keyed(
            list(cpu_clocks.values()), min_val=100.0, max_val=10000.0, is_clock=True
        )
        temp_map, _ = cls._extract_per_core_sensors_keyed(
            list(cpu_temps.values()), min_val=5.0, max_val=130.0, is_clock=False
        )

        all_keys = sorted(set(clock_map.keys()) | set(temp_map.keys()))
        if all_keys:
            out.cpu_core_labels = [
                (clock_map[k][0] if k in clock_map else temp_map[k][0]) for k in all_keys
            ]
            if clock_map:
                out.cpu_per_core_clock_mhz = [clock_map[k][1] if k in clock_map else None for k in all_keys]
                valid_clks = [v for v in out.cpu_per_core_clock_mhz if v is not None]
                if valid_clks:
                    out.cpu_avg_clock_mhz = round(sum(valid_clks) / len(valid_clks), 1)
                    out.cpu_max_clock_mhz = round(max(valid_clks), 1)
            if temp_map:
                out.cpu_per_core_temp_c = [temp_map[k][1] if k in temp_map else None for k in all_keys]
        elif clock_fallback:
            vals = [v for _, v in clock_fallback]
            out.cpu_per_core_clock_mhz = list(vals)
            out.cpu_avg_clock_mhz = round(sum(vals) / len(vals), 1)
            out.cpu_max_clock_mhz = round(max(vals), 1)
            out.cpu_core_labels = [lbl for lbl, _ in clock_fallback]

    @staticmethod
    def _extract_per_core_sensors_keyed(
        sensors: List[Tuple[str, float]],
        min_val: float,
        max_val: float,
        is_clock: bool,
    ) -> Tuple[Dict[Tuple[int, int], Tuple[str, float]], List[Tuple[str, float]]]:
        """Extract per-core readings keyed by (tier, core_num) for exact clock/temp alignment."""
        excluded = ("distance", "tjmax", "average", "avg", "max", "min", "tctl", "tdie", "package", "effective", "bus")
        matched: Dict[Tuple[int, int], Tuple[str, float]] = {}
        fallback: List[Tuple[str, float]] = []
        for name, val in sensors:
            if not (min_val < val < max_val):
                continue
            low = name.lower()
            if "core" not in low:
                continue
            if any(tok in low for tok in excluded):
                continue
            num_match = _CORE_NUM_RE.search(name) or _ANY_NUM_RE.search(name)
            if num_match:
                num = int(num_match.group(1))
                tier = 0 if "p-core" in low else (1 if "e-core" in low else 2)
                key = (tier, num)
                if key in matched:
                    continue
                short_lbl = re.sub(r"^cpu\s+", "", name.strip(), flags=re.IGNORECASE)
                matched[key] = (short_lbl, round(val, 1))
            elif is_clock:
                fallback.append((name.strip(), round(val, 1)))
        return matched, fallback

    @staticmethod
    def _select_best_cpu_power(cpu_powers: List[Tuple[str, float]]) -> Optional[float]:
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
        lowered = [(k.lower(), v) for k, v in cpu_powers]
        for key in preferred:
            for name, val in lowered:
                if key in name and 0.0 < val < 600.0:
                    return round(val, 1)
        valid = [v for _, v in cpu_powers if 0.0 < v < 600.0]
        return round(max(valid), 1) if valid else None

    @staticmethod
    def _select_best_cpu_temp(cpu_temps: List[Tuple[str, float]]) -> Optional[float]:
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
        lowered = [(k.lower(), v) for k, v in cpu_temps]
        for key in preferred:
            for name, val in lowered:
                if key in name and 5.0 < val < 130.0:
                    return round(val, 1)
        valid = [v for _, v in cpu_temps if 5.0 < v < 130.0]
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
