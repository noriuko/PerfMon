"""Shared atomic file I/O and lightweight lazy rotating debug logging."""

from __future__ import annotations

import logging
import os
import tempfile
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Optional

_LOGGER_NAME = "perfmon"
_HANDLER_INITIALIZED = False


def atomic_write_text(path: Path, text: str, encoding: str = "utf-8", newline: Optional[str] = None) -> None:
    """Write text atomically to `path` via a sibling temp file and os.replace."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Optional[Path] = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding=encoding,
            newline=newline,
            dir=str(target.parent),
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_path = Path(fh.name)
            fh.write(text)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        os.replace(str(tmp_path), str(target))
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


def _default_debug_log_path() -> Path:
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA")
        root = Path(base) / "PerfMon" / "logs" if base else Path.home() / "AppData" / "Local" / "PerfMon" / "logs"
    else:
        root = Path.home() / ".config" / "perfmon" / "logs"
    return root / "perfmon_debug.log"


def get_debug_logger() -> logging.Logger:
    """Return PerfMon's debug logger, attaching a rotating file handler lazily on first error."""
    global _HANDLER_INITIALIZED
    logger = logging.getLogger(_LOGGER_NAME)
    if not _HANDLER_INITIALIZED:
        _HANDLER_INITIALIZED = True
        logger.setLevel(logging.INFO)
        logger.propagate = False
        try:
            log_path = _default_debug_log_path()
            log_path.parent.mkdir(parents=True, exist_ok=True)
            handler = RotatingFileHandler(
                str(log_path),
                maxBytes=1_048_576,
                backupCount=2,
                encoding="utf-8",
            )
            handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
            logger.addHandler(handler)
        except Exception:
            logger.addHandler(logging.NullHandler())
    return logger


def log_warning(context: str, message: str) -> None:
    try:
        get_debug_logger().warning("%s: %s", context, message)
    except Exception:
        pass


def log_exception(context: str, exc: BaseException) -> None:
    try:
        get_debug_logger().error("%s: %s: %s", context, type(exc).__name__, exc)
    except Exception:
        pass
