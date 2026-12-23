"""Fixed-capacity rolling ring buffer for time-series hardware & FPS telemetry."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from typing import Callable, Deque, List, Optional

from ..models import TelemetrySample


def sample_time(sample: TelemetrySample) -> float:
    """Return monotonic timestamp when available (NTP-safe), else wall-clock timestamp."""
    return sample.monotonic_ts if sample.monotonic_ts is not None else sample.timestamp


@dataclass(slots=True)
class BaselineStats:
    """Single-pass rolling baseline statistics computed from the ring buffer."""

    frame_time_ms: Optional[float] = None
    cpu_clock_mhz: Optional[float] = None
    gpu_clock_mhz: Optional[float] = None
    gpu_load_pct: Optional[float] = None
    page_reads_per_sec: Optional[float] = None


def _robust_median_mean(vals: List[float], prefer_high_tail: bool = False) -> Optional[float]:
    """Compute a spike-resistant baseline mean using median trimming where enough samples exist."""
    n = len(vals)
    if n == 0:
        return None
    if n < 6:
        return sum(vals) / n
    s = sorted(vals)
    if prefer_high_tail:
        # For clocks/GPU load, drop bottom 25% so ongoing throttling doesn't depress its own baseline
        cut = max(0, n // 4)
        sub = s[cut:]
        return sum(sub) / len(sub) if sub else s[-1]
    # For frame times / page reads, use middle-to-lower 80% so prolonged spikes don't inflate baseline
    hi = max(1, int(n * 0.85))
    sub = s[:hi]
    return sum(sub) / len(sub) if sub else s[0]


class TelemetryRingBuffer:
    """Maintains the last N seconds of TelemetrySample snapshots in O(1) memory."""

    def __init__(self, max_seconds: float = 20.0, fast_interval_ms: int = 250) -> None:
        self.max_seconds = max(5.0, float(max_seconds))
        interval_sec = max(0.05, fast_interval_ms / 1000.0)
        maxlen = max(20, int(self.max_seconds / interval_sec) + 8)
        self._buf: Deque[TelemetrySample] = deque(maxlen=maxlen)

    def append(self, sample: TelemetrySample) -> None:
        if self._buf and sample_time(sample) < sample_time(self._buf[-1]) - 1.0:
            # Clock jump or mode reset -> clear stale history
            self._buf.clear()
        self._buf.append(sample)
        cutoff = sample_time(sample) - self.max_seconds
        while len(self._buf) > 2 and sample_time(self._buf[0]) < cutoff:
            self._buf.popleft()

    def __len__(self) -> int:
        return len(self._buf)

    def clear(self) -> None:
        self._buf.clear()

    def all_samples(self) -> List[TelemetrySample]:
        return list(self._buf)

    def recent(self, count: int = 2) -> List[TelemetrySample]:
        """Return up to the last `count` samples (most recent at the end) without copying full deque."""
        n = len(self._buf)
        if count <= 0 or n == 0:
            return []
        take = min(count, n)
        out: List[TelemetrySample] = []
        it = reversed(self._buf)
        for _ in range(take):
            out.append(next(it))
        out.reverse()
        return out

    def baseline(self, window_sec: float = 10.0, exclude_latest: int = 2) -> List[TelemetrySample]:
        """Return samples from the preceding `window_sec`, excluding the latest spike window."""
        n = len(self._buf)
        if n <= exclude_latest:
            return []
        latest_ts = sample_time(self._buf[-1])
        cutoff = latest_ts - window_sec
        out: List[TelemetrySample] = []
        it = reversed(self._buf)
        for _ in range(max(0, exclude_latest)):
            next(it, None)
        for s in it:
            if sample_time(s) < cutoff:
                break
            out.append(s)
        out.reverse()
        return out

    def baseline_frame_time_ms(self, window_sec: float = 10.0, exclude_latest: int = 2) -> Optional[float]:
        """Compute only the spike-resistant rolling baseline frame time (fast path)."""
        pool = self.baseline(window_sec, exclude_latest)
        if not pool:
            return None
        fts = [s.fps.frame_time_ms for s in pool if s.fps.frame_time_ms is not None and s.fps.frame_time_ms > 0]
        return _robust_median_mean(fts, prefer_high_tail=False)

    def baseline_stats(self, window_sec: float = 10.0, exclude_latest: int = 2) -> BaselineStats:
        """Compute all rolling baseline metrics in a single reverse pass (spike-resistant)."""
        pool = self.baseline(window_sec, exclude_latest)
        if not pool:
            return BaselineStats()

        fts: List[float] = []
        cpu_clks: List[float] = []
        gpu_clks: List[float] = []
        gpu_loads: List[float] = []
        page_reads: List[float] = []

        for s in pool:
            ft = s.fps.frame_time_ms
            if ft is not None and ft > 0:
                fts.append(ft)
            if s.cpu_clock_mhz is not None and s.cpu_clock_mhz > 0:
                cpu_clks.append(s.cpu_clock_mhz)
            if s.gpu_clock_mhz is not None and s.gpu_clock_mhz > 0:
                gpu_clks.append(s.gpu_clock_mhz)
            if s.gpu_load_pct is not None:
                gpu_loads.append(s.gpu_load_pct)
            page_reads.append(s.page_reads_per_sec)

        return BaselineStats(
            frame_time_ms=_robust_median_mean(fts, prefer_high_tail=False),
            cpu_clock_mhz=_robust_median_mean(cpu_clks, prefer_high_tail=True),
            gpu_clock_mhz=_robust_median_mean(gpu_clks, prefer_high_tail=True),
            gpu_load_pct=_robust_median_mean(gpu_loads, prefer_high_tail=True),
            page_reads_per_sec=_robust_median_mean(page_reads, prefer_high_tail=False),
        )

    @staticmethod
    def _mean_attr(samples: List[TelemetrySample], getter: Callable[[TelemetrySample], Optional[float]]) -> Optional[float]:
        vals = [v for s in samples if (v := getter(s)) is not None]
        if not vals:
            return None
        return sum(vals) / len(vals)

    def rolling_avg_frame_time_ms(self, window_sec: float = 10.0, exclude_latest: int = 2) -> Optional[float]:
        return self._mean_attr(
            self.baseline(window_sec, exclude_latest),
            lambda s: s.fps.frame_time_ms,
        )

    def rolling_avg_cpu_clock_mhz(self, window_sec: float = 10.0, exclude_latest: int = 2) -> Optional[float]:
        return self._mean_attr(
            self.baseline(window_sec, exclude_latest),
            lambda s: s.cpu_clock_mhz,
        )

    def rolling_avg_gpu_clock_mhz(self, window_sec: float = 10.0, exclude_latest: int = 2) -> Optional[float]:
        return self._mean_attr(
            self.baseline(window_sec, exclude_latest),
            lambda s: s.gpu_clock_mhz,
        )

    def rolling_avg_gpu_load_pct(self, window_sec: float = 10.0, exclude_latest: int = 2) -> Optional[float]:
        return self._mean_attr(
            self.baseline(window_sec, exclude_latest),
            lambda s: s.gpu_load_pct,
        )

    def rolling_avg_page_reads(self, window_sec: float = 10.0, exclude_latest: int = 2) -> Optional[float]:
        return self._mean_attr(
            self.baseline(window_sec, exclude_latest),
            lambda s: s.page_reads_per_sec,
        )
