"""Cozy Atelier UI — Anti-Aliased QPainter Custom Widgets (PySide6 / Qt 6).

Includes:
- CozyCard: Rounded cardstock container (16-20px radius, 1px warm border, top inner highlight)
- CozyIconBadge: 36x36 soft pastel rounded-square icon badge with anti-aliased vector glyph
- ToggleSwitch: Canonical 48x28 tactile pill switch with OutBack spring QPropertyAnimation
- CozyPillButton: Smooth anti-aliased rounded pill button (primary, secondary, recessed, ghost)
- SegmentedControl: Warm recessed segmented pill selector
- ToggleChip: Tactile checkable chip with anti-aliased dot and earthy soft tints
- CozyTelemetryChart: Smooth anti-aliased QPainter area chart with translucent gradient fill
"""

from __future__ import annotations

from typing import Callable, List, Optional, Sequence, Tuple

from PySide6.QtCore import (
    Property,
    QEasingCurve,
    QPointF,
    QPropertyAnimation,
    QRectF,
    QSize,
    Qt,
    Signal,
)
from PySide6.QtGui import (
    QBrush,
    QColor,
    QFont,
    QFontMetrics,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
)
from PySide6.QtWidgets import (
    QAbstractButton,
    QHBoxLayout,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from ..models import TelemetrySample
from .tokens import CozyTheme, LIGHT_THEME, make_qfont, prefers_reduced_motion, qcolor_alpha, resolve_ui_fonts


class CozyCard(QWidget):
    """Cardstock container with anti-aliased rounded corners, 1px warm border, and top inner highlight."""

    def __init__(
        self,
        parent: Optional[QWidget] = None,
        theme: CozyTheme = LIGHT_THEME,
        radius: int = 20,
        pad_x: int = 20,
        pad_y: int = 16,
    ) -> None:
        super().__init__(parent)
        self._theme = theme
        self._radius = float(radius)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, False)
        self.setAutoFillBackground(False)

        self.body_layout = QVBoxLayout(self)
        self.body_layout.setContentsMargins(pad_x, pad_y, pad_x, pad_y)
        self.body_layout.setSpacing(0)

    def apply_theme(self, theme: CozyTheme) -> None:
        self._theme = theme
        self.update()

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        rect = QRectF(0.5, 0.5, self.width() - 1.0, self.height() - 1.0)
        r = min(self._radius, rect.width() / 2.0, rect.height() / 2.0)

        path = QPainterPath()
        path.addRoundedRect(rect, r, r)

        # Cardstock fill + 1px warm border
        p.fillPath(path, QColor(self._theme.bg_card))
        p.setPen(QPen(QColor(self._theme.border_warm), 1.0))
        p.drawPath(path)

        # Subtle top inner cardstock highlight clipped inside the card
        p.save()
        p.setClipPath(path)
        hr, hg, hb, ha = self._theme.highlight_top_rgba
        p.setPen(QPen(QColor(hr, hg, hb, ha), 1.0))
        inset = max(2.0, r * 0.55)
        if rect.width() > inset * 2 + 4:
            p.drawLine(QPointF(rect.left() + inset, rect.top() + 1.0), QPointF(rect.right() - inset, rect.top() + 1.0))
        p.restore()


