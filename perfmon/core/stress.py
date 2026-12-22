"""CPU/GPU stress-test engine, deterministic scoring, and local leaderboard persistence.

CPU workers execute native GIL-free C workloads (OpenSSL PBKDF2-HMAC-SHA512 + zlib
compression) in lightweight threads so:
  - All logical cores saturate cleanly (or exactly 1 thread in Single-Core mode).
  - Stopping the test halts every worker within milliseconds.
  - Frozen PyInstaller executables never spawn extra _MEI temp extractions.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
import uuid
import zlib
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from .io_utils import atomic_write_text, log_exception
from .recorder import RecordingSummary


MIN_STRESS_SECONDS = 10
MAX_STRESS_SECONDS = 3600  # 60 minutes

# Fixed deterministic payload (64 KiB) for cache/branch + SIMD/ALU stress
_ZLIB_PAYLOAD = bytes(((i * 37 + (i >> 3) * 13) & 0xFF) for i in range(65536))
_PBKDF_SEED = b"perfmon-stress-workload-v1-deterministic-seed" * 2
_PBKDF_SALT = b"perfmon-salt-2026"

# Calibration multipliers so scores read like familiar benchmark points:
#   - Modern single core (~300-350 units/s) -> ~1,500-1,750 pts
#   - 14-core laptop multi-core (~2,500-3,500 units/s) -> ~12,500-17,500 pts
#   - Fixed 1280x720 heavy raymarch shader (~30-250 FPS) -> ~3,000-25,000 pts
CPU_SCORE_SCALE = 5.0
GPU_SCORE_SCALE = 100.0

GPU_RESOLUTIONS: Dict[str, tuple[int, int]] = {
    "720p": (1280, 720),
    "1080p": (1920, 1080),
    "1440p": (2560, 1440),
}


def resolve_gpu_resolution(res_key: str) -> tuple[str, int, int]:
    key = res_key if res_key in GPU_RESOLUTIONS else "1080p"
    w, h = GPU_RESOLUTIONS[key]
    return key, w, h


@dataclass
class StressTestConfig:
    """User configuration for a single stress-test run."""

    name: str = ""
    duration_sec: int = 300  # Default 5 minutes
    single_core: bool = False
    enable_gpu: bool = True
    gpu_resolution: str = "1080p"  # "720p" | "1080p" | "1440p"
    max_cpu_temp_c: Optional[float] = 98.0  # Safety auto-stop threshold (None to disable)
    max_gpu_temp_c: Optional[float] = 92.0  # Safety auto-stop threshold (None to disable)

    @property
    def mode_key(self) -> str:
        if self.single_core:
            return "single_gpu" if self.enable_gpu else "single"
        return "multi_gpu" if self.enable_gpu else "multi"

    @property
    def mode_label(self) -> str:
        res_tag = f" ({self.gpu_resolution})" if self.enable_gpu else ""
        if self.single_core:
            return f"Single-Core + GPU{res_tag}" if self.enable_gpu else "Single-Core"
        return f"Multi-Core + GPU{res_tag}" if self.enable_gpu else "Multi-Core"


class CPUStressEngine:
    """Multi-threaded native-C CPU stress engine with instant cancellation."""

    def __init__(self, single_core: bool = False, thread_count: Optional[int] = None) -> None:
        self.single_core = bool(single_core)
        if thread_count is not None:
            self.thread_count = max(1, int(thread_count))
        elif self.single_core:
            self.thread_count = 1
        else:
            self.thread_count = max(1, os.cpu_count() or 4)

        self._stop_event = threading.Event()
        self._threads: List[threading.Thread] = []
        self._counts: List[int] = [0] * self.thread_count
        self._started_mono: float = 0.0
        self._stopped_mono: float = 0.0
        self._running: bool = False

    @property
    def running(self) -> bool:
        return self._running

    def start(self) -> None:
        if self._running:
            return
        self._stop_event.clear()
        self._counts = [0] * self.thread_count
        self._started_mono = time.monotonic()
        self._stopped_mono = 0.0
        self._running = True
        self._threads = []
        for idx in range(self.thread_count):
            t = threading.Thread(
                target=self._worker_loop,
                args=(idx,),
                name=f"PerfMonStressCPU-{idx}",
                daemon=True,
            )
            self._threads.append(t)
            t.start()

    def _worker_loop(self, idx: int) -> None:
        stop_ev = self._stop_event
        counts = self._counts
        salt = _PBKDF_SALT + bytes([idx & 0xFF])
        seed = _PBKDF_SEED
        payload = _ZLIB_PAYLOAD
        while not stop_ev.is_set():
            # Both calls release the Python GIL and execute in compiled C/SIMD
            hashlib.pbkdf2_hmac("sha512", seed, salt, 3000)
            if stop_ev.is_set():
                break
            zlib.compress(payload, 5)
            # Don't count an iteration that finished after Stop was signalled
            if stop_ev.is_set():
                break
            counts[idx] += 1

    def stop(self, timeout: float = 1.5) -> None:
        if not self._running:
            return
        self._stop_event.set()
        self._stopped_mono = time.monotonic()
        deadline = self._stopped_mono + max(0.05, float(timeout))
        for t in self._threads:
            remaining = max(0.0, deadline - time.monotonic())
            t.join(timeout=remaining)
        self._threads.clear()
        self._running = False

    def total_units(self) -> int:
        return sum(self._counts)

    def elapsed_sec(self) -> float:
        if self._started_mono <= 0.0:
            return 0.0
        end = time.monotonic() if self._running else (self._stopped_mono or time.monotonic())
        return max(0.001, end - self._started_mono)

    def units_per_sec(self) -> float:
        return self.total_units() / self.elapsed_sec()

    def current_score(self) -> int:
        return int(round(self.units_per_sec() * CPU_SCORE_SCALE))


def compute_clock_stability(summary: Optional[RecordingSummary]) -> Optional[float]:
    """Compare final-30% average CPU clock against initial-30% average CPU clock."""
    if summary is None or not summary.samples:
        return None
    clks = [s.cpu_clock_mhz for s in summary.samples if s.cpu_clock_mhz is not None and s.cpu_clock_mhz > 100.0]
    if len(clks) < 6:
        return None
    n = len(clks)
    seg = max(2, int(n * 0.30))
    early = sum(clks[:seg]) / seg
    late = sum(clks[-seg:]) / seg
    if early <= 0:
        return None
    return round(max(0.0, min(100.0, (late / early) * 100.0)), 1)


def compute_gpu_score(
    gpu_frames: int,
    elapsed_sec: float,
    gpu_enabled: bool,
    gpu_resolution: str = "720p",
) -> tuple[int, Optional[float]]:
    """Compute resolution-weighted GPU score and average FPS from rendered frames."""
    if not gpu_enabled or gpu_frames <= 0 or elapsed_sec <= 0.0:
        return 0, None
    _, w, h = resolve_gpu_resolution(gpu_resolution)
    pixel_scale = (w * h) / (1280.0 * 720.0)
    fps = round(gpu_frames / elapsed_sec, 1)
    return int(round(fps * pixel_scale * GPU_SCORE_SCALE)), fps


@dataclass
class StressResult:
    """Persisted stress-test run result for the in-app leaderboard."""

    id: str
    name: str
    timestamp: str
    mode_key: str
    mode_label: str
    single_core: bool
    gpu_enabled: bool
    duration_target_sec: int
    duration_actual_sec: float
    completed: bool
    cpu_score: int
    gpu_score: int
    total_score: int
    cpu_units_per_sec: float
    gpu_resolution: Optional[str] = None
    gpu_avg_fps: Optional[float] = None
    cpu_temp_avg_c: Optional[float] = None
    cpu_temp_max_c: Optional[float] = None
    cpu_power_avg_w: Optional[float] = None
    cpu_clock_avg_mhz: Optional[float] = None
    clock_stability_pct: Optional[float] = None
    gpu_temp_avg_c: Optional[float] = None
    gpu_temp_max_c: Optional[float] = None
    gpu_power_avg_w: Optional[float] = None
    hottest_core: Optional[str] = None
    recording_csv: Optional[str] = None
    gpu_error: Optional[str] = None
    aborted_reason: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: Dict[str, Any]) -> "StressResult":
        return cls(
            id=str(raw.get("id") or uuid.uuid4().hex[:10]),
            name=str(raw.get("name") or "Untitled Run"),
            timestamp=str(raw.get("timestamp") or ""),
            mode_key=str(raw.get("mode_key") or "multi_gpu"),
            mode_label=str(raw.get("mode_label") or "Multi-Core + GPU"),
            single_core=bool(raw.get("single_core", False)),
            gpu_enabled=bool(raw.get("gpu_enabled", True)),
            duration_target_sec=int(raw.get("duration_target_sec", 300)),
            duration_actual_sec=float(raw.get("duration_actual_sec", 0.0)),
            completed=bool(raw.get("completed", True)),
            cpu_score=int(raw.get("cpu_score", 0)),
            gpu_score=int(raw.get("gpu_score", 0)),
            total_score=int(raw.get("total_score", 0)),
            cpu_units_per_sec=float(raw.get("cpu_units_per_sec", 0.0)),
            gpu_resolution=raw.get("gpu_resolution"),
            gpu_avg_fps=raw.get("gpu_avg_fps"),
            cpu_temp_avg_c=raw.get("cpu_temp_avg_c"),
            cpu_temp_max_c=raw.get("cpu_temp_max_c"),
            cpu_power_avg_w=raw.get("cpu_power_avg_w"),
            cpu_clock_avg_mhz=raw.get("cpu_clock_avg_mhz"),
            clock_stability_pct=raw.get("clock_stability_pct"),
            gpu_temp_avg_c=raw.get("gpu_temp_avg_c"),
            gpu_temp_max_c=raw.get("gpu_temp_max_c"),
            gpu_power_avg_w=raw.get("gpu_power_avg_w"),
            hottest_core=raw.get("hottest_core"),
            recording_csv=raw.get("recording_csv"),
            gpu_error=raw.get("gpu_error"),
            aborted_reason=raw.get("aborted_reason"),
        )


def build_stress_result(
    cfg: StressTestConfig,
    cpu_engine: CPUStressEngine,
    gpu_frames: int,
    elapsed_sec: float,
    completed: bool,
    summary: Optional[RecordingSummary],
    recording_csv: Optional[Path] = None,
    gpu_error: Optional[str] = None,
    aborted_reason: Optional[str] = None,
) -> StressResult:
    """Assemble a complete StressResult from engine counters and recorded telemetry."""
    safe_elapsed = max(0.01, float(elapsed_sec))
    cpu_rate = round(cpu_engine.total_units() / safe_elapsed, 2)
    cpu_score = int(round(cpu_rate * CPU_SCORE_SCALE))
    res_key, _, _ = resolve_gpu_resolution(cfg.gpu_resolution)
    if gpu_error:
        gpu_score, gpu_fps = 0, None
    else:
        gpu_score, gpu_fps = compute_gpu_score(gpu_frames, safe_elapsed, cfg.enable_gpu, res_key)
    total_score = cpu_score + gpu_score

    hottest_core: Optional[str] = None
    if summary and summary.per_core_stats:
        temps_valid = [c for c in summary.per_core_stats if c.temp_max_c is not None]
        if temps_valid:
            hc = max(temps_valid, key=lambda c: c.temp_max_c or -1.0)
            hottest_core = f"{hc.label} ({hc.temp_max_c:.1f} °C)"

    clean_name = cfg.name.strip() or f"{cfg.mode_label} {datetime.now().strftime('%H:%M')}"

    return StressResult(
        id=uuid.uuid4().hex[:12],
        name=clean_name,
        timestamp=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        mode_key=cfg.mode_key,
        mode_label=cfg.mode_label,
        single_core=cfg.single_core,
        gpu_enabled=cfg.enable_gpu,
        duration_target_sec=int(cfg.duration_sec),
        duration_actual_sec=round(safe_elapsed, 1),
        completed=completed,
        cpu_score=cpu_score,
        gpu_score=gpu_score,
        total_score=total_score,
        cpu_units_per_sec=cpu_rate,
        gpu_resolution=res_key if cfg.enable_gpu else None,
        gpu_avg_fps=gpu_fps,
        cpu_temp_avg_c=summary.cpu_temp_avg_c if summary else None,
        cpu_temp_max_c=summary.cpu_temp_max_c if summary else None,
        cpu_power_avg_w=summary.cpu_power_avg_w if summary else None,
        cpu_clock_avg_mhz=summary.cpu_clock_avg_mhz if summary else None,
        clock_stability_pct=compute_clock_stability(summary),
        gpu_temp_avg_c=summary.gpu_temp_avg_c if summary else None,
        gpu_temp_max_c=summary.gpu_temp_max_c if summary else None,
        gpu_power_avg_w=summary.gpu_power_avg_w if summary else None,
        hottest_core=hottest_core,
        recording_csv=str(recording_csv) if recording_csv else None,
        gpu_error=gpu_error,
        aborted_reason=aborted_reason,
    )


class StressLeaderboardStore:
    """Local JSON persistence for named stress-test runs and ranked leaderboard queries."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)

    def load(self) -> List[StressResult]:
        if not self.path.is_file():
            return []
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(raw, list):
                return []
            return [StressResult.from_dict(item) for item in raw if isinstance(item, dict)]
        except Exception as exc:
            log_exception("StressLeaderboardStore.load", exc)
            return []

    def save_all(self, results: List[StressResult]) -> None:
        payload = [r.to_dict() for r in results]
        atomic_write_text(self.path, json.dumps(payload, indent=2), encoding="utf-8")

    def add(self, result: StressResult) -> List[StressResult]:
        items = self.load()
        items.append(result)
        self.save_all(items)
        return items

    def rename(self, result_id: str, new_name: str) -> List[StressResult]:
        items = self.load()
        clean = new_name.strip()
        if clean:
            for item in items:
                if item.id == result_id:
                    item.name = clean
                    break
            self.save_all(items)
        return items

    def delete(self, result_id: str) -> List[StressResult]:
        items = [r for r in self.load() if r.id != result_id]
        self.save_all(items)
        return items

    def ranked(self, mode_filter: Optional[str] = None, resolution_filter: Optional[str] = None) -> List[StressResult]:
        """Return results sorted highest Total Score first, optionally filtered by exact mode_key."""
        items = self.load()
        if mode_filter and mode_filter != "all":
            items = [r for r in items if r.mode_key == mode_filter]
        if resolution_filter and resolution_filter != "all":
            items = [r for r in items if r.gpu_resolution == resolution_filter]
        items.sort(key=lambda r: (r.total_score, r.cpu_score, r.timestamp), reverse=True)
        return items
