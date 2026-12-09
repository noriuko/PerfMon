"""GPU telemetry collector using NVIDIA NVML (nvidia-ml-py) with clean fallback."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

try:
    import pynvml
except ImportError:  # pragma: no cover
    pynvml = None


@dataclass
class GPUFastMetrics:
    gpu_name: Optional[str] = None
    gpu_load_pct: Optional[float] = None
    gpu_clock_mhz: Optional[float] = None
    gpu_mem_clock_mhz: Optional[float] = None
    gpu_thermal_throttle_flag: bool = False


@dataclass
class GPUSlowMetrics:
    gpu_temp_c: Optional[float] = None
    gpu_power_w: Optional[float] = None
    gpu_vram_used_mb: Optional[float] = None
    gpu_vram_total_mb: Optional[float] = None


class NVMLGPUCollector:
    """Near-zero-overhead NVIDIA GPU reader via official NVML."""

    # Bitmask constants from nvml.h for hardware/software thermal slowdown
    _THERMAL_THROTTLE_MASK = (
        getattr(pynvml, "nvmlClocksThrottleReasonSwThermalSlowdown", 0x20)
        | getattr(pynvml, "nvmlClocksThrottleReasonHwThermalSlowdown", 0x40)
    )

    def __init__(self, device_index: int = 0) -> None:
        self.active = False
        self.backend = "None"
        self.detail = "NVML not available"
        self.gpu_name: Optional[str] = None
        self._handle = None
        self._last_slow = GPUSlowMetrics()
        self._init_nvml(device_index)

    def _init_nvml(self, device_index: int) -> None:
        if pynvml is None:
            self.detail = "nvidia-ml-py package not installed"
            return
        try:
            pynvml.nvmlInit()
            count = pynvml.nvmlDeviceGetCount()
            if count <= 0:
                self.detail = "No NVIDIA GPU detected"
                pynvml.nvmlShutdown()
                return
            idx = min(device_index, count - 1)
            self._handle = pynvml.nvmlDeviceGetHandleByIndex(idx)
            raw_name = pynvml.nvmlDeviceGetName(self._handle)
            self.gpu_name = raw_name.decode("utf-8", errors="ignore") if isinstance(raw_name, bytes) else str(raw_name)
            self.active = True
            self.backend = "NVML"
            self.detail = f"NVML ({self.gpu_name})"
            self._last_slow = self.collect_slow()
        except Exception as exc:
            self.detail = f"NVML unavailable ({exc})"
            self.active = False

    def collect_fast(self) -> GPUFastMetrics:
        if not self.active or self._handle is None:
            return GPUFastMetrics()

        load_pct: Optional[float] = None
        clock_mhz: Optional[float] = None
        mem_clock_mhz: Optional[float] = None
        thermal_flag = False

        try:
            util = pynvml.nvmlDeviceGetUtilizationRates(self._handle)
            load_pct = float(util.gpu)
        except Exception:
            pass

        try:
            clock_mhz = float(pynvml.nvmlDeviceGetClockInfo(self._handle, pynvml.NVML_CLOCK_GRAPHICS))
        except Exception:
            pass

        try:
            mem_clock_mhz = float(pynvml.nvmlDeviceGetClockInfo(self._handle, pynvml.NVML_CLOCK_MEM))
        except Exception:
            pass

        try:
            reasons = pynvml.nvmlDeviceGetCurrentClocksThrottleReasons(self._handle)
            thermal_flag = bool(reasons & self._THERMAL_THROTTLE_MASK)
        except Exception:
            pass

        return GPUFastMetrics(
            gpu_name=self.gpu_name,
            gpu_load_pct=load_pct,
            gpu_clock_mhz=clock_mhz,
            gpu_mem_clock_mhz=mem_clock_mhz,
            gpu_thermal_throttle_flag=thermal_flag,
        )

    def collect_slow(self) -> GPUSlowMetrics:
        if not self.active or self._handle is None:
            return self._last_slow

        temp_c: Optional[float] = None
        power_w: Optional[float] = None
        vram_used_mb: Optional[float] = None
        vram_total_mb: Optional[float] = None

        try:
            temp_c = float(pynvml.nvmlDeviceGetTemperature(self._handle, pynvml.NVML_TEMPERATURE_GPU))
        except Exception:
            pass

        try:
            power_mw = pynvml.nvmlDeviceGetPowerUsage(self._handle)
            power_w = round(float(power_mw) / 1000.0, 1)
        except Exception:
            pass

        try:
            mem = pynvml.nvmlDeviceGetMemoryInfo(self._handle)
            vram_used_mb = round(mem.used / (1024 * 1024), 1)
            vram_total_mb = round(mem.total / (1024 * 1024), 1)
        except Exception:
            pass

        self._last_slow = GPUSlowMetrics(
            gpu_temp_c=temp_c,
            gpu_power_w=power_w,
            gpu_vram_used_mb=vram_used_mb,
            gpu_vram_total_mb=vram_total_mb,
        )
        return self._last_slow

    @property
    def last_slow(self) -> GPUSlowMetrics:
        return self._last_slow

    def close(self) -> None:
        if self.active and pynvml is not None:
            try:
                pynvml.nvmlShutdown()
            except Exception:
                pass
        self.active = False
        self._handle = None
