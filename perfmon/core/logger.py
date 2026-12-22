"""Lightweight thread-safe JSONL and CSV persistence for classified lag-spike events."""

from __future__ import annotations

import csv
import json
import threading
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Deque, Iterable, List, Optional

from ..models import SpikeEvent
from .io_utils import log_exception


class SpikeLogger:
    """Appends classified SpikeEvent records to daily JSONL logs and exports CSV reports."""

    def __init__(self, log_dir: str | Path = "logs", max_memory_events: int = 1000, write_disk: bool = True) -> None:
        self.log_dir = Path(log_dir)
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self.events: Deque[SpikeEvent] = deque(maxlen=max_memory_events)
        self.write_disk = bool(write_disk)

    @property
    def current_log_path(self) -> Path:
        date_str = datetime.now().strftime("%Y-%m-%d")
        return self.log_dir / f"spikes_{date_str}.jsonl"

    def clear(self) -> None:
        with self._lock:
            self.events.clear()

    def events_snapshot(self) -> List[SpikeEvent]:
        with self._lock:
            return list(self.events)

    def log(self, event: SpikeEvent, write_disk: Optional[bool] = None) -> None:
        with self._lock:
            self.events.append(event)
        should_write = self.write_disk if write_disk is None else bool(write_disk)
        if not should_write:
            return
        record = {
            "timestamp": event.timestamp,
            "time_local": datetime.fromtimestamp(event.timestamp).isoformat(timespec="milliseconds"),
            "cause": event.cause.value,
            "severity": event.severity.value,
            "summary": event.summary,
            "frame_time_ms": event.frame_time_ms,
            "avg_frame_time_ms": event.avg_frame_time_ms,
            "fps": event.fps,
            "process_name": event.process_name,
            "secondary_causes": [c.value for c in event.secondary_causes],
            "metrics": event.metrics,
        }
        try:
            with self.current_log_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record) + "\n")
        except Exception as exc:
            log_exception("SpikeLogger.log", exc)

    @staticmethod
    def export_csv(events: Iterable[SpikeEvent], output_path: Path) -> Path:
        snapshot = list(events)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        with output_path.open("w", newline="", encoding="utf-8") as fh:
            writer = csv.writer(fh)
            writer.writerow(
                [
                    "Time",
                    "Process",
                    "Severity",
                    "Cause",
                    "PeakFrameTimeMs",
                    "AvgFrameTimeMs",
                    "FPS",
                    "Summary",
                    "SecondaryCauses",
                ]
            )
            for ev in snapshot:
                writer.writerow(
                    [
                        datetime.fromtimestamp(ev.timestamp).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3],
                        ev.process_name or "",
                        ev.severity.value,
                        ev.cause.value,
                        f"{ev.frame_time_ms:.2f}" if ev.frame_time_ms is not None else "",
                        f"{ev.avg_frame_time_ms:.2f}" if ev.avg_frame_time_ms is not None else "",
                        f"{ev.fps:.1f}" if ev.fps is not None else "",
                        ev.summary,
                        "; ".join(c.value for c in ev.secondary_causes),
                    ]
                )
        return output_path