class CozyIconBadge(QWidget):
    """36x36 soft pastel rounded-square icon badge with crisp anti-aliased vector glyph."""

    def __init__(
        self,
        kind: str,
        theme: CozyTheme = LIGHT_THEME,
        soft_bg: Optional[str] = None,
        accent: Optional[str] = None,
        size: int = 36,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._kind = kind
        self._soft_bg = soft_bg or theme.accent_terracotta_soft
        self._accent = accent or theme.accent_terracotta
        self._size = size
        self.setFixedSize(size, size)

    def apply_theme(self, soft_bg: str, accent: str) -> None:
        self._soft_bg = soft_bg
        self._accent = accent
        self.update()

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        sz = float(self._size)
        r = sz * (12.0 / 36.0)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(self._soft_bg))
        p.drawRoundedRect(QRectF(0.0, 0.0, sz, sz), r, r)

        cx = sz / 2.0
        cy = sz / 2.0
        u = sz / 36.0
        col = QColor(self._accent)
        pen = QPen(col, 1.85 * u, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
        p.setPen(pen)
        p.setBrush(Qt.BrushStyle.NoBrush)

        if self._kind == "fps":
            # Smooth speedometer arc + needle
            arc_rect = QRectF(cx - 8.0 * u, cy - 5.5 * u, 16.0 * u, 16.0 * u)
            p.drawArc(arc_rect, 0 * 16, 180 * 16)
            p.drawLine(QPointF(cx, cy + 2.5 * u), QPointF(cx + 4.8 * u, cy - 3.0 * u))
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(col)
            p.drawEllipse(QPointF(cx, cy + 2.5 * u), 1.9 * u, 1.9 * u)
        elif self._kind == "cpu":
            # Processor die + pins
            p.drawRoundedRect(QRectF(cx - 5.2 * u, cy - 5.2 * u, 10.4 * u, 10.4 * u), 2.0 * u, 2.0 * u)
            p.setBrush(col)
            p.drawRoundedRect(QRectF(cx - 1.8 * u, cy - 1.8 * u, 3.6 * u, 3.6 * u), 0.8 * u, 0.8 * u)
            p.setBrush(Qt.BrushStyle.NoBrush)
            for d in (-2.8 * u, 2.8 * u):
                p.drawLine(QPointF(cx + d, cy - 8.4 * u), QPointF(cx + d, cy - 5.6 * u))
                p.drawLine(QPointF(cx + d, cy + 5.6 * u), QPointF(cx + d, cy + 8.4 * u))
                p.drawLine(QPointF(cx - 8.4 * u, cy + d), QPointF(cx - 5.6 * u, cy + d))
                p.drawLine(QPointF(cx + 5.6 * u, cy + d), QPointF(cx + 8.4 * u, cy + d))
        elif self._kind == "gpu":
            # Crisp activity pulse waveform
            path = QPainterPath(QPointF(cx - 8.5 * u, cy + 1.8 * u))
            path.lineTo(QPointF(cx - 4.0 * u, cy + 1.8 * u))
            path.lineTo(QPointF(cx - 1.6 * u, cy - 6.0 * u))
            path.lineTo(QPointF(cx + 1.8 * u, cy + 6.0 * u))
            path.lineTo(QPointF(cx + 4.6 * u, cy - 1.5 * u))
            path.lineTo(QPointF(cx + 8.5 * u, cy - 1.5 * u))
            p.drawPath(path)
        else:
            # Memory / stacked layers
            for dy in (-4.4 * u, 0.0, 4.4 * u):
                p.drawLine(QPointF(cx - 7.0 * u, cy + dy), QPointF(cx + 7.0 * u, cy + dy))


class ToggleSwitch(QAbstractButton):
    """Canonical 48x28 tactile pill toggle switch with OutBack spring animation."""

    def __init__(
        self,
        checked: bool = False,
        theme: CozyTheme = LIGHT_THEME,
        variant: str = "terracotta",
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._theme = theme
        self._variant = variant
        self.setCheckable(True)
        self.setChecked(checked)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setAccessibleName("Toggle switch")
        self.setFixedSize(48, 28)

        self._thumb_pos: float = 1.0 if checked else 0.0
        self._anim = QPropertyAnimation(self, b"thumbPos", self)
        self._anim.setDuration(240)
        self._anim.setEasingCurve(QEasingCurve.Type.OutBack)

        self.toggled.connect(self._on_toggled)

    def _get_thumb_pos(self) -> float:
        return self._thumb_pos

    def _set_thumb_pos(self, val: float) -> None:
        self._thumb_pos = val
        self.update()

    thumbPos = Property(float, _get_thumb_pos, _set_thumb_pos)

    def setCheckedSilent(self, checked: bool) -> None:
        """Set checked state without emitting toggled or running animation."""
        self.blockSignals(True)
        self.setChecked(checked)
        self._anim.stop()
        self._thumb_pos = 1.0 if checked else 0.0
        self.blockSignals(False)
        self.update()

    def apply_theme(self, theme: CozyTheme) -> None:
        self._theme = theme
        self.update()

    def _on_toggled(self, checked: bool) -> None:
        target = 1.0 if checked else 0.0
        if prefers_reduced_motion() or not self.isVisible():
            self._anim.stop()
            self._thumb_pos = target
            self.update()
            return
        self._anim.stop()
        self._anim.setStartValue(self._thumb_pos)
        self._anim.setEndValue(target)
        self._anim.start()

    def sizeHint(self) -> QSize:
        return QSize(48, 28)

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        w, h = float(self.width()), float(self.height())
        r = h / 2.0
        active = self.isChecked()
        on_hex = self._theme.accent_sage if self._variant == "sage" else self._theme.accent_terracotta
        track_col = QColor(on_hex) if active else QColor(self._theme.bg_track_off)

        track_rect = QRectF(0.0, 0.0, w, h)
        track_path = QPainterPath()
        track_path.addRoundedRect(track_rect, r, r)

        # Pill track
        p.fillPath(track_path, track_col)

        # Subtle recessed top inner shadow when off
        if not active:
            p.save()
            p.setClipPath(track_path)
            sr, sg, sb, sa = self._theme.shadow_recessed_rgba
            p.setPen(QPen(QColor(sr, sg, sb, sa), 1.5))
            p.drawRoundedRect(QRectF(0.5, 0.75, w - 1.0, h - 0.5), r, r)
            p.restore()

        # Subtle focus ring for keyboard accessibility
        if self.hasFocus():
            p.setPen(QPen(QColor(self._theme.accent_terracotta), 1.5))
            p.drawRoundedRect(QRectF(0.75, 0.75, w - 1.5, h - 1.5), r, r)

        # 22x22 thumb with 3px padding -> 20px travel
        pad = 3.0
        d = h - 2.0 * pad
        travel = w - 2.0 * pad - d
        clamped = max(-0.06, min(1.06, self._thumb_pos))
        tx = pad + travel * clamped

        # Soft thumb shadow
        tr, tg, tb, ta = self._theme.shadow_thumb_rgba
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(tr, tg, tb, ta))
        p.drawEllipse(QRectF(tx, pad + 1.2, d, d))

        # Thumb circle
        p.setBrush(QColor(self._theme.bg_thumb))
        p.drawEllipse(QRectF(tx, pad, d, d))


class CozyPillButton(QAbstractButton):
    """Smooth anti-aliased pill button with warm hover & active press feedback."""

    def __init__(
        self,
        text: str,
        theme: CozyTheme = LIGHT_THEME,
        variant: str = "secondary",  # "primary" | "secondary" | "recessed" | "ghost" | "ochre_soft"
        font: Optional[QFont] = None,
        pad_x: int = 14,
        pad_y: int = 6,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._theme = theme
        self._variant = variant
        self._pad_x = pad_x
        self._pad_y = pad_y
        self._hovered = False

        self.setText(text)
        if font is not None:
            self.setFont(font)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)

    def set_variant(self, variant: str, text: Optional[str] = None) -> None:
        self._variant = variant
        if text is not None:
            self.setText(text)
            self.updateGeometry()
        self.update()

    def apply_theme(self, theme: CozyTheme) -> None:
        self._theme = theme
        self.update()

    def enterEvent(self, event) -> None:
        self._hovered = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:
        self._hovered = False
        self.update()
        super().leaveEvent(event)

    def sizeHint(self) -> QSize:
        fm = QFontMetrics(self.font())
        tw = fm.horizontalAdvance(self.text())
        th = fm.height()
        return QSize(max(44, tw + 2 * self._pad_x), max(26, th + 2 * self._pad_y))

    def minimumSizeHint(self) -> QSize:
        return self.sizeHint()

    def _resolve_colors(self) -> Tuple[QColor, Optional[QColor], QColor]:
        t = self._theme
        if self._variant == "primary":
            bg = QColor(t.accent_terracotta_hover if (self._hovered or self.isDown()) else t.accent_terracotta)
            return bg, None, QColor(t.text_on_accent)
        if self._variant == "clay":
            bg = QColor(t.accent_clay)
            if self._hovered or self.isDown():
                bg = bg.darker(112)
            return bg, None, QColor(t.text_on_accent)
        if self._variant == "ochre_soft":
            bg = QColor(t.bg_hover if self._hovered else t.accent_ochre_soft)
            return bg, QColor(t.accent_ochre), QColor(t.accent_ochre)
        if self._variant == "recessed":
            bg = QColor(t.bg_hover if self._hovered else t.bg_recessed)
            return bg, QColor(t.border_warm), QColor(t.text_primary)
        if self._variant == "ghost":
            bg = QColor(t.bg_hover) if self._hovered else QColor(0, 0, 0, 0)
            return bg, None, QColor(t.text_secondary)
        # secondary (default)
        bg = QColor(t.bg_hover if self._hovered else t.bg_card)
        return bg, QColor(t.border_warm), QColor(t.text_secondary)

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        bg, border, fg = self._resolve_colors()
        rect = QRectF(0.5, 0.5, self.width() - 1.0, self.height() - 1.0)
        r = rect.height() / 2.0

        p.setBrush(bg)
        if border is not None:
            p.setPen(QPen(border, 1.0))
        else:
            p.setPen(Qt.PenStyle.NoPen)
        p.drawRoundedRect(rect, r, r)

        if self.hasFocus():
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.setPen(QPen(QColor(self._theme.accent_terracotta), 1.5))
            p.drawRoundedRect(rect.adjusted(0.5, 0.5, -0.5, -0.5), r, r)

        p.setPen(fg)
        p.setFont(self.font())
        p.drawText(rect, Qt.AlignmentFlag.AlignCenter, self.text())


class SegmentedControl(QWidget):
    """Warm recessed segmented pill selector with anti-aliased rounded active pill."""

    valueChanged = Signal(str)

    def __init__(
        self,
        options: List[Tuple[str, str]],
        initial: str = "",
        theme: CozyTheme = LIGHT_THEME,
        font: Optional[QFont] = None,
        accent_active: bool = False,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._options = options
        self._value = initial or (options[0][0] if options else "")
        self._theme = theme
        self._accent_active = accent_active
        self._hovered_val: Optional[str] = None
        if font is not None:
            self.setFont(font)

        self._rects: dict[str, QRectF] = {}
        self.setMouseTracking(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)

    def value(self) -> str:
        return self._value

    def setValue(self, value: str, emit: bool = False) -> None:
        if value != self._value:
            self._value = value
            self.update()
            if emit:
                self.valueChanged.emit(value)

    def apply_theme(self, theme: CozyTheme) -> None:
        self._theme = theme
        self.update()

    def sizeHint(self) -> QSize:
        fm = QFontMetrics(self.font())
        max_w = max((fm.horizontalAdvance(lbl) for _, lbl in self._options), default=40)
        seg_w = max_w + 24
        h = max(28, fm.height() + 12)
        return QSize(seg_w * len(self._options) + 6, h)

    def minimumSizeHint(self) -> QSize:
        return self.sizeHint()

    def _hit_test(self, pos: QPointF) -> Optional[str]:
        for val, rect in self._rects.items():
            if rect.contains(pos):
                return val
        return None

    def mouseMoveEvent(self, event) -> None:
        hit = self._hit_test(event.position())
        if hit != self._hovered_val:
            self._hovered_val = hit
            self.update()

    def leaveEvent(self, event) -> None:
        if self._hovered_val is not None:
            self._hovered_val = None
            self.update()
        super().leaveEvent(event)

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            hit = self._hit_test(event.position())
            if hit is not None:
                self.setValue(hit, emit=True)

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        t = self._theme
        outer = QRectF(0.5, 0.5, self.width() - 1.0, self.height() - 1.0)
        outer_r = outer.height() / 2.0

        # Recessed track
        p.setBrush(QColor(t.bg_recessed))
        p.setPen(QPen(QColor(t.border_warm), 1.0))
        p.drawRoundedRect(outer, outer_r, outer_r)

        n = max(1, len(self._options))
        pad = 3.0
        inner_w = (self.width() - 2.0 * pad) / n
        inner_h = self.height() - 2.0 * pad
        pill_r = inner_h / 2.0

        self._rects.clear()
        p.setFont(self.font())

        for i, (val, label) in enumerate(self._options):
            r = QRectF(pad + i * inner_w, pad, inner_w, inner_h)
            self._rects[val] = r
            is_active = val == self._value
            is_hover = val == self._hovered_val and not is_active

            if is_active:
                p.setBrush(QColor(t.bg_card))
                p.setPen(QPen(QColor(t.border_warm), 1.0))
                p.drawRoundedRect(r, pill_r, pill_r)
                fg = QColor(t.accent_terracotta if self._accent_active else t.text_primary)
            else:
                if is_hover:
                    p.setBrush(QColor(t.bg_hover))
                    p.setPen(Qt.PenStyle.NoPen)
                    p.drawRoundedRect(r, pill_r, pill_r)
                fg = QColor(t.text_secondary)

            p.setPen(fg)
            p.drawText(r, Qt.AlignmentFlag.AlignCenter, label)


class ToggleChip(QAbstractButton):
    """Tactile anti-aliased multi-select chip for overlay visible metrics."""

    def __init__(
        self,
        label: str,
        checked: bool = False,
        theme: CozyTheme = LIGHT_THEME,
        accent: Optional[str] = None,
        accent_soft: Optional[str] = None,
        font: Optional[QFont] = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._theme = theme
        self._accent = accent or theme.accent_terracotta
        self._accent_soft = accent_soft or theme.accent_terracotta_soft
        self._hovered = False

        self.setText(label)
        self.setCheckable(True)
        self.setChecked(checked)
        if font is not None:
            self.setFont(font)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setFixedHeight(30)

    def setCheckedSilent(self, checked: bool) -> None:
        self.blockSignals(True)
        self.setChecked(checked)
        self.blockSignals(False)
        self.update()

    def apply_theme(self, theme: CozyTheme, accent: str, accent_soft: str) -> None:
        self._theme = theme
        self._accent = accent
        self._accent_soft = accent_soft
        self.update()

    def enterEvent(self, event) -> None:
        self._hovered = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:
        self._hovered = False
        self.update()
        super().leaveEvent(event)

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        t = self._theme
        active = self.isChecked()
        rect = QRectF(0.5, 0.5, self.width() - 1.0, self.height() - 1.0)
        r = 11.0

        if active:
            bg = QColor(self._accent_soft)
            border = QColor(self._accent)
            fg = QColor(t.text_primary)
        else:
            bg = QColor(t.bg_hover if self._hovered else t.bg_recessed)
            border = QColor(t.border_warm)
            fg = QColor(t.text_secondary)

        p.setBrush(bg)
        p.setPen(QPen(border, 1.0))
        p.drawRoundedRect(rect, r, r)

        # Crisp anti-aliased status dot on the left
        cy = rect.center().y()
        cx = 13.0
        if active:
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(self._accent))
            p.drawEllipse(QPointF(cx, cy), 3.4, 3.4)
        else:
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.setPen(QPen(QColor(t.text_muted), 1.3))
            p.drawEllipse(QPointF(cx, cy), 3.0, 3.0)

        p.setPen(fg)
        p.setFont(self.font())
        text_rect = QRectF(23.0, 0.0, self.width() - 29.0, float(self.height()))
        p.drawText(text_rect, Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, self.text())


class CozyTelemetryChart(QWidget):
    """Smooth anti-aliased QPainter real-time 20s telemetry area chart."""

    def __init__(self, theme: CozyTheme = LIGHT_THEME, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._theme = theme
        self._samples: List[TelemetrySample] = []
        self._spike_timestamps: List[float] = []
        self._ft_threshold_ms: float = 35.0
        self._show_ft = True
        self._show_cpu = True
        self._show_gpu = True

        _f_disp, _f_sans, f_mono = resolve_ui_fonts()
        self._axis_font = make_qfont(f_mono, 10, tabular=True)
        self.setMinimumHeight(134)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

    def apply_theme(self, theme: CozyTheme) -> None:
        self._theme = theme
        self.update()

    def set_series_visibility(self, show_ft: bool, show_cpu: bool, show_gpu: bool) -> None:
        self._show_ft = show_ft
        self._show_cpu = show_cpu
        self._show_gpu = show_gpu
        self.update()

    def set_data(
        self,
        samples: Sequence[TelemetrySample],
        spike_timestamps: Sequence[float],
        ft_threshold_ms: float,
    ) -> None:
        self._samples = list(samples)
        self._spike_timestamps = list(spike_timestamps)
        self._ft_threshold_ms = ft_threshold_ms
        if self.isVisible():
            self.update()

    @staticmethod
    def _smooth_path(points: List[QPointF]) -> QPainterPath:
        path = QPainterPath(points[0])
        if len(points) == 2:
            path.lineTo(points[1])
            return path
        for i in range(1, len(points)):
            prev = points[i - 1]
            curr = points[i]
            mid_x = (prev.x() + curr.x()) / 2.0
            path.cubicTo(QPointF(mid_x, prev.y()), QPointF(mid_x, curr.y()), curr)
        return path

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        t = self._theme
        w = float(self.width())
        h = float(self.height())
        pad_l, pad_r, pad_t, pad_b = 30.0, 8.0, 12.0, 8.0
        samples = self._samples
        has_ft = (
            len(samples) >= 2
            and self._show_ft
            and any((sm.fps.max_frame_time_ms or sm.fps.frame_time_ms) is not None for sm in samples)
        )
        pad_r = 38.0 if has_ft else 8.0
        plot_w = max(40.0, w - pad_l - pad_r)
        plot_h = max(40.0, h - pad_t - pad_b)
        y_bottom = pad_t + plot_h

        # Horizontal warm gridlines + tabular axis labels
        p.setFont(self._axis_font)
        for pct in (0, 50, 100):
            y = y_bottom - (pct / 100.0) * plot_h
            p.setPen(QPen(QColor(t.chart_grid), 1.0))
            p.drawLine(QPointF(pad_l, y), QPointF(w - pad_r, y))
            p.setPen(QColor(t.text_muted))
            p.drawText(
                QRectF(0.0, y - 7.0, pad_l - 6.0, 14.0),
                Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                f"{pct}",
            )

        if len(samples) < 2:
            p.setPen(QColor(t.text_muted))
            p.drawText(
                QRectF(pad_l, pad_t, plot_w, plot_h),
                Qt.AlignmentFlag.AlignCenter,
                "Waiting for telemetry samples…",
            )
            return

        n = len(samples)
        dx = plot_w / max(1, n - 1)

        ft_scale_max = max(
            60.0,
            max(((sm.fps.max_frame_time_ms or sm.fps.frame_time_ms or 0.0) for sm in samples), default=60.0) * 1.12,
        )

        # Right-side ms axis labels & frame-time spike threshold dashed line
        if has_ft:
            p.setPen(QColor(t.accent_terracotta))
            for frac in (0.0, 0.5, 1.0):
                y = y_bottom - frac * plot_h
                p.drawText(
                    QRectF(w - pad_r + 5.0, y - 7.0, pad_r - 6.0, 14.0),
                    Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                    f"{ft_scale_max * frac:.0f}",
                )

            ty = y_bottom - (self._ft_threshold_ms / ft_scale_max) * plot_h
            if pad_t <= ty <= y_bottom:
                dash_pen = QPen(QColor(t.chart_thresh_line), 1.0, Qt.PenStyle.DashLine)
                dash_pen.setDashPattern([4.0, 4.0])
                p.setPen(dash_pen)
                p.drawLine(QPointF(pad_l, ty), QPointF(w - pad_r, ty))

                p.setPen(QColor(t.chart_thresh_lbl))
                lbl_y = max(pad_t, ty - 14.0)
                p.drawText(
                    QRectF(pad_l, lbl_y, plot_w - 2.0, 13.0),
                    Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                    f"{self._ft_threshold_ms:.0f} ms limit",
                )

        cpu_pts: List[QPointF] = []
        gpu_pts: List[QPointF] = []
        ft_pts: List[QPointF] = []

        for i, sm in enumerate(samples):
            x = pad_l + i * dx
            if self._show_cpu:
                y_cpu = y_bottom - (min(100.0, sm.cpu_load_pct) / 100.0) * plot_h
                cpu_pts.append(QPointF(x, y_cpu))
            if self._show_gpu and sm.gpu_load_pct is not None:
                y_gpu = y_bottom - (min(100.0, sm.gpu_load_pct) / 100.0) * plot_h
                gpu_pts.append(QPointF(x, y_gpu))
            if has_ft:
                ft = sm.fps.max_frame_time_ms or sm.fps.frame_time_ms
                if ft is not None:
                    y_ft = y_bottom - (min(ft_scale_max, ft) / ft_scale_max) * plot_h
                    ft_pts.append(QPointF(x, y_ft))

        # Compute each Bezier path once and reuse for both area fill and stroke
        cpu_path = self._smooth_path(cpu_pts) if len(cpu_pts) >= 2 else None
        gpu_path = self._smooth_path(gpu_pts) if len(gpu_pts) >= 2 else None
        ft_path = self._smooth_path(ft_pts) if len(ft_pts) >= 2 else None

        area_pts: Optional[List[QPointF]] = None
        area_curve: Optional[QPainterPath] = None
        area_hex: Optional[str] = None
        if ft_path is not None:
            area_pts, area_curve, area_hex = ft_pts, ft_path, t.accent_terracotta
        elif gpu_path is not None:
            area_pts, area_curve, area_hex = gpu_pts, gpu_path, t.accent_sage
        elif cpu_path is not None:
            area_pts, area_curve, area_hex = cpu_pts, cpu_path, t.accent_ochre

        if area_pts is not None and area_curve is not None and area_hex is not None:
            area = QPainterPath(area_curve)
            area.lineTo(QPointF(area_pts[-1].x(), y_bottom))
            area.lineTo(QPointF(area_pts[0].x(), y_bottom))
            area.closeSubpath()

            grad = QLinearGradient(0.0, pad_t, 0.0, y_bottom)
            top_alpha = 68 if t.is_dark else 52
            grad.setColorAt(0.0, qcolor_alpha(area_hex, top_alpha))
            grad.setColorAt(1.0, qcolor_alpha(area_hex, 0))
            p.fillPath(area, QBrush(grad))

        # Anti-aliased series curves
        for path, hex_col, width in (
            (cpu_path, t.accent_ochre, 1.7),
            (gpu_path, t.accent_sage, 1.7),
            (ft_path, t.accent_terracotta, 2.2),
        ):
            if path is not None:
                pen = QPen(QColor(hex_col), width, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
                p.setPen(pen)
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.drawPath(path)

        # Anti-aliased spike markers
        t_start = samples[0].timestamp
        t_span = max(0.1, samples[-1].timestamp - t_start)
        visible_spikes = [ts for ts in self._spike_timestamps if ts >= t_start][-20:]
        for ts in visible_spikes:
            sx = pad_l + ((ts - t_start) / t_span) * plot_w
            p.setPen(QPen(QColor(t.chart_spike_line), 1.2))
            p.drawLine(QPointF(sx, pad_t), QPointF(sx, y_bottom))
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(t.accent_clay))
            p.drawEllipse(QPointF(sx, pad_t), 3.2, 3.2)
