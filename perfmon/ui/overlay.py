"""Compatibility exports for the separated Base App and In-Game Overlay."""

from .app import PerformanceMonitorApp
from .hud import InGameOverlayWindow

# Backwards-compatible alias
PerformanceOverlayApp = PerformanceMonitorApp

__all__ = ["PerformanceMonitorApp", "PerformanceOverlayApp", "InGameOverlayWindow"]
