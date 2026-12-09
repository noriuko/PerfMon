"""Fixed-capacity rolling ring buffer for time-series hardware & FPS telemetry."""

from __future__ import annotations

from collections import deque
from typing import Callable, Deque, List, Optional

from ..models import TelemetrySample


class TelemetryRingBuffer:
    """Maintains the last N seconds of TelemetrySample snapshots in O(1) memory."""

    def __init__(self, max_seconds: float = 20.0, fast_interval_ms: int = 250) -> None:
        self.max_seconds = max(5.0, float(max_seconds))
        interval_sec = max(0.05, fast_interval_ms / 1000.0)
        maxlen = max(20, int(self.max_seconds / interval_sec) + 8)
        self._buf: Deque[TelemetrySample] = deque(maxlen=maxlen)

    def append(self, sample: TelemetrySample) -> None:
        self._buf.append(sample)
        cutoff = sample.timestamp - self.max_seconds
        while len(self._buf) > 2 and self._buf[0].timestamp < cutoff:
            self._buf.popleft()

    def __len__(self) -> int:
        return len(self._buf)

    def clear(self) -> None:
        self._buf.clear()

    def all_samples(self) -> List[TelemetrySample]:
        return list(self._buf)

    def recent(self, count: int = 2) -> List[TelemetrySample]:
        """Return up to the last `count` samples (most recent at the end)."""
        if count <= 0 or not self._buf:
            return []
        items = list(self._buf)
        return items[-count:]

    def baseline(self, window_sec: float = 10.0, exclude_latest: int = 2) -> List[TelemetrySample]:
        """Return samples from the preceding `window_sec`, excluding the latest spike window."""
        if len(self._buf) <= exclude_latest:
            return []
        items = list(self._buf)
        latest_ts = items[-1].timestamp
        pool = items[:-exclude_latest] if exclude_latest > 0 else items
        cutoff = latest_ts - window_sec
        return [s for s in pool if s.timestamp >= cutoff]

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
