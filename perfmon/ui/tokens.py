"""Cozy Atelier UI — Canonical Design Tokens for PerfMon (PySide6 / Qt 6).

Warm, tactile "digital journal & well-lit workspace" design tokens supporting
Light Mode (default: soft oatmeal & warm alabaster) and Cozy Dark Mode
(deep espresso & warm charcoal) with earthy semantic accents.
"""

from __future__ import annotations

import ctypes
import os
from dataclasses import dataclass
from typing import Iterable

from PySide6.QtGui import QColor, QFont, QFontDatabase


@dataclass(frozen=True)
class CozyTheme:
    """Semantic color & depth token set for Light or Cozy Dark mode."""

    name: str
    is_dark: bool

    # Surfaces
    bg_canvas: str
    bg_card: str
    bg_recessed: str
    bg_hover: str
    bg_track_off: str
    bg_thumb: str

    # Borders & Cardstock Highlights
    border_warm: str
    border_strong: str
    highlight_top_rgba: tuple[int, int, int, int]
    shadow_recessed_rgba: tuple[int, int, int, int]
    shadow_thumb_rgba: tuple[int, int, int, int]

    # Typography Colors
    text_primary: str
    text_secondary: str
    text_muted: str
    text_on_accent: str

    # Earthy Accents
    accent_terracotta: str
    accent_terracotta_hover: str
    accent_terracotta_soft: str

    accent_sage: str
    accent_sage_soft: str

    accent_ochre: str
    accent_ochre_soft: str

    accent_clay: str
    accent_clay_soft: str

    # Chart Grid & Threshold Tokens
    chart_grid: str
    chart_thresh_line: str
    chart_thresh_lbl: str
    chart_spike_line: str


LIGHT_THEME = CozyTheme(
    name="light",
    is_dark=False,
    # Surfaces (Light Mode Default: Warm Neutrals)
    bg_canvas="#FAF7F2",         # Soft oatmeal main canvas
    bg_card="#F2ECE1",           # Warm alabaster elevated card
    bg_recessed="#EFE9DD",       # Recessed drop-tray / input well
    bg_hover="#EAE2D3",          # Gentle warm hover tint
    bg_track_off="#DED6C8",      # Recessed switch track
    bg_thumb="#FAF7F2",          # Physical switch thumb
    # Borders & Cardstock Highlights
    border_warm="#E5DEC9",       # Subtle 1px cardstock edge
    border_strong="#D4C9B0",     # Active/hover warm border
    highlight_top_rgba=(255, 255, 255, 155),
    shadow_recessed_rgba=(42, 36, 33, 36),
    shadow_thumb_rgba=(42, 36, 33, 46),
    # Typography Colors
    text_primary="#2A2421",      # Warm espresso ink
    text_secondary="#6E6359",    # Muted warm umber
    text_muted="#8C8074",        # Subtle caption / placeholder
    text_on_accent="#FAF7F2",    # Cream text on terracotta/sage buttons
    # Earthy Accents
    accent_terracotta="#D97757",
    accent_terracotta_hover="#C86646",
    accent_terracotta_soft="#EDE0D4",
    accent_sage="#7C9A82",
    accent_sage_soft="#DFE4DA",
    accent_ochre="#D4A359",
    accent_ochre_soft="#EDE0C9",
    accent_clay="#B86B52",
    accent_clay_soft="#E9DCD1",
    # Chart Tokens
    chart_grid="#E5DEC9",
    chart_thresh_line="#D1ABA0",
    chart_thresh_lbl="#B86B52",
    chart_spike_line="#D7B4A8",
)


