"""Optional, customizable, DPI-aware, strictly fixed-width in-game overlay HUD (PySide6).

Users can toggle individual metrics (FPS, Avg FPS, 1% Low, Frame Time, CPU/GPU
usage/clocks/temps, RAM, and Lag Spikes). The overlay computes exact logical
dimensions to tightly fit ONLY the enabled items, then locks its fixed size so
live number fluctuations NEVER cause jitter or resizing.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Callable, List, Optional, Tuple

from PySide6.QtCore import QPoint, QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QFontMetrics, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import QApplication, QWidget

from ..config import DetectionThresholds, OverlayConfig
from ..models import Severity, SpikeCause, SpikeEvent, TelemetrySample
from .dpi import configure_overlay_win32_style
from .tokens import DARK_THEME, make_qfont, resolve_ui_fonts


# In-game overlay uses Cozy Dark espresso surfaces for high legibility over games
BG_OVERLAY = DARK_THEME.bg_canvas
BG_STATUS = DARK_THEME.bg_card
BORDER_IDLE = DARK_THEME.border_warm
DIVIDER_COLOR = DARK_THEME.border_strong

FG_LABEL = DARK_THEME.text_muted
FG_VALUE = DARK_THEME.text_primary
FG_SUB = DARK_THEME.text_secondary
FG_TAG = DARK_THEME.text_muted
FG_DIM = DARK_THEME.text_muted

COLOR_TERRACOTTA = DARK_THEME.accent_terracotta
COLOR_SAGE = DARK_THEME.accent_sage
COLOR_OCHRE = DARK_THEME.accent_ochre
COLOR_CLAY = DARK_THEME.accent_clay


_SHORT_CAUSE = {
    SpikeCause.THERMAL_THROTTLE_CPU: "CPU THERMAL",
    SpikeCause.THERMAL_THROTTLE_GPU: "GPU THERMAL",
    SpikeCause.CPU_THREAD_BOTTLENECK: "CPU 1-CORE",
    SpikeCause.RAM_PAGEFILE_THRASHING: "RAM THRASH",
    SpikeCause.GPU_STARVATION_STUTTER: "GPU STALL",
    SpikeCause.GPU_BOTTLENECK: "GPU LIMIT",
    SpikeCause.UNCLASSIFIED_STUTTER: "STUTTER",
}


def clamp_to_visible_screens(x: int, y: int, w: int, h: int, margin: int = 8) -> Tuple[int, int]:
    """Clamp top-left window coordinates onto the closest available monitor."""
    screens = QApplication.screens()
    if not screens:
        return x, y
    target_cx = x + w // 2
    target_cy = y + h // 2
    best_avail = screens[0].availableGeometry()
    best_dist = float("inf")
    for scr in screens:
        avail = scr.availableGeometry()
        if avail.contains(target_cx, target_cy):
            best_avail = avail
            break
        dx = max(avail.left() - target_cx, 0, target_cx - avail.right())
        dy = max(avail.top() - target_cy, 0, target_cy - avail.bottom())
        dist = dx * dx + dy * dy
        if dist < best_dist:
            best_dist = dist
            best_avail = avail
    max_x = max(best_avail.left(), best_avail.right() - w - margin)
    max_y = max(best_avail.top(), best_avail.bottom() - h - margin)
    cx = max(best_avail.left() + margin, min(max_x, x))
    cy = max(best_avail.top() + margin, min(max_y, y))
    return cx, cy


def _config_layout_signature(cfg: OverlayConfig) -> Tuple:
    """Return a hashable tuple representing all settings that affect overlay geometry."""
    return (
        cfg.layout,
        cfg.show_fps,
        cfg.show_fps_avg,
        cfg.show_fps_1pct,
        cfg.show_frame_time,
        cfg.show_cpu_load,
        cfg.show_cpu_clock,
        cfg.show_cpu_temp,
        cfg.show_cpu_power,
        cfg.show_gpu_load,
        cfg.show_gpu_clock,
        cfg.show_gpu_temp,
        cfg.show_gpu_power,
        cfg.show_ram,
        cfg.show_spikes,
    )


@dataclass
class _SlotSpec:
    """A single fixed-width metric slot inside a group (e.g. 'AVG 118', '42%', '68°C')."""

    key: str               # Metric identifier used during live updates
    tag: str               # Optional dim prefix tag (e.g. "AVG", "1%")
    tag_w: int             # Logical width reserved for prefix tag (0 if none)
    val_w: int             # Logical width reserved for fixed-width value
    bold: bool = False     # True for primary values (FPS, CPU%, GPU%, RAM%)


@dataclass
class _GroupSpec:
    """Logical group of related metrics (FPS, CPU, GPU, RAM)."""

    name: str              # "fps", "cpu", "gpu", "ram"
    label: str             # "FPS", "CPU", "GPU", "RAM"
    accent: str            # Accent dot/label color
    slots: List[_SlotSpec]


class _OverlayCanvasWidget(QWidget):
    """Frameless translucent always-on-top QWidget painted with anti-aliased QPainter."""

    def __init__(self, owner: "InGameOverlayWindow") -> None:
        super().__init__(None)
        self._owner = owner
        self._dragging = False
        self._drag_offset = QPoint()

        flags = (
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowDoesNotAcceptFocus
        )
        self.setWindowFlags(flags)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._dragging = True
            self._drag_offset = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
            event.accept()

    def mouseMoveEvent(self, event) -> None:
        if self._dragging and (event.buttons() & Qt.MouseButton.LeftButton):
            pos = event.globalPosition().toPoint() - self._drag_offset
            self.move(pos)
            self._owner._on_drag_moved(pos.x(), pos.y())
            event.accept()

    def mouseReleaseEvent(self, event) -> None:
        if self._dragging:
            self._dragging = False
            self._owner._on_drag_finished()
            event.accept()

    def paintEvent(self, _event) -> None:
        self._owner._paint(self)


class InGameOverlayWindow:
    """Separate always-on-top mini-HUD owned by the Base App."""

    def __init__(
        self,
        parent: Optional[QWidget],
        overlay_cfg: OverlayConfig,
        thresholds: DetectionThresholds,
        on_position_changed: Optional[Callable[[int, int], None]] = None,
    ) -> None:
        self._parent = parent
        self._cfg = overlay_cfg
        self._thresholds = thresholds
        self._on_position_changed = on_position_changed

        self._win: Optional[_OverlayCanvasWidget] = None
        self._logical_w: int = 180
        self._logical_h: int = 80
        self._rendered_sig: Optional[Tuple] = None
        self._groups: List[_GroupSpec] = []

        self._last_sample: Optional[TelemetrySample] = None
        self._active_event: Optional[SpikeEvent] = None
        self._active_event_ts: float = 0.0

        self._slot_values: dict[str, Tuple[str, str]] = {}
        self._status_left: Tuple[str, str] = ("● Smooth", COLOR_SAGE)
        self._status_right: Tuple[str, str] = ("", FG_DIM)
        self._border_color: str = BORDER_IDLE
        self._last_click_through: Optional[bool] = None
        self._last_paint_state: Optional[Tuple] = None
        self._spike_bar_x: float = 0.0

        _f_disp, f_sans, f_mono = resolve_ui_fonts()
        self._font_val = make_qfont(f_mono, 11, bold=True, tabular=True)
        self._font_sub = make_qfont(f_mono, 10, tabular=True)
        self._font_lbl = make_qfont(f_sans, 9, bold=True)
        self._font_tag = make_qfont(f_sans, 8, bold=True)
        self._font_sep = make_qfont(f_sans, 10)
        self._fm_val = QFontMetrics(self._font_val)
        self._fm_sub = QFontMetrics(self._font_sub)
        self._fm_lbl = QFontMetrics(self._font_lbl)
        self._fm_tag = QFontMetrics(self._font_tag)
        self._shadow_pen_color = QColor(18, 15, 13, 210)
        self._shadow_dot_color = QColor(18, 15, 13, 190)

    @property
    def is_visible(self) -> bool:
        return self._win is not None and self._win.isVisible()

    @property
    def current_geometry_size(self) -> Tuple[int, int]:
        return (self._logical_w, self._logical_h)

    @property
    def current_logical_size(self) -> Tuple[int, int]:
        return (self._logical_w, self._logical_h)

    def show(self) -> None:
        if self.is_visible:
            return

        if self._win is None:
            self._win = _OverlayCanvasWidget(self)

        self._recompute_layout()
        self._win.setFixedSize(self._logical_w, self._logical_h)
        cx, cy = clamp_to_visible_screens(self._cfg.x, self._cfg.y, self._logical_w, self._logical_h)
        self._cfg.x, self._cfg.y = cx, cy
        self._win.move(cx, cy)
        # Keep window opacity at 1.0 so text/data stays 100% crisp; opacity controls background alpha
        self._win.setWindowOpacity(1.0)
        self._win.show()

        configure_overlay_win32_style(
            self._win,
            click_through=self._cfg.click_through,
            no_activate=True,
        )
        self._last_click_through = self._cfg.click_through
        self._last_paint_state = None
        if self._last_sample is not None:
            self.update_sample(self._last_sample)
        else:
            self._win.update()

    def hide(self) -> None:
        if self._win is not None:
            try:
                pos = self._win.pos()
                self._cfg.x = pos.x()
                self._cfg.y = pos.y()
            except Exception:
                pass
            try:
                self._win.hide()
                self._win.deleteLater()
            except Exception:
                pass
        self._win = None
        self._rendered_sig = None
        self._last_click_through = None
        self._last_paint_state = None

    def apply_config(self, overlay_cfg: OverlayConfig, thresholds: DetectionThresholds) -> None:
        self._cfg = overlay_cfg
        self._thresholds = thresholds

        if not overlay_cfg.enabled:
            self.hide()
            return

        if not overlay_cfg.show_spikes:
            self._active_event = None
            self._border_color = BORDER_IDLE

        if not self.is_visible:
            self.show()
            return

        assert self._win is not None
        self._win.setWindowOpacity(1.0)
        if _config_layout_signature(overlay_cfg) != self._rendered_sig:
            self._recompute_layout()
            self._win.setFixedSize(self._logical_w, self._logical_h)
        self._win.move(overlay_cfg.x, overlay_cfg.y)

        # Only invoke Win32 SetWindowLongW/SWP_FRAMECHANGED when click-through actually changed
        if self._last_click_through != overlay_cfg.click_through:
            configure_overlay_win32_style(
                self._win,
                click_through=overlay_cfg.click_through,
                no_activate=True,
            )
            self._last_click_through = overlay_cfg.click_through

        self._last_paint_state = None
        if self._last_sample is not None:
            self.update_sample(self._last_sample)
        else:
            self._win.update()

    def snap_to_corner(self, corner: str) -> None:
        """Snap overlay to a corner on whichever monitor currently hosts it (or parent window)."""
        self._recompute_layout()
        screen = None
        if self._win is not None and self._win.screen() is not None:
            screen = self._win.screen()
        elif self._parent is not None and self._parent.screen() is not None:
            screen = self._parent.screen()
        if screen is None:
            screen = QApplication.primaryScreen()
        if screen is not None:
            avail = screen.availableGeometry()
            left, top, sw, sh = avail.left(), avail.top(), avail.width(), avail.height()
        else:
            left, top, sw, sh = 0, 0, 1920, 1080

        margin = 14
        w, h = self._logical_w, self._logical_h
        if corner == "top-left":
            x, y = left + margin, top + margin
        elif corner == "top-right":
            x, y = left + max(0, sw - w - margin), top + margin
        elif corner == "bottom-left":
            x, y = left + margin, top + max(0, sh - h - margin)
        elif corner == "bottom-right":
            x, y = left + max(0, sw - w - margin), top + max(0, sh - h - margin)
        else:
            x, y = left + margin, top + margin

        self._cfg.x = x
        self._cfg.y = y
        if self.is_visible and self._win is not None:
            self._win.move(x, y)
        if self._on_position_changed:
            self._on_position_changed(x, y)

    # ------------------------------------------------------------------
    # Dynamic Group Planning (Fixed Dimensions Per Selected Item Set)
    # ------------------------------------------------------------------

    def _active_groups(self) -> List[_GroupSpec]:
        cfg = self._cfg
        groups: List[_GroupSpec] = []
        vw_b = lambda sample_txt, floor: max(floor, self._fm_val.horizontalAdvance(sample_txt) + 2)
        vw_s = lambda sample_txt, floor: max(floor, self._fm_sub.horizontalAdvance(sample_txt) + 2)
        tw = lambda tag_txt, floor: max(floor, self._fm_tag.horizontalAdvance(tag_txt) + 3)

        fps_slots: List[_SlotSpec] = []
        if cfg.show_fps:
            fps_slots.append(_SlotSpec("fps", "", 0, vw_b("9999", 28), bold=True))
        if cfg.show_fps_avg:
            fps_slots.append(_SlotSpec("fps_avg", "AVG", tw("AVG", 23), vw_s("9999", 24), bold=False))
        if cfg.show_fps_1pct:
            fps_slots.append(_SlotSpec("fps_1pct", "1%", tw("1%", 17), vw_s("9999", 24), bold=False))
        if cfg.show_frame_time:
            fps_slots.append(_SlotSpec("ft", "", 0, vw_s("999.9ms", 42), bold=False))
        if fps_slots:
            groups.append(_GroupSpec("fps", "FPS", COLOR_TERRACOTTA, fps_slots))

        cpu_slots: List[_SlotSpec] = []
        if cfg.show_cpu_load:
            cpu_slots.append(_SlotSpec("cpu_load", "", 0, vw_b("100%", 30), bold=True))
        if cfg.show_cpu_clock:
            cpu_slots.append(_SlotSpec("cpu_clock", "", 0, vw_s("5.99G", 38), bold=False))
        if cfg.show_cpu_temp:
            cpu_slots.append(_SlotSpec("cpu_temp", "", 0, vw_s("100°C", 34), bold=False))
        if cfg.show_cpu_power:
            cpu_slots.append(_SlotSpec("cpu_power", "", 0, vw_s("299W", 34), bold=False))
        if cpu_slots:
            groups.append(_GroupSpec("cpu", "CPU", COLOR_OCHRE, cpu_slots))

        gpu_slots: List[_SlotSpec] = []
        if cfg.show_gpu_load:
            gpu_slots.append(_SlotSpec("gpu_load", "", 0, vw_b("100%", 30), bold=True))
        if cfg.show_gpu_clock:
            gpu_slots.append(_SlotSpec("gpu_clock", "", 0, vw_s("3500M", 40), bold=False))
        if cfg.show_gpu_temp:
            gpu_slots.append(_SlotSpec("gpu_temp", "", 0, vw_s("100°C", 34), bold=False))
        if cfg.show_gpu_power:
            gpu_slots.append(_SlotSpec("gpu_power", "", 0, vw_s("600W", 36), bold=False))
        if gpu_slots:
            groups.append(_GroupSpec("gpu", "GPU", COLOR_SAGE, gpu_slots))

        if cfg.show_ram:
            ram_slots = [_SlotSpec("ram_pct", "", 0, vw_b("100%", 30), bold=True)]
            if cfg.layout != "bar":
                ram_slots.append(_SlotSpec("ram_gb", "", 0, vw_s("128.0G", 38), bold=False))
            groups.append(_GroupSpec("ram", "RAM", FG_SUB, ram_slots))

        if not groups and not cfg.show_spikes:
            groups.append(_GroupSpec("fps", "FPS", COLOR_TERRACOTTA, [_SlotSpec("fps", "", 0, vw_b("9999", 28), bold=True)]))

        return groups

    @staticmethod
    def _slots_width(slots: List[_SlotSpec], slot_gap: int) -> int:
        if not slots:
            return 0
        total = 0
        for i, sl in enumerate(slots):
            if i > 0:
                total += slot_gap
            total += sl.tag_w + sl.val_w
        return total

    def _recompute_layout(self) -> None:
        cfg = self._cfg
        self._rendered_sig = _config_layout_signature(cfg)
        self._groups = self._active_groups()
        is_bar = cfg.layout == "bar"
        slot_gap = 15

        if is_bar:
            pad_x = 10
            grp_lbl_w = 28
            grp_div_w = 18
            spike_slot_w = max(124, self._fm_lbl.horizontalAdvance("▲ GPU THERMAL 999ms") + 6)

            total_w = pad_x * 2
            for idx, grp in enumerate(self._groups):
                if idx > 0:
                    total_w += grp_div_w
                total_w += grp_lbl_w + self._slots_width(grp.slots, slot_gap)
            if cfg.show_spikes:
                if self._groups:
                    total_w += grp_div_w
                self._spike_bar_x = float(total_w)
                total_w += spike_slot_w
            else:
                self._spike_bar_x = float(total_w)

            self._logical_w = max(96, total_w)
            self._logical_h = 26
        else:
            pad_x = 10
            dot_and_lbl_w = 40
            row_h = 19
            pad_y = 6
            status_band_h = 21 if cfg.show_spikes else 0

            max_slots_w = max((self._slots_width(g.slots, slot_gap) for g in self._groups), default=70)
            min_w = 136 if cfg.show_spikes else 96
            self._logical_w = max(min_w, pad_x * 2 + dot_and_lbl_w + max_slots_w)
            self._logical_h = max(28, pad_y * 2 + len(self._groups) * row_h + status_band_h)

    # ------------------------------------------------------------------
    # Anti-Aliased QPainter Rendering
    # ------------------------------------------------------------------

    def _draw_text(
        self,
        p: QPainter,
        rect: QRectF,
        flags: Qt.AlignmentFlag,
        text: str,
        color_hex: str,
        shadow: bool,
    ) -> None:
        if shadow:
            p.setPen(self._shadow_pen_color)
            p.drawText(rect.translated(1.0, 1.0), flags, text)
        p.setPen(QColor(color_hex))
        p.drawText(rect, flags, text)

    def _paint(self, widget: QWidget) -> None:
        p = QPainter(widget)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        cfg = self._cfg
        is_bar = cfg.layout == "bar"
        w = float(self._logical_w)
        h = float(self._logical_h)
        radius = 8.0 if is_bar else 10.0
        slot_gap = 15.0

        bg_alpha = 0 if not cfg.show_background else int(round(max(0.0, min(1.0, cfg.opacity)) * 255))
        use_text_shadow = bg_alpha < 155

        outer = QRectF(0.5, 0.5, w - 1.0, h - 1.0)
        clip_path = QPainterPath()
        clip_path.addRoundedRect(outer, radius, radius)

        if bg_alpha > 0:
            bg_col = QColor(BG_OVERLAY)
            bg_col.setAlpha(bg_alpha)
            p.fillPath(clip_path, bg_col)
        elif not cfg.click_through:
            # Invisible 1/255 hit-test fill so user can still drag the data-only overlay
            p.fillPath(clip_path, QColor(0, 0, 0, 1))

        p.save()
        p.setClipPath(clip_path)

        if is_bar:
            pad_x = 10.0
            grp_lbl_w = 28.0
            grp_div_w = 18.0
            x = pad_x
            for idx, grp in enumerate(self._groups):
                if idx > 0:
                    div_x = x + grp_div_w / 2.0
                    div_col = QColor(DIVIDER_COLOR)
                    div_col.setAlpha(max(95, bg_alpha))
                    p.setPen(QPen(div_col, 1.0))
                    p.drawLine(QPointF(div_x, 6.0), QPointF(div_x, h - 6.0))
                    x += grp_div_w

                p.setFont(self._font_lbl)
                self._draw_text(
                    p,
                    QRectF(x, 0.0, grp_lbl_w, h),
                    Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
                    grp.label,
                    grp.accent,
                    use_text_shadow,
                )
                x += grp_lbl_w

                x = self._paint_slots(p, grp.slots, x, 0.0, h, slot_gap, use_text_shadow)

            if cfg.show_spikes:
                if self._groups:
                    div_x = x + grp_div_w / 2.0
                    div_col = QColor(DIVIDER_COLOR)
                    div_col.setAlpha(max(95, bg_alpha))
                    p.setPen(QPen(div_col, 1.0))
                    p.drawLine(QPointF(div_x, 6.0), QPointF(div_x, h - 6.0))
                    spike_left = x + grp_div_w
                else:
                    spike_left = pad_x
                txt, col = self._status_left
                p.setFont(self._font_lbl)
                self._draw_text(
                    p,
                    QRectF(spike_left, 0.0, max(1.0, w - pad_x - spike_left), h),
                    Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignRight,
                    txt,
                    col,
                    use_text_shadow,
                )
        else:
            pad_x = 10.0
            pad_y = 6.0
            row_h = 19.0

            if cfg.show_spikes:
                band_top = h - 21.0
                if bg_alpha > 0:
                    st_bg = QColor(BG_STATUS)
                    st_bg.setAlpha(bg_alpha)
                    p.fillRect(QRectF(0.0, band_top, w, 21.0), st_bg)
                    sep_col = QColor(BORDER_IDLE)
                    sep_col.setAlpha(bg_alpha)
                    p.setPen(QPen(sep_col, 1.0))
                    p.drawLine(QPointF(0.0, band_top), QPointF(w, band_top))

                st_l, col_l = self._status_left
                p.setFont(self._font_lbl)
                self._draw_text(
                    p,
                    QRectF(pad_x, band_top, w - 2.0 * pad_x, 21.0),
                    Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
                    st_l,
                    col_l,
                    use_text_shadow,
                )

                st_r, col_r = self._status_right
                if st_r:
                    p.setFont(self._font_sub)
                    self._draw_text(
                        p,
                        QRectF(pad_x, band_top, w - 2.0 * pad_x, 21.0),
                        Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignRight,
                        st_r,
                        col_r,
                        use_text_shadow,
                    )

            for r_idx, grp in enumerate(self._groups):
                row_y = pad_y + r_idx * row_h
                cy = row_y + row_h / 2.0
                # Crisp anti-aliased earthy accent dot (with subtle shadow when transparent)
                p.setPen(Qt.PenStyle.NoPen)
                if use_text_shadow:
                    p.setBrush(self._shadow_dot_color)
                    p.drawEllipse(QPointF(pad_x + 3.5, cy + 1.0), 2.6, 2.6)
                p.setBrush(QColor(grp.accent))
                p.drawEllipse(QPointF(pad_x + 2.5, cy), 2.6, 2.6)

                p.setFont(self._font_lbl)
                self._draw_text(
                    p,
                    QRectF(pad_x + 10.0, row_y, 30.0, row_h),
                    Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
                    grp.label,
                    FG_LABEL,
                    use_text_shadow,
                )

                self._paint_slots(p, grp.slots, pad_x + 40.0, row_y, row_h, slot_gap, use_text_shadow)

        p.restore()

        # Crisp 1px outer border (hidden when background is disabled/transparent)
        if bg_alpha > 0:
            brd_col = QColor(self._border_color)
            brd_col.setAlpha(min(255, int(bg_alpha * 1.15)))
            p.setPen(QPen(brd_col, 1.0))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawPath(clip_path)

    def _paint_slots(
        self,
        p: QPainter,
        slots: List[_SlotSpec],
        start_x: float,
        row_y: float,
        row_h: float,
        slot_gap: float,
        shadow: bool = False,
    ) -> float:
        x = start_x
        for i, sl in enumerate(slots):
            if i > 0:
                p.setFont(self._font_sep)
                self._draw_text(p, QRectF(x, row_y, slot_gap, row_h), Qt.AlignmentFlag.AlignCenter, "·", DIVIDER_COLOR, shadow)
                x += slot_gap

            if sl.tag and sl.tag_w > 0:
                p.setFont(self._font_tag)
                self._draw_text(
                    p,
                    QRectF(x, row_y, float(sl.tag_w), row_h),
                    Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
                    sl.tag,
                    FG_TAG,
                    shadow,
                )
                x += sl.tag_w

            txt, col = self._slot_values.get(sl.key, ("--", FG_VALUE if sl.bold else FG_SUB))
            p.setFont(self._font_val if sl.bold else self._font_sub)
            self._draw_text(
                p,
                QRectF(x, row_y, float(sl.val_w), row_h),
                Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignRight,
                txt,
                col,
                shadow,
            )
            x += sl.val_w
        return x

    # ------------------------------------------------------------------
    # Live In-Place Updates (Zero Geometry Changes)
    # ------------------------------------------------------------------

    def update_sample(self, sample: TelemetrySample) -> None:
        self._last_sample = sample
        if not self.is_visible or self._win is None:
            return

        t = self._thresholds

        if self._active_event is not None and (time.monotonic() - self._active_event_ts) > 5.0:
            self._active_event = None
            self._border_color = BORDER_IDLE

        ft = sample.fps.max_frame_time_ms or sample.fps.frame_time_ms
        fps_ok = sample.fps.fps is not None
        ft_spike = bool(ft is not None and ft >= t.frame_time_abs_min_ms)

        vals = self._slot_values
        if fps_ok:
            vals["fps"] = (f"{sample.fps.fps:4.0f}", COLOR_CLAY if ft_spike else FG_VALUE)
            avg_v = sample.fps.fps_avg if sample.fps.fps_avg is not None else sample.fps.fps
            vals["fps_avg"] = (f"{avg_v:4.0f}", FG_SUB)
            if sample.fps.fps_1pct_low is not None:
                vals["fps_1pct"] = (f"{sample.fps.fps_1pct_low:4.0f}", COLOR_OCHRE if sample.fps.fps_1pct_low < 45 else FG_SUB)
            else:
                vals["fps_1pct"] = (" ---", FG_DIM)
            vals["ft"] = (f"{ft:5.1f}ms" if ft is not None else "--.-ms", COLOR_CLAY if ft_spike else FG_SUB)
        else:
            vals["fps"] = (" ---", FG_DIM)
            vals["fps_avg"] = (" ---", FG_DIM)
            vals["fps_1pct"] = (" ---", FG_DIM)
            vals["ft"] = ("--.-ms", FG_DIM)

        cpu_load_col = COLOR_OCHRE if sample.cpu_load_pct >= 88.0 else FG_VALUE
        vals["cpu_load"] = (f"{sample.cpu_load_pct:3.0f}%", cpu_load_col)
        vals["cpu_clock"] = (f"{sample.cpu_clock_mhz / 1000.0:4.2f}G", FG_SUB) if sample.cpu_clock_mhz else ("-.--G", FG_DIM)
        if sample.cpu_temp_c is not None:
            ct_col = COLOR_CLAY if sample.cpu_temp_c >= t.cpu_thermal_temp_c else (COLOR_OCHRE if sample.cpu_temp_c >= 78.0 else FG_SUB)
            vals["cpu_temp"] = (f"{sample.cpu_temp_c:3.0f}°C", ct_col)
        else:
            vals["cpu_temp"] = (" --°C", FG_DIM)
        vals["cpu_power"] = (f"{sample.cpu_power_w:3.0f}W", FG_SUB) if sample.cpu_power_w is not None else (" --W", FG_DIM)

        if sample.gpu_load_pct is not None:
            vals["gpu_load"] = (f"{sample.gpu_load_pct:3.0f}%", FG_VALUE)
            vals["gpu_clock"] = (f"{sample.gpu_clock_mhz:4.0f}M", FG_SUB) if sample.gpu_clock_mhz else ("----M", FG_DIM)
            if sample.gpu_temp_c is not None:
                gt_col = COLOR_CLAY if sample.gpu_temp_c >= t.gpu_thermal_temp_c else (COLOR_OCHRE if sample.gpu_temp_c >= 78.0 else FG_SUB)
                vals["gpu_temp"] = (f"{sample.gpu_temp_c:3.0f}°C", gt_col)
            else:
                vals["gpu_temp"] = (" --°C", FG_DIM)
        else:
            vals["gpu_load"] = (" --%", FG_DIM)
            vals["gpu_clock"] = ("----M", FG_DIM)
            vals["gpu_temp"] = (" --°C", FG_DIM)
        vals["gpu_power"] = (f"{sample.gpu_power_w:3.0f}W", FG_SUB) if sample.gpu_power_w is not None else (" --W", FG_DIM)

        ram_col = COLOR_CLAY if sample.ram_used_pct >= t.ram_high_pct else (COLOR_OCHRE if sample.ram_used_pct >= 82.0 else FG_VALUE)
        vals["ram_pct"] = (f"{sample.ram_used_pct:3.0f}%", ram_col)
        vals["ram_gb"] = (f"{sample.ram_used_gb:4.1f}G", FG_SUB)

        if self._cfg.show_spikes:
            self._update_status_text()

        # Skip layered-window repaint when no displayed value, status, or border changed
        paint_state = (
            tuple(vals.get(sl.key) for grp in self._groups for sl in grp.slots),
            self._status_left if self._cfg.show_spikes else None,
            self._status_right if self._cfg.show_spikes else None,
            self._border_color,
        )
        if paint_state != self._last_paint_state:
            self._last_paint_state = paint_state
            self._win.update()

    def notify_spike(self, event: SpikeEvent) -> None:
        if not self._cfg.show_spikes:
            return
        self._active_event = event
        self._active_event_ts = time.monotonic()
        if not self.is_visible or self._win is None:
            return
        self._border_color = COLOR_CLAY if event.severity == Severity.CRITICAL else (
            COLOR_OCHRE if event.severity == Severity.WARNING else COLOR_TERRACOTTA
        )
        self._update_status_text()
        self._last_paint_state = None
        self._win.update()

    def _update_status_text(self) -> None:
        ev = self._active_event
        if ev is not None:
            short = _SHORT_CAUSE.get(ev.cause, "SPIKE")
            color = COLOR_CLAY if ev.severity == Severity.CRITICAL else (
                COLOR_OCHRE if ev.severity == Severity.WARNING else COLOR_TERRACOTTA
            )
            ft_s = f"{ev.frame_time_ms:.0f}ms" if ev.frame_time_ms is not None else "HW"
            if self._cfg.layout == "bar":
                self._status_left = (f"▲ {short} {ft_s}", color)
            else:
                self._status_left = (f"▲ {short}", color)
                self._status_right = (ft_s, color)
        else:
            if self._cfg.layout == "bar":
                self._status_left = ("● OK", COLOR_SAGE)
            else:
                self._status_left = ("● Smooth", COLOR_SAGE)
                proc = (self._last_sample.fps.process_name if self._last_sample else None) or ""
                if len(proc) > 11:
                    proc = proc[:10] + "…"
                self._status_right = (proc, FG_DIM)

    # ------------------------------------------------------------------
    # Drag Callbacks
    # ------------------------------------------------------------------

    def _on_drag_moved(self, x: int, y: int) -> None:
        self._cfg.x = x
        self._cfg.y = y

    def _on_drag_finished(self) -> None:
        if self._on_position_changed:
            self._on_position_changed(self._cfg.x, self._cfg.y)
