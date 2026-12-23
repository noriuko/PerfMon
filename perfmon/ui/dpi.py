"""Windows Per-Monitor V2 DPI awareness and Win32/DWM modern window utilities for Qt 6."""

from __future__ import annotations

import ctypes
import os
from ctypes import wintypes

# Win32 constants
DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = ctypes.c_void_p(-4)
GWL_EXSTYLE = -20
WS_EX_LAYERED = 0x00080000
WS_EX_TRANSPARENT = 0x00000020
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_NOACTIVATE = 0x08000000
SWP_NOMOVE = 0x0002
SWP_NOSIZE = 0x0001
SWP_NOZORDER = 0x0004
SWP_FRAMECHANGED = 0x0020
SWP_NOACTIVATE = 0x0010

# DWM attributes (Windows 10/11)
DWMWA_EXTENDED_FRAME_BOUNDS = 9
DWMWA_CLOAKED = 14
DWMWA_USE_IMMERSIVE_DARK_MODE = 20
DWMWA_WINDOW_CORNER_PREFERENCE = 33
DWMWA_BORDER_COLOR = 34
DWMWA_CAPTION_COLOR = 35
GW_HWNDPREV = 3

DWMWCP_DEFAULT = 0
DWMWCP_DONOTROUND = 1
DWMWCP_ROUND = 2
DWMWCP_ROUNDSMALL = 3

_dpi_initialized = False


def enable_dpi_awareness() -> None:
    """Enable Per-Monitor V2 DPI awareness on Windows BEFORE creating QApplication."""
    global _dpi_initialized
    if _dpi_initialized or os.name != "nt":
        return
    _dpi_initialized = True

    try:
        user32 = ctypes.windll.user32
        user32.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
        user32.SetProcessDpiAwarenessContext.restype = wintypes.BOOL
        if user32.SetProcessDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2):
            return
    except Exception:
        pass

    try:
        shcore = ctypes.windll.shcore
        shcore.SetProcessDpiAwareness(2)  # PROCESS_PER_MONITOR_DPI_AWARE
        return
    except Exception:
        pass

    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass


def scale_px(logical_px: float, scale: float) -> int:
    """Convert logical 96-DPI pixels to scaled pixels."""
    return max(1, int(round(logical_px * scale)))


def _hex_to_colorref(hex_color: str) -> int:
    """Convert '#RRGGBB' to Win32 COLORREF (0x00BBGGRR)."""
    h = hex_color.lstrip("#")
    r = int(h[0:2], 16)
    g = int(h[2:4], 16)
    b = int(h[4:6], 16)
    return (b << 16) | (g << 8) | r


def _get_top_hwnd(window) -> int:
    """Return top-level Win32 HWND for a QWidget."""
    hwnd = int(window.winId())
    if os.name == "nt":
        try:
            user32 = ctypes.windll.user32
            ga_root = 2
            return int(user32.GetAncestor(hwnd, ga_root) or hwnd)
        except Exception:
            pass
    return hwnd


def apply_modern_window_chrome(
    window,
    caption_hex: str = "#FAF7F2",
    border_hex: str = "#E5DEC9",
    rounded: bool = True,
    small_radius: bool = False,
    dark_mode: bool = False,
) -> None:
    """Apply Windows 11 titlebar theme, seamless caption color, and hardware rounded corners."""
    if os.name != "nt":
        return
    try:
        hwnd = _get_top_hwnd(window)
        dwmapi = ctypes.windll.dwmapi

        dark = ctypes.c_int(1 if dark_mode else 0)
        dwmapi.DwmSetWindowAttribute(hwnd, DWMWA_USE_IMMERSIVE_DARK_MODE, ctypes.byref(dark), ctypes.sizeof(dark))

        cap = ctypes.c_int(_hex_to_colorref(caption_hex))
        dwmapi.DwmSetWindowAttribute(hwnd, DWMWA_CAPTION_COLOR, ctypes.byref(cap), ctypes.sizeof(cap))

        brd = ctypes.c_int(_hex_to_colorref(border_hex))
        dwmapi.DwmSetWindowAttribute(hwnd, DWMWA_BORDER_COLOR, ctypes.byref(brd), ctypes.sizeof(brd))

        if rounded:
            pref = ctypes.c_int(DWMWCP_ROUNDSMALL if small_radius else DWMWCP_ROUND)
            dwmapi.DwmSetWindowAttribute(hwnd, DWMWA_WINDOW_CORNER_PREFERENCE, ctypes.byref(pref), ctypes.sizeof(pref))
    except Exception:
        pass


def configure_overlay_win32_style(
    window,
    click_through: bool = False,
    no_activate: bool = True,
) -> None:
    """Configure Win32 extended styles on the overlay (toolwindow, optional click-through, no-activate)."""
    if os.name != "nt":
        return
    try:
        user32 = ctypes.windll.user32
        hwnd = _get_top_hwnd(window)
        style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        style |= WS_EX_LAYERED | WS_EX_TOOLWINDOW
        if no_activate:
            style |= WS_EX_NOACTIVATE
        else:
            style &= ~WS_EX_NOACTIVATE

        if click_through:
            style |= WS_EX_TRANSPARENT
        else:
            style &= ~WS_EX_TRANSPARENT

        user32.SetWindowLongW(hwnd, GWL_EXSTYLE, style)
        user32.SetWindowPos(
            hwnd,
            0,
            0,
            0,
            0,
            0,
            SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_FRAMECHANGED | SWP_NOACTIVATE,
        )
    except Exception:
        pass


def is_window_occluded(window) -> bool:
    """Return True if `window` is hidden, minimized, or fully covered by another opaque window."""
    if os.name != "nt":
        return False
    try:
        if window.isMinimized() or not window.isVisible():
            return True
        if window.isActiveWindow():
            return False

        user32 = ctypes.windll.user32
        dwmapi = ctypes.windll.dwmapi
        our_hwnd = _get_top_hwnd(window)

        def _get_rect(h: int) -> wintypes.RECT:
            rc = wintypes.RECT()
            res = dwmapi.DwmGetWindowAttribute(h, DWMWA_EXTENDED_FRAME_BOUNDS, ctypes.byref(rc), ctypes.sizeof(rc))
            if res != 0:
                user32.GetWindowRect(h, ctypes.byref(rc))
            return rc

        our_rect = _get_rect(our_hwnd)
        if our_rect.right <= our_rect.left or our_rect.bottom <= our_rect.top:
            return True

        tol = 2
        hwnd = user32.GetWindow(our_hwnd, GW_HWNDPREV)
        steps = 0
        while hwnd and steps < 64:
            steps += 1
            if user32.IsWindowVisible(hwnd) and not user32.IsIconic(hwnd):
                exstyle = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
                if not (exstyle & (WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOOLWINDOW)):
                    cloaked = ctypes.c_int(0)
                    dwmapi.DwmGetWindowAttribute(hwnd, DWMWA_CLOAKED, ctypes.byref(cloaked), ctypes.sizeof(cloaked))
                    if cloaked.value == 0:
                        other = _get_rect(hwnd)
                        if (
                            other.left <= our_rect.left + tol
                            and other.top <= our_rect.top + tol
                            and other.right >= our_rect.right - tol
                            and other.bottom >= our_rect.bottom - tol
                        ):
                            return True
            hwnd = user32.GetWindow(hwnd, GW_HWNDPREV)
    except Exception:
        return False
    return False