DARK_THEME = CozyTheme(
    name="dark",
    is_dark=True,
    # Surfaces (Cozy Dark Mode: Espresso & Warm Charcoal)
    bg_canvas="#1C1917",         # Deep espresso
    bg_card="#26221F",           # Warm charcoal
    bg_recessed="#302A26",       # Recessed dark well
    bg_hover="#332D28",          # Gentle dark hover tint
    bg_track_off="#3A332E",      # Recessed dark switch track
    bg_thumb="#EDE6DC",          # Creamy off-white thumb
    # Borders & Cardstock Highlights
    border_warm="#3B342E",
    border_strong="#4D443C",
    highlight_top_rgba=(255, 255, 255, 14),
    shadow_recessed_rgba=(0, 0, 0, 115),
    shadow_thumb_rgba=(0, 0, 0, 100),
    # Typography Colors
    text_primary="#EDE6DC",      # Creamy off-white text
    text_secondary="#B5ABA0",
    text_muted="#8C8277",
    text_on_accent="#FAF7F2",
    # Earthy Accents
    accent_terracotta="#D97757",
    accent_terracotta_hover="#C86646",
    accent_terracotta_soft="#422E27",
    accent_sage="#7C9A82",
    accent_sage_soft="#343B33",
    accent_ochre="#D4A359",
    accent_ochre_soft="#423726",
    accent_clay="#B86B52",
    accent_clay_soft="#3D2C26",
    # Chart Tokens
    chart_grid="#3B342E",
    chart_thresh_line="#6D4136",
    chart_thresh_lbl="#B86B52",
    chart_spike_line="#6B3D31",
)


def get_theme(name: str | None) -> CozyTheme:
    """Return LIGHT_THEME (default) or DARK_THEME."""
    if (name or "").lower() == "dark":
        return DARK_THEME
    return LIGHT_THEME


def qcolor_alpha(hex_color: str, alpha: int) -> QColor:
    """Return a QColor from a hex string with explicit 0..255 alpha."""
    c = QColor(hex_color)
    c.setAlpha(max(0, min(255, alpha)))
    return c


# Spacing & Radii tokens (logical px; Qt 6 scales automatically for High-DPI)
RADIUS_CARD = 20
RADIUS_TILE = 16
RADIUS_BADGE = 12
RADIUS_CONTROL = 12
PAD_CARD = 20
PAD_TILE = 16
GAP_BENTO = 16


_cached_families: set[str] | None = None


def pick_font(candidates: Iterable[str], fallback: str = "Segoe UI") -> str:
    """Pick the first installed font family from candidates, with graceful fallback."""
    global _cached_families
    if _cached_families is None:
        try:
            _cached_families = set(QFontDatabase.families())
        except Exception:
            _cached_families = set()
    for name in candidates:
        if name in _cached_families:
            return name
    return fallback


def resolve_ui_fonts() -> tuple[str, str, str]:
    """Return canonical (display, sans, mono) font families for PerfMon."""
    f_disp = pick_font(["Fraunces", "Plus Jakarta Sans", "Georgia"], fallback="Georgia")
    f_sans = pick_font(["Inter", "DM Sans", "Segoe UI Variable Text", "Segoe UI"], fallback="Segoe UI")
    f_mono = pick_font(["Cascadia Mono", "Consolas"], fallback="Consolas")
    return f_disp, f_sans, f_mono


def make_qfont(
    family: str,
    px_size: int,
    bold: bool = False,
    semibold: bool = False,
    tabular: bool = False,
) -> QFont:
    """Build a crisp pixel-sized QFont with optional tabular numeral OpenType feature."""
    f = QFont(family)
    f.setPixelSize(px_size)
    if bold:
        f.setWeight(QFont.Weight.Bold)
    elif semibold:
        f.setWeight(QFont.Weight.DemiBold)
    if tabular:
        try:
            f.setFeature(QFont.Tag(b"tnum"), 1)
        except Exception:
            pass
    return f


def prefers_reduced_motion() -> bool:
    """Check OS reduced-motion preference on Windows (SPI_GETCLIENTAREAANIMATION)."""
    if os.name != "nt":
        return False
    try:
        enabled = ctypes.c_int(1)
        # SPI_GETCLIENTAREAANIMATION = 0x1042
        ok = ctypes.windll.user32.SystemParametersInfoW(0x1042, 0, ctypes.byref(enabled), 0)
        if ok:
            return enabled.value == 0
    except Exception:
        pass
    return False
