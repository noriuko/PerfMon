"""Cozy Atelier Base Desktop Application for PerfMon (PySide6 / Qt 6).

Runs quietly as a standard Windows window (never always-on-top) with seamless
Windows 11 titlebar chrome, Light (oatmeal/alabaster) & Cozy Dark (espresso/charcoal)
themes, anti-aliased QPainter bento KPI tiles with pastel icon badges, a smooth
Bezier telemetry area chart, a lag-spike activity feed, and full in-app Settings
& Overlay controls.
"""

from __future__ import annotations

import html
import os
import queue
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable, Deque, List, Optional, Tuple

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QIcon, QTextCursor
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QDialog,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMessageBox,
    QScrollArea,
    QSizePolicy,
    QSlider,
    QStackedWidget,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from ..collectors.manager import TelemetryCollectorManager
from ..config import AppConfig, DetectionThresholds, ExternalSourcesConfig, PollingConfig
from ..core.buffer import TelemetryRingBuffer
from ..core.detector import LagSpikeDetector
from ..core.logger import SpikeLogger
from ..core.recorder import (
    ComparisonRow,
    LoadedRecording,
    MAX_RECORD_SECONDS,
    MIN_RECORD_SECONDS,
    RecordingSummary,
    SessionRecorder,
    compare_recordings,
    export_comparison_csv,
    list_recording_files,
    load_recording_file,
)
from ..core.stress import (
    MAX_STRESS_SECONDS,
    MIN_STRESS_SECONDS,
    StressLeaderboardStore,
    StressResult,
    StressTestConfig,
)
from ..models import Severity, SpikeEvent, TelemetrySample
from .dpi import apply_modern_window_chrome, enable_dpi_awareness
from .hud import InGameOverlayWindow
from .rtss_osd import RTSSOverlayController
from .stress_runner import StressRunnerWindow
from .tokens import CozyTheme, GAP_BENTO, get_theme, make_qfont, pick_font
from .widgets import (
    CozyCard,
    CozyIconBadge,
    CozyPillButton,
    CozyTelemetryChart,
    SegmentedControl,
    ToggleChip,
    ToggleSwitch,
)


def _metric_color(
    value: Optional[float],
    warn: float,
    crit: float,
    theme: CozyTheme,
    default: Optional[str] = None,
) -> str:
    base = default or theme.text_primary
    if value is None:
        return theme.text_muted
    if value >= crit:
        return theme.accent_clay
    if value >= warn:
        return theme.accent_ochre
    return base


class _MainWindow(QWidget):
    """Standard top-level desktop window that invokes cleanup on close."""

    def __init__(self, on_close: Callable[[], None]) -> None:
        super().__init__(None)
        self._on_close = on_close
        self._closed_once = False

    def closeEvent(self, event) -> None:
        if not self._closed_once:
            self._closed_once = True
            self._on_close()
        event.accept()


@dataclass
class _KPICardRefs:
    """Widget references for a 3-tier Bento KPI card (header pill, hero stat, 2 labeled sub-metrics)."""

    pill: QLabel
    hero_val: QLabel
    hero_unit: QLabel
    sub1_lbl: QLabel
    sub1_val: QLabel
    sub2_lbl: QLabel
    sub2_val: QLabel


class _ClickableLabel(QLabel):
    """QLabel emitting a callback on left-click (used for chart legend toggles)."""

    def __init__(self, text: str, on_click: Callable[[], None], parent: Optional[QWidget] = None) -> None:
        super().__init__(text, parent)
        self._on_click = on_click
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._on_click()
            event.accept()
            return
        super().mousePressEvent(event)


@dataclass
class _CoreTileRefs:
    frame: QFrame
    name_lbl: QLabel
    badge_lbl: QLabel
    clock_lbl: QLabel
    temp_lbl: QLabel
    load_lbl: QLabel


class PerformanceMonitorApp:
    """Normal desktop Base App that quietly monitors performance and manages the optional overlay."""

    def __init__(
        self,
        config: AppConfig,
        config_path: Path,
        demo_override: Optional[bool] = None,
        overlay_override: Optional[bool] = None,
    ) -> None:
        enable_dpi_awareness()

        self.config = config
        self.config_path = config_path

        if demo_override is not None:
            self.config.ui.run_mode = "demo" if demo_override else "live"
        if overlay_override is not None:
            self.config.overlay.enabled = overlay_override

        self._theme: CozyTheme = get_theme(getattr(self.config.ui, "theme", "light"))

        # Ensure a QApplication exists before creating any QWidgets
        self._qt_app = QApplication.instance() or QApplication(sys.argv)

        self._collector: Optional[TelemetryCollectorManager] = None
        self._buffer = TelemetryRingBuffer(
            max_seconds=config.polling.ring_buffer_seconds,
            fast_interval_ms=config.polling.fast_interval_ms,
        )
        self._detector = LagSpikeDetector(
            thresholds=config.thresholds,
            enable_hw_only_alerts=config.enable_hw_only_alerts,
        )
        self._logger = SpikeLogger(config.log_dir)
        self._recorder = SessionRecorder()
        self._record_lock = threading.Lock()
        self._completed_summary: Optional[RecordingSummary] = None
        self._last_record_summary: Optional[RecordingSummary] = None
        self._stress_store = StressLeaderboardStore(Path(self.config.log_dir).resolve().parent / "stress_results.json")
        self._active_stress_runner: Optional[StressRunnerWindow] = None
        self._stress_owns_recording: bool = False

        self._queue: "queue.Queue[Tuple[TelemetrySample, Optional[SpikeEvent]]]" = queue.Queue(maxsize=32)
        self._stop_event = threading.Event()
        self._paused = False
        self._worker: Optional[threading.Thread] = None

        self._history: Deque[TelemetrySample] = deque(maxlen=80)
        self._last_sample: Optional[TelemetrySample] = None
        self._spike_timestamps: Deque[float] = deque(maxlen=20)
        self._recent_events: Deque[SpikeEvent] = deque(maxlen=60)
        self._spike_count: int = 0
        self._last_spike_severity: Optional[Severity] = None
        self._label_cache: dict[int, Tuple[str, str]] = {}
        self._pill_cache: dict[int, Tuple[str, str, str]] = {}

        # Chart series visibility
        self._show_ft = True
        self._show_cpu = True
        self._show_gpu = True

        # Themeable widget registries
        self._cards: List[CozyCard] = []
        self._icon_badges: List[Tuple[CozyIconBadge, str]] = []
        self._switches: List[ToggleSwitch] = []
        self._segmented_controls: List[SegmentedControl] = []
        self._chips: List[Tuple[ToggleChip, str]] = []
        self._pill_buttons: List[CozyPillButton] = []
        self._dividers: List[QFrame] = []
        self._primary_labels: List[QLabel] = []
        self._secondary_labels: List[QLabel] = []
        self._muted_labels: List[QLabel] = []

        # Normal desktop window (NOT always-on-top)
        self.window = _MainWindow(on_close=self._cleanup_on_close)
        self.window.setObjectName("MainWindow")
        self.window.setWindowTitle("PerfMon")
        self.window.setMinimumSize(700, 520)
        self.window.resize(config.ui.window_width, config.ui.window_height)
        self.window.move(config.ui.window_x, config.ui.window_y)

        # Paired Cozy Atelier typography (display + clean sans + tabular mono)
        f_disp = pick_font(["Fraunces", "Plus Jakarta Sans", "Georgia"], fallback="Georgia")
        f_sans = pick_font(["Inter", "DM Sans", "Segoe UI Variable Text", "Segoe UI"], fallback="Segoe UI")
        f_mono = pick_font(["Cascadia Mono", "Consolas"], fallback="Consolas")

        self._f_brand = make_qfont(f_disp, 17, bold=True)
        self._f_section = make_qfont(f_disp, 14, bold=True)
        self._f_ui = make_qfont(f_sans, 13)
        self._f_ui_bold = make_qfont(f_sans, 13, bold=True)
        self._f_sm = make_qfont(f_sans, 12)
        self._f_sm_bold = make_qfont(f_sans, 12, semibold=True)
        self._f_xs = make_qfont(f_sans, 11)
        self._f_xs_bold = make_qfont(f_sans, 11, semibold=True)
        self._f_micro = make_qfont(f_sans, 9, bold=True)
        self._f_hero = make_qfont(f_mono, 26, bold=True, tabular=True)
        self._f_hero_unit = make_qfont(f_sans, 13, semibold=True)
        self._f_sub_val = make_qfont(f_mono, 12, bold=True, tabular=True)
        self._f_mono_sm = make_qfont(f_mono, 11, tabular=True)

        self._apply_window_icon()

        # Optional separate fixed-width in-game overlay & on-demand RTSS Full-Screen OSD
        self.overlay = InGameOverlayWindow(
            parent=self.window,
            overlay_cfg=self.config.overlay,
            thresholds=self.config.thresholds,
            on_position_changed=self._on_overlay_moved,
        )
        self.rtss_osd = RTSSOverlayController()

        self._active_page = "overview"
        self._build_ui()
        self._apply_theme()
        self._sync_settings_from_config()
        self._start_collector()

        self._sync_overlay_backend()
        self._refresh_header_state()

        # Live UI drain timer (120 ms)
        self._drain_timer = QTimer(self.window)
        self._drain_timer.setInterval(120)
        self._drain_timer.timeout.connect(self._drain_queue)
        self._drain_timer.start()

        # Toast clear timer
        self._toast_timer = QTimer(self.window)
        self._toast_timer.setSingleShot(True)
        self._toast_timer.timeout.connect(lambda: self._settings_toast.setText(""))

    # ------------------------------------------------------------------
    # Theme Helpers & Global Token QSS
    # ------------------------------------------------------------------

    def _accent_pair(self, role: str) -> Tuple[str, str]:
        t = self._theme
        if role == "sage":
            return t.accent_sage, t.accent_sage_soft
        if role == "ochre":
            return t.accent_ochre, t.accent_ochre_soft
        if role == "clay":
            return t.accent_clay, t.accent_clay_soft
        return t.accent_terracotta, t.accent_terracotta_soft

    def _build_qss(self, t: CozyTheme) -> str:
        return f"""
        QWidget#MainWindow, QWidget#PageCanvas, QWidget#ScrollBody {{
            background-color: {t.bg_canvas};
            color: {t.text_primary};
        }}
        QScrollArea#SettingsScroll {{
            background-color: {t.bg_canvas};
            border: none;
        }}
        QLineEdit {{
            background-color: {t.bg_recessed};
            color: {t.text_primary};
            border: 1px solid {t.border_warm};
            border-radius: 10px;
            padding: 4px 10px;
            selection-background-color: {t.accent_terracotta};
            selection-color: {t.text_on_accent};
        }}
        QLineEdit:focus {{
            border: 1px solid {t.accent_terracotta};
        }}
        QComboBox {{
            background-color: {t.bg_recessed};
            color: {t.text_primary};
            border: 1px solid {t.border_warm};
            border-radius: 10px;
            padding: 5px 10px;
        }}
        QComboBox:focus, QComboBox:hover {{
            border: 1px solid {t.accent_terracotta};
        }}
        QComboBox::drop-down {{
            border: none;
            width: 22px;
        }}
        QComboBox QAbstractItemView {{
            background-color: {t.bg_card};
            color: {t.text_primary};
            border: 1px solid {t.border_warm};
            selection-background-color: {t.accent_terracotta};
            selection-color: {t.text_on_accent};
            outline: 0px;
        }}
        QSlider::groove:horizontal {{
            height: 8px;
            border-radius: 4px;
            background: {t.bg_track_off};
        }}
        QSlider::sub-page:horizontal {{
            height: 8px;
            border-radius: 4px;
            background: {t.accent_terracotta};
        }}
        QSlider::handle:horizontal {{
            width: 18px;
            height: 18px;
            margin: -5px 0;
            border-radius: 9px;
            background: {t.bg_thumb};
            border: 1px solid {t.border_strong};
        }}
        QTextEdit#SpikeLog {{
            background-color: transparent;
            border: none;
            color: {t.text_primary};
        }}
        QScrollBar:vertical {{
            background: transparent;
            width: 8px;
            margin: 2px 0 2px 0;
        }}
        QScrollBar::handle:vertical {{
            background: {t.border_strong};
            border-radius: 4px;
            min-height: 24px;
        }}
        QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{
            height: 0px;
        }}
        QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{
            background: transparent;
        }}
        """

    def _toggle_theme(self) -> None:
        new_name = "light" if self._theme.is_dark else "dark"
        self.config.ui.theme = new_name
        self._theme = get_theme(new_name)
        self._apply_theme()
        try:
            self.config.save(self.config_path)
        except Exception:
            pass

    def _apply_theme(self) -> None:
        t = self._theme
        self.window.setStyleSheet(self._build_qss(t))
        apply_modern_window_chrome(
            self.window,
            caption_hex=t.bg_canvas,
            border_hex=t.border_warm,
            rounded=True,
            dark_mode=t.is_dark,
        )

        for card in self._cards:
            card.apply_theme(t)
        for badge, role in self._icon_badges:
            acc, soft = self._accent_pair(role)
            badge.apply_theme(soft, acc)
        for sw in self._switches:
            sw.apply_theme(t)
        for seg in self._segmented_controls:
            seg.apply_theme(t)
        for chip, role in self._chips:
            acc, soft = self._accent_pair(role)
            chip.apply_theme(t, acc, soft)
        for btn in self._pill_buttons:
            btn.apply_theme(t)
        for div in self._dividers:
            div.setStyleSheet(f"background-color: {t.border_warm}; border: none;")

        for lbl in self._primary_labels:
            lbl.setStyleSheet(f"color: {t.text_primary}; background: transparent;")
        for lbl in self._secondary_labels:
            lbl.setStyleSheet(f"color: {t.text_secondary}; background: transparent;")
        for lbl in self._muted_labels:
            lbl.setStyleSheet(f"color: {t.text_muted}; background: transparent;")

        # Chart & Legend
        self._chart_widget.apply_theme(t)
        self._update_legend_styles()

        # Spikes empty state & count badge
        self._empty_lbl.setStyleSheet(f"color: {t.accent_sage}; background: transparent;")
        self._update_spike_badge_style()
        self._rebuild_spike_log_html()

        self._settings_toast.setStyleSheet(f"color: {t.accent_sage}; background: transparent;")
        if hasattr(self, "_rec_path_lbl"):
            self._rec_path_lbl.setStyleSheet(
                f"background-color: {t.bg_recessed}; color: {t.text_secondary}; "
                f"border: 1px solid {t.border_warm}; border-radius: 10px; padding: 6px 10px;"
            )
        self._update_rtss_status_label()

        self._label_cache.clear()
        self._pill_cache.clear()
        self._refresh_header_state()
        self._update_status_footer()
        if self._last_sample is not None:
            self._render_kpis(self._last_sample)
            self._render_full_view(self._last_sample)
        else:
            for kpi in (self._fps_kpi, self._cpu_kpi, self._gpu_kpi, self._ram_kpi):
                self._set_pill(kpi.pill, "--", t.bg_recessed, t.text_muted)
        self._apply_full_page_theme()
        self._refresh_stress_leaderboard()

    def _update_legend_styles(self) -> None:
        t = self._theme
        self._leg_ft.setStyleSheet(
            f"color: {t.accent_terracotta if self._show_ft else t.text_muted}; background: transparent; padding: 2px 6px;"
        )
        self._leg_cpu.setStyleSheet(
            f"color: {t.accent_ochre if self._show_cpu else t.text_muted}; background: transparent; padding: 2px 6px;"
        )
        self._leg_gpu.setStyleSheet(
            f"color: {t.accent_sage if self._show_gpu else t.text_muted}; background: transparent; padding: 2px 6px;"
        )

    def _update_spike_badge_style(self) -> None:
        t = self._theme
        if self._spike_count == 0:
            bg, fg = t.bg_recessed, t.text_muted
        elif self._last_spike_severity == Severity.CRITICAL:
            bg, fg = t.accent_clay_soft, t.accent_clay
        else:
            bg, fg = t.accent_ochre_soft, t.accent_ochre
        self._spike_badge.setText(str(self._spike_count))
        self._spike_badge.setStyleSheet(
            f"background-color: {bg}; color: {fg}; border-radius: 10px; padding: 2px 9px;"
        )

    # ------------------------------------------------------------------
    # Top-Level Layout & Navigation
    # ------------------------------------------------------------------

    def _build_ui(self) -> None:
        t = self._theme
        root_lay = QVBoxLayout(self.window)
        root_lay.setContentsMargins(0, 0, 0, 0)
        root_lay.setSpacing(0)

        # Header bar
        header = QWidget(self.window)
        header.setObjectName("PageCanvas")
        h_lay = QHBoxLayout(header)
        h_lay.setContentsMargins(18, 12, 18, 12)
        h_lay.setSpacing(8)

        self._live_dot = QLabel("●", header)
        self._live_dot.setFont(self._f_sm)
        h_lay.addWidget(self._live_dot)

        brand_lbl = QLabel("PerfMon", header)
        brand_lbl.setFont(self._f_brand)
        self._primary_labels.append(brand_lbl)
        h_lay.addWidget(brand_lbl)

        self._proc_lbl = QLabel("", header)
        self._proc_lbl.setFont(self._f_sm)
        h_lay.addWidget(self._proc_lbl)
        h_lay.addStretch(1)

        # Segmented Navigation (Overview | Full | Stress | Settings)
        self._nav_seg = SegmentedControl(
            options=[("overview", "Overview"), ("full", "Full"), ("stress", "Stress"), ("settings", "Settings")],
            initial="overview",
            theme=t,
            font=self._f_sm_bold,
            accent_active=False,
            parent=header,
        )
        self._nav_seg.valueChanged.connect(self._switch_page)
        self._segmented_controls.append(self._nav_seg)
        h_lay.addWidget(self._nav_seg)

        h_lay.addSpacing(4)

        # Theme toggle pill
        self._btn_theme = CozyPillButton(
            text="☀ Light" if t.is_dark else "☾ Dark",
            theme=t,
            variant="secondary",
            font=self._f_sm,
            pad_x=12,
            pad_y=5,
            parent=header,
        )
        self._btn_theme.clicked.connect(self._toggle_theme)
        self._pill_buttons.append(self._btn_theme)
        h_lay.addWidget(self._btn_theme)

        # Record benchmark pill
        self._btn_record = CozyPillButton(
            text="● Record",
            theme=t,
            variant="secondary",
            font=self._f_sm_bold,
            pad_x=12,
            pad_y=5,
            parent=header,
        )
        self._btn_record.clicked.connect(self._on_record_button_clicked)
        self._pill_buttons.append(self._btn_record)
        h_lay.addWidget(self._btn_record)

        # Pause pill
        self._btn_pause = CozyPillButton(
            text="Pause",
            theme=t,
            variant="secondary",
            font=self._f_sm,
            pad_x=12,
            pad_y=5,
            parent=header,
        )
        self._btn_pause.clicked.connect(self._toggle_pause)
        self._pill_buttons.append(self._btn_pause)
        h_lay.addWidget(self._btn_pause)

        # Overlay pill
        self._btn_overlay = CozyPillButton(
            text="Overlay",
            theme=t,
            variant="secondary",
            font=self._f_sm_bold,
            pad_x=13,
            pad_y=5,
            parent=header,
        )
        self._btn_overlay.clicked.connect(self._toggle_overlay_button)
        self._pill_buttons.append(self._btn_overlay)
        h_lay.addWidget(self._btn_overlay)

        root_lay.addWidget(header)

        # Hairline warm divider under header
        hdr_div = self._make_divider(self.window)
        root_lay.addWidget(hdr_div)

        # Page stack (Overview | Full | Stress | Settings)
        self._pages = QStackedWidget(self.window)
        root_lay.addWidget(self._pages, 1)

        self._page_overview = QWidget(self._pages)
        self._page_overview.setObjectName("PageCanvas")
        self._page_full = QWidget(self._pages)
        self._page_full.setObjectName("PageCanvas")
        self._page_stress = QWidget(self._pages)
        self._page_stress.setObjectName("PageCanvas")
        self._page_settings = QWidget(self._pages)
        self._page_settings.setObjectName("PageCanvas")

        self._build_overview_page()
        self._build_full_page()
        self._build_stress_page()
        self._build_settings_page()

        self._pages.addWidget(self._page_overview)
        self._pages.addWidget(self._page_full)
        self._pages.addWidget(self._page_stress)
        self._pages.addWidget(self._page_settings)
        self._switch_page("overview")

    def _make_divider(self, parent: QWidget) -> QFrame:
        div = QFrame(parent)
        div.setFixedHeight(1)
        div.setFrameShape(QFrame.Shape.NoFrame)
        self._dividers.append(div)
        return div

    def _apply_window_icon(self) -> None:
        candidates = []
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            candidates.append(Path(meipass) / "assets" / "perfmon.ico")
        if getattr(sys, "frozen", False):
            candidates.append(Path(sys.executable).resolve().parent / "assets" / "perfmon.ico")
        candidates.append(Path.cwd() / "assets" / "perfmon.ico")
        for ico in candidates:
            if ico.is_file():
                try:
                    self.window.setWindowIcon(QIcon(str(ico)))
                    return
                except Exception:
                    pass

    def _switch_page(self, page: str) -> None:
        self._active_page = page
        if page == "settings":
            self._pages.setCurrentWidget(self._page_settings)
        elif page == "stress":
            self._pages.setCurrentWidget(self._page_stress)
            self._refresh_stress_leaderboard()
        elif page == "full":
            self._pages.setCurrentWidget(self._page_full)
            if self._last_sample is not None:
                self._render_full_view(self._last_sample)
        else:
            self._pages.setCurrentWidget(self._page_overview)
        self._nav_seg.setValue(page, emit=False)

    # ------------------------------------------------------------------
    # Page 1: Bento Overview
    # ------------------------------------------------------------------

    def _build_overview_page(self) -> None:
        t = self._theme
        lay = QVBoxLayout(self._page_overview)
        lay.setContentsMargins(18, 16, 18, 14)
        lay.setSpacing(GAP_BENTO)

        # 1. Spacious 4-card KPI Summary Bento Strip
        strip_lay = QHBoxLayout()
        strip_lay.setContentsMargins(0, 0, 0, 0)
        strip_lay.setSpacing(14)

        self._fps_kpi = self._make_kpi_card(strip_lay, "FPS", "fps", "terracotta", "AVG", "1% LOW", "fps")
        self._cpu_kpi = self._make_kpi_card(strip_lay, "CPU", "cpu", "ochre", "USAGE", "CLOCK", "°C")
        self._gpu_kpi = self._make_kpi_card(strip_lay, "GPU", "gpu", "sage", "USAGE", "CLOCK", "°C")
        self._ram_kpi = self._make_kpi_card(strip_lay, "Memory", "ram", "clay", "USED", "PAGE/S", "%")
        lay.addLayout(strip_lay)

        # 2. Live Telemetry Area Chart Bento Card
        self._chart_card = CozyCard(self._page_overview, theme=t, radius=20, pad_x=20, pad_y=16)
        self._cards.append(self._chart_card)
        ch_lay = self._chart_card.body_layout

        ch_hdr = QHBoxLayout()
        ch_hdr.setContentsMargins(0, 0, 0, 8)
        ch_hdr.setSpacing(8)

        ch_title = QLabel("Live Telemetry", self._chart_card)
        ch_title.setFont(self._f_section)
        self._primary_labels.append(ch_title)
        ch_hdr.addWidget(ch_title)

        ch_sub = QLabel("20s window", self._chart_card)
        ch_sub.setFont(self._f_xs)
        self._muted_labels.append(ch_sub)
        ch_hdr.addWidget(ch_sub)
        ch_hdr.addStretch(1)

        self._leg_ft = _ClickableLabel("● Frame Time", lambda: self._toggle_series("ft"), self._chart_card)
        self._leg_ft.setFont(self._f_xs_bold)
        self._leg_cpu = _ClickableLabel("● CPU %", lambda: self._toggle_series("cpu"), self._chart_card)
        self._leg_cpu.setFont(self._f_xs_bold)
        self._leg_gpu = _ClickableLabel("● GPU %", lambda: self._toggle_series("gpu"), self._chart_card)
        self._leg_gpu.setFont(self._f_xs_bold)
        ch_hdr.addWidget(self._leg_ft)
        ch_hdr.addWidget(self._leg_cpu)
        ch_hdr.addWidget(self._leg_gpu)

        ch_lay.addLayout(ch_hdr)

        self._chart_widget = CozyTelemetryChart(theme=t, parent=self._chart_card)
        ch_lay.addWidget(self._chart_widget)
        lay.addWidget(self._chart_card)

        # 3. Lag Spikes & Activity Bento Card
        self._spikes_card = CozyCard(self._page_overview, theme=t, radius=20, pad_x=20, pad_y=16)
        self._cards.append(self._spikes_card)
        sp_lay = self._spikes_card.body_layout

        sp_hdr = QHBoxLayout()
        sp_hdr.setContentsMargins(0, 0, 0, 8)
        sp_hdr.setSpacing(6)

        sp_title = QLabel("Lag Spikes", self._spikes_card)
        sp_title.setFont(self._f_section)
        self._primary_labels.append(sp_title)
        sp_hdr.addWidget(sp_title)

        self._spike_badge = QLabel("0", self._spikes_card)
        self._spike_badge.setFont(self._f_mono_sm)
        sp_hdr.addWidget(self._spike_badge)
        sp_hdr.addStretch(1)

        for label, cb in [("Clear", self._clear_log), ("Export CSV", self._export_csv), ("Logs", self._open_logs_folder)]:
            btn = CozyPillButton(label, theme=t, variant="ghost", font=self._f_xs, pad_x=10, pad_y=4, parent=self._spikes_card)
            btn.clicked.connect(cb)
            self._pill_buttons.append(btn)
            sp_hdr.addWidget(btn)

        sp_lay.addLayout(sp_hdr)

        # Calm empty state vs scrollable spike log
        self._spikes_stack = QStackedWidget(self._spikes_card)

        empty_wrap = QWidget(self._spikes_stack)
        empty_lay = QVBoxLayout(empty_wrap)
        empty_lay.setContentsMargins(0, 12, 0, 12)
        self._empty_lbl = QLabel("●  All smooth — no lag spikes detected", empty_wrap)
        self._empty_lbl.setFont(self._f_sm)
        self._empty_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        empty_lay.addWidget(self._empty_lbl)
        self._spikes_stack.addWidget(empty_wrap)

        self._log_text = QTextEdit(self._spikes_stack)
        self._log_text.setObjectName("SpikeLog")
        self._log_text.setReadOnly(True)
        self._log_text.setFont(self._f_sm)
        self._spikes_stack.addWidget(self._log_text)
        self._spikes_stack.setCurrentIndex(0)

        sp_lay.addWidget(self._spikes_stack, 1)
        lay.addWidget(self._spikes_card, 1)

        # 4. Quiet Minimal Status Dots Footer
        footer_lay = QHBoxLayout()
        footer_lay.setContentsMargins(2, 0, 2, 0)
        footer_lay.setSpacing(14)

        self._status_dots: dict[str, QLabel] = {}
        for key, label in [("fps", "FPS"), ("gpu", "GPU"), ("pdh", "PDH"), ("lhm", "CPU Temp")]:
            lbl = QLabel(f"○ {label}", self._page_overview)
            lbl.setFont(self._f_xs)
            footer_lay.addWidget(lbl)
            self._status_dots[key] = lbl

        footer_lay.addStretch(1)
        self._mode_footer_lbl = QLabel("Processed locally", self._page_overview)
        self._mode_footer_lbl.setFont(self._f_xs)
        self._muted_labels.append(self._mode_footer_lbl)
        footer_lay.addWidget(self._mode_footer_lbl)

        lay.addLayout(footer_lay)

    def _make_kpi_card(
        self,
        parent_lay: QHBoxLayout,
        title: str,
        icon_kind: str,
        role: str,
        sub1_title: str,
        sub2_title: str,
        default_unit: str,
    ) -> _KPICardRefs:
        t = self._theme
        card = CozyCard(self._page_overview, theme=t, radius=16, pad_x=15, pad_y=12)
        card.setFixedHeight(138)
        self._cards.append(card)
        parent_lay.addWidget(card, 1)

        inner = card.body_layout
        inner.setSpacing(6)

        # Tier 1: Icon badge + Title + Semantic status pill
        top = QHBoxLayout()
        top.setContentsMargins(0, 0, 0, 0)
        top.setSpacing(8)

        acc, soft = self._accent_pair(role)
        badge = CozyIconBadge(icon_kind, theme=t, soft_bg=soft, accent=acc, size=30, parent=card)
        self._icon_badges.append((badge, role))
        top.addWidget(badge)

        title_lbl = QLabel(title, card)
        title_lbl.setFont(self._f_sm_bold)
        self._primary_labels.append(title_lbl)
        top.addWidget(title_lbl)
        top.addStretch(1)

        pill_lbl = QLabel("--", card)
        pill_lbl.setFont(self._f_micro)
        pill_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        top.addWidget(pill_lbl)
        inner.addLayout(top)

        # Tier 2: Prominent hero figure + unit
        val_row = QHBoxLayout()
        val_row.setContentsMargins(0, 0, 0, 0)
        val_row.setSpacing(4)

        val_lbl = QLabel("--", card)
        val_lbl.setFont(self._f_hero)
        val_row.addWidget(val_lbl)

        unit_lbl = QLabel(default_unit, card)
        unit_lbl.setFont(self._f_hero_unit)
        unit_lbl.setAlignment(Qt.AlignmentFlag.AlignBottom | Qt.AlignmentFlag.AlignLeft)
        unit_lbl.setContentsMargins(0, 0, 0, 3)
        self._muted_labels.append(unit_lbl)
        val_row.addWidget(unit_lbl)
        val_row.addStretch(1)
        inner.addLayout(val_row)

        # Hairline warm divider separating hero stat from secondary metrics
        inner.addWidget(self._make_divider(card))

        # Tier 3: Two distinct labeled secondary metric columns
        sub_row = QHBoxLayout()
        sub_row.setContentsMargins(0, 2, 0, 0)
        sub_row.setSpacing(10)

        def _make_sub_col(caption: str) -> Tuple[QLabel, QLabel]:
            col = QVBoxLayout()
            col.setContentsMargins(0, 0, 0, 0)
            col.setSpacing(1)
            cap = QLabel(caption, card)
            cap.setFont(self._f_micro)
            self._muted_labels.append(cap)
            val = QLabel("--", card)
            val.setFont(self._f_sub_val)
            col.addWidget(cap)
            col.addWidget(val)
            sub_row.addLayout(col, 1)
            return cap, val

        sub1_lbl, sub1_val = _make_sub_col(sub1_title)
        sub2_lbl, sub2_val = _make_sub_col(sub2_title)
        inner.addLayout(sub_row)

        return _KPICardRefs(
            pill=pill_lbl,
            hero_val=val_lbl,
            hero_unit=unit_lbl,
            sub1_lbl=sub1_lbl,
            sub1_val=sub1_val,
            sub2_lbl=sub2_lbl,
            sub2_val=sub2_val,
        )

    def _toggle_series(self, key: str) -> None:
        if key == "ft":
            self._show_ft = not self._show_ft
        elif key == "cpu":
            self._show_cpu = not self._show_cpu
        elif key == "gpu":
            self._show_gpu = not self._show_gpu
        self._update_legend_styles()
        self._chart_widget.set_series_visibility(self._show_ft, self._show_cpu, self._show_gpu)

    # ------------------------------------------------------------------
    # Page 1b: Full View — CPU/GPU Wattage & Per-Core Clocks / Temps
    # ------------------------------------------------------------------

    def _build_full_page(self) -> None:
        t = self._theme
        outer_lay = QVBoxLayout(self._page_full)
        outer_lay.setContentsMargins(0, 0, 0, 0)
        outer_lay.setSpacing(0)

        scroll = QScrollArea(self._page_full)
        scroll.setObjectName("SettingsScroll")
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        outer_lay.addWidget(scroll)

        body = QWidget(scroll)
        body.setObjectName("ScrollBody")
        body_lay = QVBoxLayout(body)
        body_lay.setContentsMargins(18, 14, 18, 16)
        body_lay.setSpacing(GAP_BENTO)
        scroll.setWidget(body)

        # 1. Power & Thermal Summary Card
        pwr_card, pwr_lay = self._make_section_card(
            body,
            "Power & Thermal Summary",
            "Live CPU and GPU wattage plus core-to-core thermal and frequency spread",
        )
        body_lay.addWidget(pwr_card)

        pwr_grid = QGridLayout()
        pwr_grid.setContentsMargins(0, 2, 0, 2)
        pwr_grid.setHorizontalSpacing(12)
        pwr_grid.setVerticalSpacing(10)

        self._full_stat_frames: List[QFrame] = []

        def _make_stat_box(col: int, caption: str, sub_default: str) -> Tuple[QLabel, QLabel]:
            box = QFrame(pwr_card)
            box.setFrameShape(QFrame.Shape.NoFrame)
            self._full_stat_frames.append(box)
            bl = QVBoxLayout(box)
            bl.setContentsMargins(12, 10, 12, 10)
            bl.setSpacing(3)

            c_lbl = QLabel(caption, box)
            c_lbl.setFont(self._f_micro)
            self._muted_labels.append(c_lbl)
            bl.addWidget(c_lbl)

            v_lbl = QLabel("--", box)
            v_lbl.setFont(self._f_sub_val)
            bl.addWidget(v_lbl)

            s_lbl = QLabel(sub_default, box)
            s_lbl.setFont(self._f_xs)
            self._muted_labels.append(s_lbl)
            bl.addWidget(s_lbl)

            pwr_grid.addWidget(box, 0, col)
            pwr_grid.setColumnStretch(col, 1)
            return v_lbl, s_lbl

        self._full_cpu_pwr_val, self._full_cpu_pwr_sub = _make_stat_box(0, "CPU POWER", "Package")
        self._full_gpu_pwr_val, self._full_gpu_pwr_sub = _make_stat_box(1, "GPU POWER", "Board")
        self._full_tot_pwr_val, self._full_tot_pwr_sub = _make_stat_box(2, "COMBINED", "CPU + GPU")
        self._full_spread_val, self._full_spread_sub = _make_stat_box(3, "CORE SPREAD", "Temp / Clock Δ")
        pwr_lay.addLayout(pwr_grid)

        # 2. Per-Core Clocks, Temps & Load Card
        cores_card, cores_lay = self._make_section_card(
            body,
            "CPU Per-Core Clocks & Temperatures",
            "Inspect individual cores to spot thermal hotspots or slower-boosting cores",
        )
        body_lay.addWidget(cores_card)

        self._full_cores_empty = QLabel(
            "Waiting for per-core sensors… Run as Administrator for LibreHardwareMonitor, or enable Shared Memory Support in HWiNFO64.",
            cores_card,
        )
        self._full_cores_empty.setFont(self._f_sm)
        self._full_cores_empty.setWordWrap(True)
        self._muted_labels.append(self._full_cores_empty)
        cores_lay.addWidget(self._full_cores_empty)

        self._full_cores_temp_hint = QLabel(
            "Note: This CPU's LibreHardwareMonitor driver only reports package/CCD temp. "
            "To show per-core temperatures, open HWiNFO64 Sensors and enable Settings → Shared Memory Support.",
            cores_card,
        )
        self._full_cores_temp_hint.setFont(self._f_xs)
        self._full_cores_temp_hint.setWordWrap(True)
        self._full_cores_temp_hint.setVisible(False)
        self._muted_labels.append(self._full_cores_temp_hint)
        cores_lay.addWidget(self._full_cores_temp_hint)

        self._full_cores_wrap = QWidget(cores_card)
        self._full_cores_grid = QGridLayout(self._full_cores_wrap)
        self._full_cores_grid.setContentsMargins(0, 4, 0, 4)
        self._full_cores_grid.setHorizontalSpacing(10)
        self._full_cores_grid.setVerticalSpacing(10)
        self._full_cores_wrap.setVisible(False)
        cores_lay.addWidget(self._full_cores_wrap)

        self._core_tiles: List[_CoreTileRefs] = []
        body_lay.addStretch(1)

    def _apply_full_page_theme(self) -> None:
        t = self._theme
        box_css = (
            f"background-color: {t.bg_recessed}; "
            f"border: 1px solid {t.border_warm}; "
            f"border-radius: 12px;"
        )
        for box in getattr(self, "_full_stat_frames", []):
            box.setStyleSheet(box_css)
        for tile in getattr(self, "_core_tiles", []):
            tile.frame.setStyleSheet(box_css)

    def _ensure_core_tiles(self, count: int) -> None:
        if len(self._core_tiles) == count:
            return
        # Clear existing tiles
        for tile in self._core_tiles:
            self._full_cores_grid.removeWidget(tile.frame)
            tile.frame.deleteLater()
        self._core_tiles.clear()

        t = self._theme
        box_css = (
            f"background-color: {t.bg_recessed}; "
            f"border: 1px solid {t.border_warm}; "
            f"border-radius: 12px;"
        )
        cols = 2
        for idx in range(count):
            frame = QFrame(self._full_cores_wrap)
            frame.setFrameShape(QFrame.Shape.NoFrame)
            frame.setStyleSheet(box_css)
            fl = QVBoxLayout(frame)
            fl.setContentsMargins(12, 9, 12, 9)
            fl.setSpacing(6)

            top = QHBoxLayout()
            top.setContentsMargins(0, 0, 0, 0)
            top.setSpacing(6)
            name_lbl = QLabel(f"Core #{idx + 1}", frame)
            name_lbl.setFont(self._f_sm_bold)
            name_lbl.setStyleSheet(f"color: {t.text_primary}; background: transparent; border: none;")
            top.addWidget(name_lbl)
            top.addStretch(1)

            badge_lbl = QLabel("", frame)
            badge_lbl.setFont(self._f_micro)
            badge_lbl.setVisible(False)
            top.addWidget(badge_lbl)
            fl.addLayout(top)

            metrics_row = QHBoxLayout()
            metrics_row.setContentsMargins(0, 0, 0, 0)
            metrics_row.setSpacing(12)

            clock_lbl = QLabel("-- GHz", frame)
            clock_lbl.setFont(self._f_mono_sm)
            temp_lbl = QLabel("-- °C", frame)
            temp_lbl.setFont(self._f_mono_sm)
            load_lbl = QLabel("--%", frame)
            load_lbl.setFont(self._f_mono_sm)

            metrics_row.addWidget(clock_lbl)
            metrics_row.addWidget(temp_lbl)
            metrics_row.addStretch(1)
            metrics_row.addWidget(load_lbl)
            fl.addLayout(metrics_row)

            r, c = divmod(idx, cols)
            self._full_cores_grid.addWidget(frame, r, c)
            self._full_cores_grid.setColumnStretch(c, 1)
            self._core_tiles.append(
                _CoreTileRefs(
                    frame=frame,
                    name_lbl=name_lbl,
                    badge_lbl=badge_lbl,
                    clock_lbl=clock_lbl,
                    temp_lbl=temp_lbl,
                    load_lbl=load_lbl,
                )
            )

    def _render_full_view(self, s: TelemetrySample) -> None:
        t = self._theme
        # Power summary tiles
        if s.cpu_power_w is not None:
            self._set_lbl(self._full_cpu_pwr_val, f"{s.cpu_power_w:.1f} W", t.text_primary)
            self._set_lbl(
                self._full_cpu_pwr_sub,
                f"Package · {s.cpu_temp_c:.0f}°C" if s.cpu_temp_c is not None else "Package",
                t.text_muted,
            )
        else:
            self._set_lbl(self._full_cpu_pwr_val, "-- W", t.text_muted)
            self._set_lbl(self._full_cpu_pwr_sub, "Needs LHM (Admin)", t.text_muted)

        if s.gpu_power_w is not None:
            self._set_lbl(self._full_gpu_pwr_val, f"{s.gpu_power_w:.1f} W", t.text_primary)
            self._set_lbl(
                self._full_gpu_pwr_sub,
                f"Board · {s.gpu_temp_c:.0f}°C" if s.gpu_temp_c is not None else "Board",
                t.text_muted,
            )
        else:
            self._set_lbl(self._full_gpu_pwr_val, "-- W", t.text_muted)
            self._set_lbl(self._full_gpu_pwr_sub, "N/A", t.text_muted)

        if s.cpu_power_w is not None or s.gpu_power_w is not None:
            total_w = (s.cpu_power_w or 0.0) + (s.gpu_power_w or 0.0)
            self._set_lbl(self._full_tot_pwr_val, f"{total_w:.1f} W", t.accent_terracotta)
            self._set_lbl(self._full_tot_pwr_sub, "CPU + GPU Draw", t.text_muted)
        else:
            self._set_lbl(self._full_tot_pwr_val, "-- W", t.text_muted)
            self._set_lbl(self._full_tot_pwr_sub, "CPU + GPU Draw", t.text_muted)

        clks = s.cpu_per_core_clock_mhz
        tmps = s.cpu_per_core_temp_c
        loads = s.cpu_per_core_pct
        core_count = max(len(clks), len(tmps))

        if core_count == 0:
            self._set_lbl(self._full_spread_val, "--", t.text_muted)
            self._set_lbl(self._full_spread_sub, "No per-core data", t.text_muted)
            self._full_cores_empty.setVisible(True)
            self._full_cores_temp_hint.setVisible(False)
            self._full_cores_wrap.setVisible(False)
            return

        self._full_cores_temp_hint.setVisible(len(tmps) == 0)

        # Compute core spread summary
        spread_parts: List[str] = []
        if len(tmps) >= 2:
            t_delta = max(tmps) - min(tmps)
            spread_parts.append(f"Δ {t_delta:.1f}°C")
        if len(clks) >= 2:
            spread_parts.append(f"{min(clks)/1000.0:.2f}–{max(clks)/1000.0:.2f} GHz")
        self._set_lbl(
            self._full_spread_val,
            spread_parts[0] if spread_parts else "--",
            t.accent_ochre if (len(tmps) >= 2 and (max(tmps) - min(tmps)) >= 10.0) else t.text_primary,
        )
        self._set_lbl(
            self._full_spread_sub,
            spread_parts[1] if len(spread_parts) > 1 else f"{core_count} cores tracked",
            t.text_muted,
        )

        self._full_cores_empty.setVisible(False)
        self._full_cores_wrap.setVisible(True)
        self._ensure_core_tiles(core_count)

        hottest_idx = max(range(len(tmps)), key=lambda i: tmps[i]) if len(tmps) >= 2 else -1
        temp_spread = (max(tmps) - min(tmps)) if len(tmps) >= 2 else 0.0
        slowest_idx = min(range(len(clks)), key=lambda i: clks[i]) if len(clks) >= 2 else -1
        fastest_idx = max(range(len(clks)), key=lambda i: clks[i]) if len(clks) >= 2 else -1
        clk_spread = (max(clks) - min(clks)) if len(clks) >= 2 else 0.0

        cpu_crit = self.config.thresholds.cpu_thermal_temp_c
        # Map logical CPU loads to physical cores (handles SMT/Hyper-Threading 2 threads/core)
        threads_per_core = max(1, len(loads) // core_count) if (loads and core_count > 0) else 1

        for idx, tile in enumerate(self._core_tiles):
            lbl = s.cpu_core_labels[idx] if idx < len(s.cpu_core_labels) else f"Core #{idx + 1}"
            self._set_lbl(tile.name_lbl, lbl, t.text_primary)

            # Badge: prioritize Hottest (>2°C spread), then Slowest (>150 MHz spread), then Peak
            if idx == hottest_idx and temp_spread >= 2.0:
                tile.badge_lbl.setVisible(True)
                self._set_pill(tile.badge_lbl, "HOTTEST", t.accent_clay_soft, t.accent_clay)
            elif idx == slowest_idx and clk_spread >= 150.0:
                tile.badge_lbl.setVisible(True)
                self._set_pill(tile.badge_lbl, "SLOWEST", t.accent_ochre_soft, t.accent_ochre)
            elif idx == fastest_idx and clk_spread >= 150.0:
                tile.badge_lbl.setVisible(True)
                self._set_pill(tile.badge_lbl, "PEAK", t.accent_sage_soft, t.accent_sage)
            else:
                tile.badge_lbl.setVisible(False)

            if idx < len(clks):
                clk_col = t.accent_ochre if (idx == slowest_idx and clk_spread >= 150.0) else t.text_primary
                self._set_lbl(tile.clock_lbl, f"{clks[idx] / 1000.0:.2f} GHz", clk_col)
            else:
                self._set_lbl(tile.clock_lbl, "-- GHz", t.text_muted)

            if idx < len(tmps):
                tv = tmps[idx]
                t_col = _metric_color(tv, 78.0, cpu_crit, t)
                self._set_lbl(tile.temp_lbl, f"{tv:.1f} °C", t_col)
            else:
                self._set_lbl(tile.temp_lbl, "-- °C", t.text_muted)

            if loads:
                start_l = idx * threads_per_core
                slice_l = loads[start_l : start_l + threads_per_core]
                if slice_l:
                    core_load = max(slice_l)
                    l_col = t.accent_ochre if core_load >= 90.0 else t.text_secondary
                    self._set_lbl(tile.load_lbl, f"{core_load:.0f}%", l_col)
                else:
                    self._set_lbl(tile.load_lbl, "--%", t.text_muted)
            else:
                self._set_lbl(tile.load_lbl, "--%", t.text_muted)

    # ------------------------------------------------------------------
    # Page 1c: Stress Test & Saved Scores Leaderboard
    # ------------------------------------------------------------------

    def _build_stress_page(self) -> None:
        t = self._theme
        outer_lay = QVBoxLayout(self._page_stress)
        outer_lay.setContentsMargins(0, 0, 0, 0)
        outer_lay.setSpacing(0)

        scroll = QScrollArea(self._page_stress)
        scroll.setObjectName("SettingsScroll")
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        outer_lay.addWidget(scroll)

        body = QWidget(scroll)
        body.setObjectName("ScrollBody")
        body_lay = QVBoxLayout(body)
        body_lay.setContentsMargins(18, 14, 18, 16)
        body_lay.setSpacing(GAP_BENTO)
        scroll.setWidget(body)

        # --- Card 1: Stress Test Setup ---
        cfg_card, cfg_lay = self._make_section_card(
            body,
            "CPU & GPU Stress Test",
            "Sustained workload in a dedicated window with automatic telemetry recording and scoring",
        )
        body_lay.addWidget(cfg_card)

        self._ed_stress_name = self._add_input_row(
            cfg_card,
            cfg_lay,
            "Result Name",
            hint="Optional label for the leaderboard (e.g. Stock, Undervolt -30mV, Performance Mode)",
        )
        self._ed_stress_name.setPlaceholderText("e.g. Boost Profile A")

        self._seg_stress_cpu = self._add_segmented_row(
            cfg_card,
            cfg_lay,
            "CPU Workload",
            [("multi", "Multi-Core"), ("single", "Single-Core")],
        )
        self._seg_stress_cpu.setValue("multi", emit=False)

        self._sw_stress_gpu = self._add_switch_row(
            cfg_card,
            cfg_lay,
            "Include GPU Stress Test",
            "Render a fixed-resolution OpenGL raymarching shader alongside the CPU workload",
        )
        self._sw_stress_gpu.setCheckedSilent(True)

        self._seg_stress_res = self._add_segmented_row(
            cfg_card,
            cfg_lay,
            "GPU Resolution",
            [("720p", "720p"), ("1080p", "1080p"), ("1440p", "1440p")],
        )
        self._seg_stress_res.setValue("1080p", emit=False)

        # Duration row (presets + custom input)
        dur_row = QHBoxLayout()
        dur_row.setContentsMargins(0, 6, 0, 6)
        dur_row.setSpacing(8)

        dur_lbl = QLabel("Duration", cfg_card)
        dur_lbl.setFont(self._f_sm)
        self._primary_labels.append(dur_lbl)
        dur_row.addWidget(dur_lbl)
        dur_row.addStretch(1)

        self._ed_stress_dur = QLineEdit("5", cfg_card)
        self._ed_stress_dur.setFont(self._f_mono_sm)
        self._ed_stress_dur.setAlignment(Qt.AlignmentFlag.AlignRight)
        self._ed_stress_dur.setFixedWidth(64)

        self._seg_stress_unit = SegmentedControl(
            options=[("min", "Min"), ("sec", "Sec")],
            initial="min",
            theme=t,
            font=self._f_xs_bold,
            accent_active=True,
            parent=cfg_card,
        )
        self._segmented_controls.append(self._seg_stress_unit)

        for p_lbl, p_val, p_unit in [("30s", "30", "sec"), ("5m", "5", "min"), ("10m", "10", "min"), ("15m", "15", "min")]:
            b = CozyPillButton(p_lbl, theme=t, variant="recessed", font=self._f_xs_bold, pad_x=10, pad_y=4, parent=cfg_card)
            b.clicked.connect(
                lambda _c=False, v=p_val, u=p_unit: (self._ed_stress_dur.setText(v), self._seg_stress_unit.setValue(u))
            )
            self._pill_buttons.append(b)
            dur_row.addWidget(b)

        dur_row.addSpacing(4)
        dur_row.addWidget(self._ed_stress_dur)
        dur_row.addWidget(self._seg_stress_unit)
        cfg_lay.addLayout(dur_row)

        cfg_lay.addSpacing(6)
        start_row = QHBoxLayout()
        start_row.setContentsMargins(0, 2, 0, 2)
        start_row.setSpacing(10)

        self._btn_start_stress = CozyPillButton(
            "▶  Start Stress Test",
            theme=t,
            variant="primary",
            font=self._f_ui_bold,
            pad_x=20,
            pad_y=8,
            parent=cfg_card,
        )
        self._btn_start_stress.clicked.connect(self._on_start_stress_clicked)
        self._pill_buttons.append(self._btn_start_stress)
        start_row.addWidget(self._btn_start_stress)

        self._stress_status_lbl = QLabel("Opens a live stress window with an instant Stop button", cfg_card)
        self._stress_status_lbl.setFont(self._f_xs)
        self._muted_labels.append(self._stress_status_lbl)
        start_row.addWidget(self._stress_status_lbl, 1)
        cfg_lay.addLayout(start_row)

        # --- Card 2: Mini Leaderboard ---
        lb_card = CozyCard(body, theme=t, radius=20, pad_x=20, pad_y=18)
        self._cards.append(lb_card)
        lb_lay = lb_card.body_layout

        lb_hdr = QHBoxLayout()
        lb_hdr.setContentsMargins(0, 0, 0, 4)
        lb_hdr.setSpacing(10)

        lb_title_col = QVBoxLayout()
        lb_title_col.setSpacing(2)
        lb_title = QLabel("Saved Results Leaderboard", lb_card)
        lb_title.setFont(self._f_section)
        self._primary_labels.append(lb_title)
        lb_title_col.addWidget(lb_title)

        lb_sub = QLabel("Ranked highest score first — compare boosts, fan curves, and thermal profiles", lb_card)
        lb_sub.setFont(self._f_xs)
        self._secondary_labels.append(lb_sub)
        lb_title_col.addWidget(lb_sub)
        lb_hdr.addLayout(lb_title_col, 1)

        self._seg_lb_filter = SegmentedControl(
            options=[("all", "All"), ("multi_gpu", "Multi+GPU"), ("multi", "Multi"), ("single", "1-Core")],
            initial="all",
            theme=t,
            font=self._f_xs_bold,
            accent_active=True,
            parent=lb_card,
        )
        self._seg_lb_filter.valueChanged.connect(lambda _v: self._refresh_stress_leaderboard())
        self._segmented_controls.append(self._seg_lb_filter)
        lb_hdr.addWidget(self._seg_lb_filter)

        lb_lay.addLayout(lb_hdr)
        lb_lay.addSpacing(8)
        lb_lay.addWidget(self._make_divider(lb_card))
        lb_lay.addSpacing(8)

        self._lb_rows_wrap = QWidget(lb_card)
        self._lb_rows_lay = QVBoxLayout(self._lb_rows_wrap)
        self._lb_rows_lay.setContentsMargins(0, 0, 0, 0)
        self._lb_rows_lay.setSpacing(8)
        lb_lay.addWidget(self._lb_rows_wrap)

        body_lay.addWidget(lb_card)
        body_lay.addStretch(1)
        self._refresh_stress_leaderboard()

    def _on_start_stress_clicked(self) -> None:
        if self._active_stress_runner is not None and self._active_stress_runner.isVisible():
            self._active_stress_runner.raise_()
            self._active_stress_runner.activateWindow()
            return

        try:
            raw_val = float(self._ed_stress_dur.text().strip())
        except ValueError:
            QMessageBox.warning(self.window, "Invalid Duration", "Please enter a valid number for stress test duration.")
            return

        secs = int(round(raw_val * 60.0)) if self._seg_stress_unit.value() == "min" else int(round(raw_val))
        if secs < MIN_STRESS_SECONDS or secs > MAX_STRESS_SECONDS:
            QMessageBox.warning(
                self.window,
                "Duration Out of Range",
                f"Stress test duration must be between {MIN_STRESS_SECONDS} seconds and 60 minutes.",
            )
            return

        cfg = StressTestConfig(
            name=self._ed_stress_name.text().strip(),
            duration_sec=secs,
            single_core=(self._seg_stress_cpu.value() == "single"),
            enable_gpu=self._sw_stress_gpu.isChecked(),
            gpu_resolution=self._seg_stress_res.value() or "1080p",
        )
        self.launch_stress_test(cfg)

    def launch_stress_test(self, cfg: StressTestConfig) -> StressRunnerWindow:
        """Open the dedicated StressRunnerWindow and begin the timed stress test + auto-recording."""
        def _start_rec(c: StressTestConfig) -> None:
            self._stress_owns_recording = True
            # Pad recorder target slightly so the StressRunnerWindow stops it cleanly at exact completion
            self.start_recording(
                duration_seconds=min(MAX_RECORD_SECONDS, c.duration_sec + 30),
                label=c.name or c.mode_label,
            )

        def _stop_rec() -> Tuple[Optional[RecordingSummary], Optional[Path]]:
            summary = self.stop_recording()
            self._stress_owns_recording = False
            saved: Optional[Path] = None
            if summary is not None and summary.sample_count > 0:
                saved = self._auto_save_recording_csv(summary)
                self._last_record_summary = summary
            return summary, saved

        runner = StressRunnerWindow(
            cfg=cfg,
            theme=self._theme,
            get_latest_sample=lambda: self._last_sample,
            on_start_recording=_start_rec,
            on_stop_recording=_stop_rec,
            on_finished=self._on_stress_test_finished,
            parent=self.window,
        )
        self._active_stress_runner = runner
        self._stress_status_lbl.setText(f"Running {cfg.mode_label} stress test in separate window…")
        runner.show()
        runner.start_test()
        return runner

    def _on_stress_test_finished(
        self,
        result: StressResult,
        summary: Optional[RecordingSummary],
        saved_csv: Optional[Path],
    ) -> None:
        self._active_stress_runner = None
        self._stress_owns_recording = False
        self._stress_status_lbl.setText("Opens a live stress window with an instant Stop button")
        self._show_stress_result_dialog(result, summary, saved_csv)

    def _show_stress_result_dialog(
        self,
        result: StressResult,
        summary: Optional[RecordingSummary],
        saved_csv: Optional[Path],
    ) -> None:
        t = self._theme
        dlg = QDialog(self.window)
        dlg.setWindowTitle("Stress Test Results")
        dlg.setModal(False)
        dlg.resize(520, 470)
        dlg.setStyleSheet(self._build_qss(t) + f"\nQDialog {{ background-color: {t.bg_canvas}; color: {t.text_primary}; }}")
        apply_modern_window_chrome(dlg, caption_hex=t.bg_canvas, border_hex=t.border_warm, rounded=True, dark_mode=t.is_dark)

        lay = QVBoxLayout(dlg)
        lay.setContentsMargins(20, 18, 20, 18)
        lay.setSpacing(12)

        status_txt = "Stress Test Complete" if result.completed else "Stress Test Stopped Early"
        hdr = QLabel(status_txt, dlg)
        hdr.setFont(self._f_section)
        hdr.setStyleSheet(f"color: {t.text_primary}; background: transparent;")
        lay.addWidget(hdr)

        sub = QLabel(
            f"{result.mode_label}  ·  Ran {result.duration_actual_sec:.1f}s / {result.duration_target_sec}s",
            dlg,
        )
        sub.setFont(self._f_xs)
        sub.setStyleSheet(f"color: {t.text_muted}; background: transparent;")
        lay.addWidget(sub)

        # Hero score bento card
        sc_card = CozyCard(dlg, theme=t, radius=16, pad_x=16, pad_y=12)
        sc_grid = QGridLayout()
        sc_grid.setContentsMargins(0, 0, 0, 0)
        sc_grid.setHorizontalSpacing(14)

        def _score_col(col: int, caption: str, val_txt: str, accent: str) -> None:
            c = QLabel(caption, sc_card)
            c.setFont(self._f_micro)
            c.setStyleSheet(f"color: {t.text_muted}; background: transparent;")
            v = QLabel(val_txt, sc_card)
            v.setFont(self._f_hero if col == 0 else self._f_sub_val)
            v.setStyleSheet(f"color: {accent}; background: transparent;")
            sc_grid.addWidget(c, 0, col)
            sc_grid.addWidget(v, 1, col)
            sc_grid.setColumnStretch(col, 1)

        _score_col(0, "TOTAL SCORE", f"{result.total_score:,}", t.accent_terracotta)
        _score_col(1, "CPU SCORE", f"{result.cpu_score:,}", t.text_primary)
        _score_col(
            2,
            "GPU SCORE",
            f"{result.gpu_score:,}" if result.gpu_enabled and result.gpu_score > 0 else "Off",
            t.accent_sage if result.gpu_score > 0 else t.text_muted,
        )
        sc_card.body_layout.addLayout(sc_grid)
        lay.addWidget(sc_card)

        # Thermal & power telemetry summary
        details: List[str] = []
        if result.cpu_temp_avg_c is not None:
            details.append(f"CPU Temp: {result.cpu_temp_avg_c:.1f} °C avg / {result.cpu_temp_max_c:.1f} °C max")
        if result.cpu_power_avg_w is not None:
            details.append(f"CPU Power: {result.cpu_power_avg_w:.1f} W avg")
        if result.cpu_clock_avg_mhz is not None:
            stab = f"  (Stability: {result.clock_stability_pct:.1f}%)" if result.clock_stability_pct is not None else ""
            details.append(f"CPU Clock: {result.cpu_clock_avg_mhz:.0f} MHz avg{stab}")
        if result.hottest_core:
            details.append(f"Hottest Core: {result.hottest_core}")
        if result.gpu_enabled and result.gpu_avg_fps is not None:
            res_str = result.gpu_resolution or "720p"
            details.append(f"GPU Shader: {result.gpu_avg_fps:.1f} FPS avg ({res_str})")
        if result.gpu_temp_avg_c is not None:
            details.append(f"GPU Temp: {result.gpu_temp_avg_c:.1f} °C avg / {result.gpu_temp_max_c:.1f} °C max")
        if result.gpu_power_avg_w is not None:
            details.append(f"GPU Power: {result.gpu_power_avg_w:.1f} W avg")
        if saved_csv is not None:
            details.append(f"Auto-saved Recording: {saved_csv.name}")

        det_box = QTextEdit(dlg)
        det_box.setReadOnly(True)
        det_box.setFont(self._f_mono_sm)
        det_box.setStyleSheet(
            f"background-color: {t.bg_card}; color: {t.text_primary}; "
            f"border: 1px solid {t.border_warm}; border-radius: 12px; padding: 8px;"
        )
        det_box.setPlainText("\n".join(details) if details else "Stress test completed.")
        lay.addWidget(det_box, 1)

        # Editable Result Name
        name_row = QHBoxLayout()
        name_row.setSpacing(8)
        nl = QLabel("Save Name:", dlg)
        nl.setFont(self._f_xs_bold)
        nl.setStyleSheet(f"color: {t.text_secondary}; background: transparent;")
        name_row.addWidget(nl)

        ed_name = QLineEdit(result.name, dlg)
        ed_name.setFont(self._f_sm)
        name_row.addWidget(ed_name, 1)
        lay.addLayout(name_row)

        # Footer action buttons
        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)

        b_discard = CozyPillButton("Discard", theme=t, variant="ghost", font=self._f_xs, pad_x=10, pad_y=6, parent=dlg)
        b_discard.clicked.connect(dlg.reject)
        btn_row.addWidget(b_discard)

        if saved_csv is not None and saved_csv.is_file():
            b_cmp = CozyPillButton("Compare CSV", theme=t, variant="secondary", font=self._f_xs_bold, pad_x=12, pad_y=6, parent=dlg)
            b_cmp.clicked.connect(lambda: self._open_compare_dialog(initial_a=saved_csv))
            btn_row.addWidget(b_cmp)

        btn_row.addStretch(1)

        b_save = CozyPillButton("Save to Leaderboard", theme=t, variant="primary", font=self._f_sm_bold, pad_x=16, pad_y=6, parent=dlg)

        def _do_save() -> None:
            chosen_name = ed_name.text().strip()
            if chosen_name:
                result.name = chosen_name
            self._stress_store.add(result)
            self._refresh_stress_leaderboard()
            self._ed_stress_name.clear()
            dlg.accept()

        b_save.clicked.connect(_do_save)
        btn_row.addWidget(b_save)
        lay.addLayout(btn_row)

        self._active_stress_result_dlg = dlg
        dlg.show()

    def _refresh_stress_leaderboard(self) -> None:
        if not hasattr(self, "_lb_rows_lay"):
            return
        # Clear existing row widgets
        while self._lb_rows_lay.count():
            item = self._lb_rows_lay.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()

        t = self._theme
        flt = self._seg_lb_filter.value() or "all"
        ranked = self._stress_store.ranked(mode_filter=flt)

        if not ranked:
            empty = QLabel(
                "No stress test scores saved for this filter yet — run a test above to populate your leaderboard.",
                self._lb_rows_wrap,
            )
            empty.setFont(self._f_sm)
            empty.setWordWrap(True)
            empty.setStyleSheet(f"color: {t.text_muted}; background: transparent; padding: 14px 4px;")
            self._lb_rows_lay.addWidget(empty)
            return

        row_css = (
            f"background-color: {t.bg_recessed}; "
            f"border: 1px solid {t.border_warm}; "
            f"border-radius: 12px;"
        )

        for rank_idx, res in enumerate(ranked, start=1):
            row_frame = QFrame(self._lb_rows_wrap)
            row_frame.setStyleSheet(row_css)
            rl = QHBoxLayout(row_frame)
            rl.setContentsMargins(12, 9, 12, 9)
            rl.setSpacing(10)

            # Rank pill (#1 ochre, #2 sage, #3 terracotta, else muted)
            if rank_idx == 1:
                r_bg, r_fg = t.accent_ochre_soft, t.accent_ochre
            elif rank_idx == 2:
                r_bg, r_fg = t.accent_sage_soft, t.accent_sage
            elif rank_idx == 3:
                r_bg, r_fg = t.accent_terracotta_soft, t.accent_terracotta
            else:
                r_bg, r_fg = t.bg_card, t.text_muted

            rank_lbl = QLabel(f"#{rank_idx}", row_frame)
            rank_lbl.setFont(self._f_mono_sm)
            rank_lbl.setFixedWidth(34)
            rank_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            rank_lbl.setStyleSheet(f"background-color: {r_bg}; color: {r_fg}; border-radius: 9px; padding: 3px 4px; border: none;")
            rl.addWidget(rank_lbl)

            # Name + telemetry meta column
            info_col = QVBoxLayout()
            info_col.setSpacing(2)
            tag = "" if res.completed else "  (Stopped Early)"
            name_lbl = QLabel(f"{res.name}{tag}", row_frame)
            name_lbl.setFont(self._f_sm_bold)
            name_lbl.setStyleSheet(f"color: {t.text_primary}; background: transparent; border: none;")
            info_col.addWidget(name_lbl)

            meta_parts = [res.mode_label, f"{res.duration_actual_sec:.0f}s"]
            if res.cpu_temp_max_c is not None:
                meta_parts.append(f"CPU {res.cpu_temp_max_c:.0f}°C")
            if res.cpu_power_avg_w is not None:
                meta_parts.append(f"{res.cpu_power_avg_w:.0f}W")
            if res.clock_stability_pct is not None:
                meta_parts.append(f"Stab {res.clock_stability_pct:.0f}%")
            if res.gpu_enabled and res.gpu_temp_max_c is not None:
                meta_parts.append(f"GPU {res.gpu_temp_max_c:.0f}°C")
            meta_lbl = QLabel("  ·  ".join(meta_parts), row_frame)
            meta_lbl.setFont(self._f_xs)
            meta_lbl.setStyleSheet(f"color: {t.text_muted}; background: transparent; border: none;")
            info_col.addWidget(meta_lbl)
            rl.addLayout(info_col, 1)

            # Score column (tabular monospace)
            sc_col = QVBoxLayout()
            sc_col.setSpacing(1)
            tot_lbl = QLabel(f"{res.total_score:,} pts", row_frame)
            tot_lbl.setFont(self._f_sub_val)
            tot_lbl.setAlignment(Qt.AlignmentFlag.AlignRight)
            tot_lbl.setStyleSheet(f"color: {t.accent_terracotta if rank_idx == 1 else t.text_primary}; background: transparent; border: none;")
            sc_col.addWidget(tot_lbl)

            sub_sc = f"CPU {res.cpu_score:,}" + (f" · GPU {res.gpu_score:,}" if res.gpu_enabled else "")
            sub_sc_lbl = QLabel(sub_sc, row_frame)
            sub_sc_lbl.setFont(self._f_xs)
            sub_sc_lbl.setAlignment(Qt.AlignmentFlag.AlignRight)
            sub_sc_lbl.setStyleSheet(f"color: {t.text_secondary}; background: transparent; border: none;")
            sc_col.addWidget(sub_sc_lbl)
            rl.addLayout(sc_col)

            # Row actions: Rename, Compare CSV (if recorded), Delete
            b_ren = CozyPillButton("Rename", theme=t, variant="ghost", font=self._f_xs, pad_x=8, pad_y=4, parent=row_frame)
            b_ren.clicked.connect(lambda _c=False, r=res: self._rename_stress_result(r))
            rl.addWidget(b_ren)

            if res.recording_csv and Path(res.recording_csv).is_file():
                b_csv = CozyPillButton("Compare", theme=t, variant="ghost", font=self._f_xs, pad_x=8, pad_y=4, parent=row_frame)
                b_csv.clicked.connect(lambda _c=False, p=Path(res.recording_csv): self._open_compare_dialog(initial_a=p))
                rl.addWidget(b_csv)

            b_del = CozyPillButton("✕", theme=t, variant="ghost", font=self._f_xs, pad_x=7, pad_y=4, parent=row_frame)
            b_del.clicked.connect(lambda _c=False, rid=res.id: self._delete_stress_result(rid))
            rl.addWidget(b_del)

            self._lb_rows_lay.addWidget(row_frame)

    def _rename_stress_result(self, res: StressResult) -> None:
        new_name, ok = QInputDialog.getText(self.window, "Rename Stress Result", "New result name:", text=res.name)
        if ok and new_name.strip():
            self._stress_store.rename(res.id, new_name.strip())
            self._refresh_stress_leaderboard()

    def _delete_stress_result(self, result_id: str) -> None:
        self._stress_store.delete(result_id)
        self._refresh_stress_leaderboard()

    # ------------------------------------------------------------------
    # Page 2: Settings, Overlay & Filter/View Rules
    # ------------------------------------------------------------------

    def _build_settings_page(self) -> None:
        t = self._theme
        outer_lay = QVBoxLayout(self._page_settings)
        outer_lay.setContentsMargins(0, 0, 0, 0)
        outer_lay.setSpacing(0)

        scroll = QScrollArea(self._page_settings)
        scroll.setObjectName("SettingsScroll")
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        outer_lay.addWidget(scroll)

        body = QWidget(scroll)
        body.setObjectName("ScrollBody")
        body_lay = QVBoxLayout(body)
        body_lay.setContentsMargins(18, 14, 18, 16)
        body_lay.setSpacing(GAP_BENTO)
        scroll.setWidget(body)

        # Overlay metric definitions
        self._ov_item_defs = [
            ("show_fps", "Current FPS", "terracotta"),
            ("show_fps_avg", "Avg FPS", "terracotta"),
            ("show_fps_1pct", "1% Low FPS", "terracotta"),
            ("show_frame_time", "Frame Time", "terracotta"),
            ("show_cpu_load", "CPU Usage %", "ochre"),
            ("show_cpu_clock", "CPU Clock", "ochre"),
            ("show_cpu_temp", "CPU Temp", "ochre"),
            ("show_cpu_power", "CPU Power W", "ochre"),
            ("show_gpu_load", "GPU Usage %", "sage"),
            ("show_gpu_clock", "GPU Clock", "sage"),
            ("show_gpu_temp", "GPU Temp", "sage"),
            ("show_gpu_power", "GPU Power W", "sage"),
            ("show_ram", "RAM Usage", "clay"),
            ("show_spikes", "Lag Spikes", "clay"),
        ]
        self._ov_chips: dict[str, ToggleChip] = {}

        # --- Section 1: In-Game Overlay ---
        s1_card, s1_lay = self._make_section_card(
            body, "In-Game Overlay", "Optional always-on-top mini HUD with fixed DPI-aware sizing"
        )
        body_lay.addWidget(s1_card)

        self._sw_ov_enabled = self._add_switch_row(
            s1_card, s1_lay, "Show In-Game Overlay", "Floating corner or bar overlay over games", self._apply_overlay_live
        )
        self._sw_ov_rtss = self._add_switch_row(
            s1_card,
            s1_lay,
            "Full-Screen Mode (RTSS)",
            "Draws inside Exclusive Fullscreen games — starts RTSS only while enabled and stops it when off",
            self._apply_overlay_live,
            variant="sage",
        )
        self._rtss_status_lbl = QLabel("", s1_card)
        self._rtss_status_lbl.setFont(self._f_xs)
        self._rtss_status_lbl.setVisible(False)
        s1_lay.addWidget(self._rtss_status_lbl)
        self._seg_ov_layout = self._add_segmented_row(
            s1_card,
            s1_lay,
            "Layout",
            [("corner", "Compact Corner"), ("bar", "Micro Bar")],
            lambda _v: self._apply_overlay_live(),
        )
        self._sw_ov_click_through = self._add_switch_row(
            s1_card,
            s1_lay,
            "Click-Through Mode",
            "Pass mouse clicks straight into the game (turn off to drag)",
            self._apply_overlay_live,
        )

        # Background Opacity row + one-click No Background pill
        op_row = QHBoxLayout()
        op_row.setContentsMargins(0, 6, 0, 6)
        op_row.setSpacing(10)

        op_col = QVBoxLayout()
        op_col.setContentsMargins(0, 0, 0, 0)
        op_col.setSpacing(2)
        op_lbl = QLabel("Background Opacity", s1_card)
        op_lbl.setFont(self._f_sm)
        self._primary_labels.append(op_lbl)
        op_col.addWidget(op_lbl)

        op_hint = QLabel("Adjusts overlay backdrop only — metrics stay 100% sharp", s1_card)
        op_hint.setFont(self._f_xs)
        self._muted_labels.append(op_hint)
        op_col.addWidget(op_hint)
        op_row.addLayout(op_col, 1)

        self._op_slider = QSlider(Qt.Orientation.Horizontal, s1_card)
        self._op_slider.setRange(0, 100)
        self._op_slider.setSingleStep(2)
        self._op_slider.setFixedWidth(150)
        self._op_slider.valueChanged.connect(self._on_opacity_slide)
        op_row.addWidget(self._op_slider)

        self._op_val_lbl = QLabel("86%", s1_card)
        self._op_val_lbl.setFont(self._f_mono_sm)
        self._op_val_lbl.setFixedWidth(38)
        self._op_val_lbl.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self._secondary_labels.append(self._op_val_lbl)
        op_row.addWidget(self._op_val_lbl)

        self._btn_no_bg = CozyPillButton(
            "No Background", theme=t, variant="recessed", font=self._f_xs_bold, pad_x=11, pad_y=4, parent=s1_card
        )
        self._btn_no_bg.clicked.connect(self._toggle_overlay_background)
        self._pill_buttons.append(self._btn_no_bg)
        op_row.addWidget(self._btn_no_bg)
        s1_lay.addLayout(op_row)

        # Snap Position row
        snap_row = QHBoxLayout()
        snap_row.setContentsMargins(0, 6, 0, 4)
        snap_row.setSpacing(6)
        snap_lbl = QLabel("Snap Position", s1_card)
        snap_lbl.setFont(self._f_sm)
        self._primary_labels.append(snap_lbl)
        snap_row.addWidget(snap_lbl)
        snap_row.addStretch(1)
        for label, key in [("Top-Left", "top-left"), ("Top-Right", "top-right"), ("Bot-Left", "bottom-left"), ("Bot-Right", "bottom-right")]:
            btn = CozyPillButton(label, theme=t, variant="recessed", font=self._f_xs, pad_x=11, pad_y=4, parent=s1_card)
            btn.clicked.connect(lambda _chk=False, k=key: self._snap_overlay(k))
            self._pill_buttons.append(btn)
            snap_row.addWidget(btn)
        s1_lay.addLayout(snap_row)

        # Visible Metrics grid
        s1_lay.addSpacing(8)
        s1_lay.addWidget(self._make_divider(s1_card))
        s1_lay.addSpacing(10)

        vm_hdr = QHBoxLayout()
        vm_hdr.setContentsMargins(0, 0, 0, 8)
        vm_hdr.setSpacing(8)
        vm_title = QLabel("Visible Metrics", s1_card)
        vm_title.setFont(self._f_sm_bold)
        self._primary_labels.append(vm_title)
        vm_hdr.addWidget(vm_title)

        vm_sub = QLabel("Toggle items on/off — overlay resizes tightly to fit", s1_card)
        vm_sub.setFont(self._f_xs)
        self._muted_labels.append(vm_sub)
        vm_hdr.addWidget(vm_sub)
        vm_hdr.addStretch(1)
        s1_lay.addLayout(vm_hdr)

        chips_grid = QGridLayout()
        chips_grid.setContentsMargins(0, 0, 0, 0)
        chips_grid.setHorizontalSpacing(8)
        chips_grid.setVerticalSpacing(8)
        for idx, (field_key, label, role) in enumerate(self._ov_item_defs):
            r, col = divmod(idx, 4)
            acc, soft = self._accent_pair(role)
            chip = ToggleChip(label, checked=False, theme=t, accent=acc, accent_soft=soft, font=self._f_xs_bold, parent=s1_card)
            chip.toggled.connect(lambda _chk: self._apply_overlay_live())
            chips_grid.addWidget(chip, r, col)
            self._ov_chips[field_key] = chip
            self._chips.append((chip, role))
        s1_lay.addLayout(chips_grid)

        # --- Section 2: Mode & Data Sources ---
        s2_card, s2_lay = self._make_section_card(
            body, "Mode & Data Sources", "Built-in PresentMon and LibreHardwareMonitor run automatically"
        )
        body_lay.addWidget(s2_card)

        self._seg_run_mode = self._add_segmented_row(
            s2_card,
            s2_lay,
            "Run Mode",
            [("live", "Live Hardware"), ("demo", "Demo Simulation")],
            lambda _v: self._on_mode_changed_in_settings(),
        )
        self._sw_show_graph = self._add_switch_row(
            s2_card,
            s2_lay,
            "Show Live Telemetry Graph",
            "Display the 20s area chart on the Overview page",
            self._apply_graph_visibility,
            variant="sage",
        )
        self._seg_fps_source = self._add_segmented_row(
            s2_card,
            s2_lay,
            "FPS Capture",
            [("auto", "Auto"), ("presentmon", "PresentMon"), ("rtss", "RTSS"), ("none", "Off")],
        )
        self._seg_cpu_clock_mode = self._add_segmented_row(
            s2_card,
            s2_lay,
            "CPU Clock",
            [("max", "Highest Core"), ("avg", "All-Core Avg")],
        )
        self._ed_target_proc = self._add_input_row(
            s2_card, s2_lay, "Target Game (.exe)", hint="Optional — blank tracks active game"
        )

        # Hidden-state path values preserved from config
        self._pm_path_val: str = ""
        self._lhm_path_val: str = ""
        self._lhm_url_val: str = "http://localhost:8085/data.json"

        s2_lay.addSpacing(6)
        privacy_lbl = QLabel("🔒  Processed locally — telemetry and spike logs never leave your device", s2_card)
        privacy_lbl.setFont(self._f_xs)
        self._secondary_labels.append(privacy_lbl)
        s2_lay.addWidget(privacy_lbl)

        # --- Section 2b: Benchmark Recordings & Compare ---
        s_rec_card, s_rec_lay = self._make_section_card(
            body,
            "Benchmark Recordings",
            "Recorded CSV & JSON benchmark runs saved locally for side-by-side comparison",
        )
        body_lay.addWidget(s_rec_card)

        rec_dir_lbl = QLabel("Export Location", s_rec_card)
        rec_dir_lbl.setFont(self._f_xs_bold)
        self._secondary_labels.append(rec_dir_lbl)
        s_rec_lay.addWidget(rec_dir_lbl)

        self._rec_path_lbl = QLabel(str(self._recordings_dir()), s_rec_card)
        self._rec_path_lbl.setFont(self._f_mono_sm)
        self._rec_path_lbl.setWordWrap(True)
        self._rec_path_lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        s_rec_lay.addWidget(self._rec_path_lbl)

        s_rec_lay.addSpacing(6)
        rec_btn_row = QHBoxLayout()
        rec_btn_row.setContentsMargins(0, 0, 0, 0)
        rec_btn_row.setSpacing(10)

        self._btn_open_rec_dir = CozyPillButton(
            "Open Recordings Folder",
            theme=t,
            variant="secondary",
            font=self._f_sm_bold,
            pad_x=14,
            pad_y=7,
            parent=s_rec_card,
        )
        self._btn_open_rec_dir.clicked.connect(self._open_recordings_folder)
        self._pill_buttons.append(self._btn_open_rec_dir)
        rec_btn_row.addWidget(self._btn_open_rec_dir)

        self._btn_compare_runs = CozyPillButton(
            "Compare Recordings",
            theme=t,
            variant="primary",
            font=self._f_sm_bold,
            pad_x=16,
            pad_y=7,
            parent=s_rec_card,
        )
        self._btn_compare_runs.clicked.connect(lambda: self._open_compare_dialog())
        self._pill_buttons.append(self._btn_compare_runs)
        rec_btn_row.addWidget(self._btn_compare_runs)
        rec_btn_row.addStretch(1)
        s_rec_lay.addLayout(rec_btn_row)

        # --- Section 3: Detection & Polling ---
        s3_card, s3_lay = self._make_section_card(
            body, "Detection & Polling", "Tune lag-spike sensitivity and polling intervals"
        )
        body_lay.addWidget(s3_card)

        self._sw_hw_alerts = self._add_switch_row(
            s3_card,
            s3_lay,
            "Hardware-Only Alerts",
            "Flag thermal throttling or RAM thrashing even when no game is open",
        )

        s3_lay.addSpacing(8)
        tgrid = QGridLayout()
        tgrid.setContentsMargins(0, 0, 0, 0)
        tgrid.setHorizontalSpacing(24)
        tgrid.setVerticalSpacing(6)

        left_fields = [
            ("fast_ms", "Fast Poll (ms)"),
            ("slow_ms", "Slow Poll (ms)"),
            ("buf_sec", "Buffer Window (s)"),
            ("cooldown", "Spike Cooldown (s)"),
            ("ft_mult", "Frame-Time Mult (×)"),
            ("ft_min", "Frame-Time Floor (ms)"),
        ]
        right_fields = [
            ("cpu_temp", "CPU Thermal (°C)"),
            ("cpu_drop", "CPU Clock Drop (%)"),
            ("gpu_temp", "GPU Thermal (°C)"),
            ("gpu_drop", "GPU Clock Drop (%)"),
            ("core_sat", "Single-Core Sat (%)"),
            ("ram_pct", "RAM High (%)"),
            ("page_reads", "Page Reads/sec"),
        ]
        self._num_edits: dict[str, QLineEdit] = {}
        for row_idx, (key, label) in enumerate(left_fields):
            self._num_edits[key] = self._add_compact_num_cell(s3_card, tgrid, row_idx, 0, label)
        for row_idx, (key, label) in enumerate(right_fields):
            self._num_edits[key] = self._add_compact_num_cell(s3_card, tgrid, row_idx, 2, label)
        tgrid.setColumnStretch(0, 1)
        tgrid.setColumnStretch(2, 1)
        s3_lay.addLayout(tgrid)

        # Action strip (Save & Apply + Reset Defaults + Toast)
        actions_lay = QHBoxLayout()
        actions_lay.setContentsMargins(0, 4, 0, 4)
        actions_lay.setSpacing(10)

        self._btn_save = CozyPillButton(
            "Save & Apply", theme=t, variant="primary", font=self._f_ui_bold, pad_x=20, pad_y=8, parent=body
        )
        self._btn_save.clicked.connect(self._apply_and_save_settings)
        self._pill_buttons.append(self._btn_save)
        actions_lay.addWidget(self._btn_save)

        self._btn_reset = CozyPillButton(
            "Reset Defaults", theme=t, variant="secondary", font=self._f_sm, pad_x=15, pad_y=8, parent=body
        )
        self._btn_reset.clicked.connect(self._reset_defaults)
        self._pill_buttons.append(self._btn_reset)
        actions_lay.addWidget(self._btn_reset)

        self._settings_toast = QLabel("", body)
        self._settings_toast.setFont(self._f_sm_bold)
        actions_lay.addWidget(self._settings_toast)
        actions_lay.addStretch(1)

        body_lay.addLayout(actions_lay)
        body_lay.addStretch(1)

    def _make_section_card(self, parent: QWidget, title: str, subtitle: str) -> Tuple[CozyCard, QVBoxLayout]:
        card = CozyCard(parent, theme=self._theme, radius=20, pad_x=20, pad_y=18)
        self._cards.append(card)
        lay = card.body_layout

        title_lbl = QLabel(title, card)
        title_lbl.setFont(self._f_section)
        self._primary_labels.append(title_lbl)
        lay.addWidget(title_lbl)

        sub_lbl = QLabel(subtitle, card)
        sub_lbl.setFont(self._f_xs)
        self._secondary_labels.append(sub_lbl)
        lay.addWidget(sub_lbl)

        lay.addSpacing(10)
        lay.addWidget(self._make_divider(card))
        lay.addSpacing(8)
        return card, lay

    def _add_switch_row(
        self,
        parent: QWidget,
        parent_lay: QVBoxLayout,
        title: str,
        subtitle: str,
        command: Optional[Callable[[], None]] = None,
        variant: str = "terracotta",
    ) -> ToggleSwitch:
        row = QHBoxLayout()
        row.setContentsMargins(0, 6, 0, 6)
        row.setSpacing(12)

        text_col = QVBoxLayout()
        text_col.setContentsMargins(0, 0, 0, 0)
        text_col.setSpacing(2)

        t_lbl = QLabel(title, parent)
        t_lbl.setFont(self._f_sm)
        self._primary_labels.append(t_lbl)
        text_col.addWidget(t_lbl)

        if subtitle:
            s_lbl = QLabel(subtitle, parent)
            s_lbl.setFont(self._f_xs)
            self._muted_labels.append(s_lbl)
            text_col.addWidget(s_lbl)

        row.addLayout(text_col, 1)

        sw = ToggleSwitch(checked=False, theme=self._theme, variant=variant, parent=parent)
        if command is not None:
            sw.toggled.connect(lambda _chk: command())
        self._switches.append(sw)
        row.addWidget(sw, 0, Qt.AlignmentFlag.AlignVCenter)

        parent_lay.addLayout(row)
        return sw

    def _add_segmented_row(
        self,
        parent: QWidget,
        parent_lay: QVBoxLayout,
        label: str,
        options: List[Tuple[str, str]],
        command: Optional[Callable[[str], None]] = None,
    ) -> SegmentedControl:
        row = QHBoxLayout()
        row.setContentsMargins(0, 6, 0, 6)
        row.setSpacing(12)

        lbl = QLabel(label, parent)
        lbl.setFont(self._f_sm)
        self._primary_labels.append(lbl)
        row.addWidget(lbl)
        row.addStretch(1)

        seg = SegmentedControl(
            options=options,
            theme=self._theme,
            font=self._f_xs_bold,
            accent_active=True,
            parent=parent,
        )
        if command is not None:
            seg.valueChanged.connect(command)
        self._segmented_controls.append(seg)
        row.addWidget(seg)
        parent_lay.addLayout(row)
        return seg

    def _add_input_row(
        self, parent: QWidget, parent_lay: QVBoxLayout, label: str, hint: str = ""
    ) -> QLineEdit:
        row = QHBoxLayout()
        row.setContentsMargins(0, 6, 0, 6)
        row.setSpacing(12)

        col = QVBoxLayout()
        col.setContentsMargins(0, 0, 0, 0)
        col.setSpacing(2)

        lbl = QLabel(label, parent)
        lbl.setFont(self._f_sm)
        self._primary_labels.append(lbl)
        col.addWidget(lbl)

        if hint:
            h_lbl = QLabel(hint, parent)
            h_lbl.setFont(self._f_xs)
            self._muted_labels.append(h_lbl)
            col.addWidget(h_lbl)

        row.addLayout(col, 1)

        ed = QLineEdit(parent)
        ed.setFont(self._f_mono_sm)
        ed.setFixedWidth(220)
        row.addWidget(ed, 0, Qt.AlignmentFlag.AlignVCenter)
        parent_lay.addLayout(row)
        return ed

    def _add_compact_num_cell(
        self, parent: QWidget, grid: QGridLayout, row: int, col: int, label: str
    ) -> QLineEdit:
        lbl = QLabel(label, parent)
        lbl.setFont(self._f_xs)
        self._secondary_labels.append(lbl)
        grid.addWidget(lbl, row, col)

        ed = QLineEdit(parent)
        ed.setFont(self._f_mono_sm)
        ed.setAlignment(Qt.AlignmentFlag.AlignRight)
        ed.setFixedWidth(74)
        grid.addWidget(ed, row, col + 1)
        return ed

    def _sync_settings_from_config(self) -> None:
        c = self.config
        self._seg_run_mode.setValue(c.ui.run_mode, emit=False)
        self._sw_show_graph.setCheckedSilent(c.ui.show_graph)
        self._apply_graph_visibility(save=False)
        self._seg_fps_source.setValue(c.sources.fps_source, emit=False)
        self._seg_cpu_clock_mode.setValue(c.sources.cpu_clock_mode, emit=False)
        self._ed_target_proc.setText(c.sources.target_process or "")
        self._pm_path_val = c.sources.presentmon_path or ""
        self._lhm_path_val = c.sources.lhm_dll_path or ""
        self._lhm_url_val = c.sources.lhm_http_url

        self._sw_ov_enabled.setCheckedSilent(c.overlay.enabled)
        self._sw_ov_rtss.setCheckedSilent(c.overlay.fullscreen_rtss)
        self._seg_ov_layout.setValue(c.overlay.layout, emit=False)
        pct = int(round(c.overlay.opacity * 100))
        self._op_slider.blockSignals(True)
        self._op_slider.setValue(max(0, min(100, pct)))
        self._op_slider.blockSignals(False)
        self._refresh_overlay_bg_controls()
        self._sw_ov_click_through.setCheckedSilent(c.overlay.click_through)
        for field_key, _, _ in self._ov_item_defs:
            self._ov_chips[field_key].setCheckedSilent(bool(getattr(c.overlay, field_key, False)))

        self._num_edits["fast_ms"].setText(str(c.polling.fast_interval_ms))
        self._num_edits["slow_ms"].setText(str(c.polling.slow_interval_ms))
        self._num_edits["buf_sec"].setText(str(c.polling.ring_buffer_seconds))
        self._sw_hw_alerts.setCheckedSilent(c.enable_hw_only_alerts)

        t = c.thresholds
        self._num_edits["ft_mult"].setText(str(t.frame_time_spike_multiplier))
        self._num_edits["ft_min"].setText(str(t.frame_time_abs_min_ms))
        self._num_edits["cpu_temp"].setText(str(t.cpu_thermal_temp_c))
        self._num_edits["cpu_drop"].setText(str(t.cpu_clock_drop_pct))
        self._num_edits["gpu_temp"].setText(str(t.gpu_thermal_temp_c))
        self._num_edits["gpu_drop"].setText(str(t.gpu_clock_drop_pct))
        self._num_edits["core_sat"].setText(str(t.cpu_single_core_pct))
        self._num_edits["ram_pct"].setText(str(t.ram_high_pct))
        self._num_edits["page_reads"].setText(str(t.page_reads_spike_per_sec))
        self._num_edits["cooldown"].setText(str(t.spike_cooldown_sec))

    # ------------------------------------------------------------------
    # Settings & Overlay Actions
    # ------------------------------------------------------------------

    def _refresh_overlay_bg_controls(self) -> None:
        show_bg = self.config.overlay.show_background
        pct = self._op_slider.value()
        if not show_bg:
            self._op_val_lbl.setText("Off")
            self._btn_no_bg.set_variant("primary", text="● Data Only")
        else:
            self._op_val_lbl.setText(f"{pct}%")
            self._btn_no_bg.set_variant("recessed", text="No Background")

    def _toggle_overlay_background(self) -> None:
        self.config.overlay.show_background = not self.config.overlay.show_background
        # If re-enabling background while slider was at 0%, restore a sensible translucent backdrop
        if self.config.overlay.show_background and self._op_slider.value() == 0:
            self._op_slider.blockSignals(True)
            self._op_slider.setValue(86)
            self._op_slider.blockSignals(False)
        self._refresh_overlay_bg_controls()
        self._apply_overlay_live()

    def _on_opacity_slide(self, val: int) -> None:
        if val > 0 and not self.config.overlay.show_background:
            self.config.overlay.show_background = True
        self._refresh_overlay_bg_controls()
        self._apply_overlay_live()

    def _sync_overlay_backend(self) -> None:
        """Keep native Qt overlay and on-demand RTSS Full-Screen OSD mutually exclusive."""
        ov = self.config.overlay
        if ov.enabled and ov.fullscreen_rtss:
            self.overlay.hide()
            self.rtss_osd.apply_config(ov, self.config.thresholds)
            if self._last_sample is not None:
                self.rtss_osd.update_sample(self._last_sample)
        else:
            self.rtss_osd.stop()
            self.overlay.apply_config(ov, self.config.thresholds)
        self._update_rtss_status_label()

    def _update_rtss_status_label(self) -> None:
        if not hasattr(self, "_rtss_status_lbl"):
            return
        ov = self.config.overlay
        if not (ov.enabled and ov.fullscreen_rtss):
            if ov.fullscreen_rtss and not ov.enabled:
                self._rtss_status_lbl.setText("○ Full-Screen Mode armed — enable Show In-Game Overlay to start RTSS")
                self._rtss_status_lbl.setStyleSheet(f"color: {self._theme.text_muted}; background: transparent;")
                self._rtss_status_lbl.setVisible(True)
            else:
                self._rtss_status_lbl.setVisible(False)
            return

        t = self._theme
        if self.rtss_osd.active:
            col = t.accent_sage
            prefix = "● "
        elif self.rtss_osd.status_is_warn:
            col = t.accent_ochre
            prefix = "▲ "
        else:
            col = t.text_muted
            prefix = "○ "
        self._rtss_status_lbl.setText(f"{prefix}{self.rtss_osd.status_text}")
        self._rtss_status_lbl.setStyleSheet(f"color: {col}; background: transparent;")
        self._rtss_status_lbl.setVisible(True)

    def _apply_overlay_live(self) -> None:
        self.config.overlay.enabled = self._sw_ov_enabled.isChecked()
        self.config.overlay.fullscreen_rtss = self._sw_ov_rtss.isChecked()
        self.config.overlay.layout = self._seg_ov_layout.value() or "corner"
        self.config.overlay.opacity = round(self._op_slider.value() / 100.0, 2)
        self.config.overlay.click_through = self._sw_ov_click_through.isChecked()
        for field_key, _, _ in self._ov_item_defs:
            setattr(self.config.overlay, field_key, self._ov_chips[field_key].isChecked())
        self._sync_overlay_backend()
        self._refresh_header_state()
        self.config.save(self.config_path)

    def _snap_overlay(self, corner: str) -> None:
        if not self.config.overlay.enabled:
            self._sw_ov_enabled.setCheckedSilent(True)
            self._apply_overlay_live()
        self.overlay.snap_to_corner(corner)
        self.config.save(self.config_path)

    def _on_overlay_moved(self, x: int, y: int) -> None:
        self.config.overlay.x = x
        self.config.overlay.y = y
        try:
            self.config.save(self.config_path)
        except Exception:
            pass

    def _toggle_overlay_button(self) -> None:
        self._sw_ov_enabled.setCheckedSilent(not self.config.overlay.enabled)
        self._apply_overlay_live()

    def _apply_graph_visibility(self, save: bool = True) -> None:
        show = self._sw_show_graph.isChecked()
        self.config.ui.show_graph = show
        self._chart_card.setVisible(show)
        if save:
            self.config.save(self.config_path)

    def _on_mode_changed_in_settings(self) -> None:
        self.config.ui.run_mode = self._seg_run_mode.value() or "live"
        self.config.ui.show_graph = self._sw_show_graph.isChecked()
        self._apply_graph_visibility(save=False)
        self._start_collector()
        self._refresh_header_state()
        self.config.save(self.config_path)

    def _toggle_pause(self) -> None:
        self._paused = not self._paused
        self._refresh_header_state()

    def _refresh_header_state(self) -> None:
        t = self._theme
        ov_on = self.config.overlay.enabled and (self.overlay.is_visible or self.config.overlay.fullscreen_rtss)
        if ov_on:
            lbl = "● Overlay (RTSS)" if self.config.overlay.fullscreen_rtss else "● Overlay"
            self._btn_overlay.set_variant("primary", text=lbl)
        else:
            self._btn_overlay.set_variant("secondary", text="Overlay")

        if self._paused:
            self._btn_pause.set_variant("ochre_soft", text="Resume")
        else:
            self._btn_pause.set_variant("secondary", text="Pause")

        self._btn_theme.set_variant("secondary", text="☀ Light" if t.is_dark else "☾ Dark")

        with self._record_lock:
            is_rec = self._recorder.recording
            rem = self._recorder.remaining_seconds() if is_rec else 0.0
        if is_rec:
            mins, secs = divmod(int(round(rem)), 60)
            self._btn_record.set_variant("primary", text=f"■ {mins:02d}:{secs:02d}")
        else:
            self._btn_record.set_variant("secondary", text="● Record")

        is_demo = self.config.ui.run_mode == "demo"
        dot_col = t.accent_ochre if (self._paused or is_demo) else t.accent_sage
        self._live_dot.setStyleSheet(f"color: {dot_col}; background: transparent;")
        self._mode_footer_lbl.setText("Demo Mode · Local" if is_demo else "Processed locally")

    def _apply_and_save_settings(self) -> None:
        try:
            fast_ms = max(100, min(2000, int(float(self._num_edits["fast_ms"].text()))))
            slow_ms = max(500, min(10000, int(float(self._num_edits["slow_ms"].text()))))
            buf_sec = max(10, min(60, int(float(self._num_edits["buf_sec"].text()))))

            th = DetectionThresholds(
                frame_time_spike_multiplier=max(1.2, float(self._num_edits["ft_mult"].text())),
                frame_time_abs_min_ms=max(10.0, float(self._num_edits["ft_min"].text())),
                spike_cooldown_sec=max(0.2, float(self._num_edits["cooldown"].text())),
                cpu_thermal_temp_c=float(self._num_edits["cpu_temp"].text()),
                cpu_clock_drop_pct=float(self._num_edits["cpu_drop"].text()),
                gpu_thermal_temp_c=float(self._num_edits["gpu_temp"].text()),
                gpu_clock_drop_pct=float(self._num_edits["gpu_drop"].text()),
                cpu_single_core_pct=float(self._num_edits["core_sat"].text()),
                ram_high_pct=float(self._num_edits["ram_pct"].text()),
                page_reads_spike_per_sec=float(self._num_edits["page_reads"].text()),
            )
        except ValueError:
            QMessageBox.critical(
                self.window,
                "Invalid Setting",
                "Please enter valid numeric values for polling and threshold fields.",
            )
            return

        self.config.ui.run_mode = self._seg_run_mode.value() or "live"
        self.config.ui.show_graph = self._sw_show_graph.isChecked()
        self._apply_graph_visibility(save=False)
        self.config.sources = ExternalSourcesConfig(
            presentmon_path=self._pm_path_val.strip() or None,
            lhm_dll_path=self._lhm_path_val.strip() or None,
            lhm_http_url=self._lhm_url_val.strip() or "http://localhost:8085/data.json",
            fps_source=self._seg_fps_source.value() or "auto",
            target_process=self._ed_target_proc.text().strip() or None,
            cpu_clock_mode=self._seg_cpu_clock_mode.value() or "max",
        )
        self.config.polling = PollingConfig(
            fast_interval_ms=fast_ms,
            slow_interval_ms=slow_ms,
            ring_buffer_seconds=buf_sec,
        )
        self.config.thresholds = th
        self.config.enable_hw_only_alerts = self._sw_hw_alerts.isChecked()
        self.config.overlay.enabled = self._sw_ov_enabled.isChecked()
        self.config.overlay.fullscreen_rtss = self._sw_ov_rtss.isChecked()
        self.config.overlay.layout = self._seg_ov_layout.value() or "corner"
        self.config.overlay.opacity = round(self._op_slider.value() / 100.0, 2)
        self.config.overlay.click_through = self._sw_ov_click_through.isChecked()
        for field_key, _, _ in self._ov_item_defs:
            setattr(self.config.overlay, field_key, self._ov_chips[field_key].isChecked())

        self.config.save(self.config_path)

        self._buffer = TelemetryRingBuffer(
            max_seconds=self.config.polling.ring_buffer_seconds,
            fast_interval_ms=self.config.polling.fast_interval_ms,
        )
        self._detector = LagSpikeDetector(
            thresholds=self.config.thresholds,
            enable_hw_only_alerts=self.config.enable_hw_only_alerts,
        )
        self._start_collector()
        self._sync_overlay_backend()
        self._refresh_header_state()

        self._settings_toast.setText("✓ Saved & applied")
        self._toast_timer.start(2800)

    def _reset_defaults(self) -> None:
        fresh = AppConfig()
        fresh.ui.window_x = self.config.ui.window_x
        fresh.ui.window_y = self.config.ui.window_y
        fresh.ui.theme = self.config.ui.theme
        fresh.overlay.x = self.config.overlay.x
        fresh.overlay.y = self.config.overlay.y
        self.config = fresh
        self._sync_settings_from_config()
        self._apply_and_save_settings()

    # ------------------------------------------------------------------
    # Collector Thread Lifecycle
    # ------------------------------------------------------------------

    def _start_collector(self) -> None:
        self._stop_collector()
        self._buffer.clear()
        self._detector.reset()
        self._history.clear()
        self._spike_timestamps.clear()

        demo_mode = self.config.ui.run_mode == "demo"
        self._collector = TelemetryCollectorManager(self.config, demo_mode=demo_mode)
        self._update_status_footer()

        self._stop_event.clear()
        self._worker = threading.Thread(target=self._poll_loop, name="TelemetryWorker", daemon=True)
        self._worker.start()

    def _stop_collector(self) -> None:
        self._stop_event.set()
        if self._worker and self._worker.is_alive():
            self._worker.join(timeout=1.0)
        self._worker = None
        if self._collector is not None:
            self._collector.close()
            self._collector = None

    def _poll_loop(self) -> None:
        while not self._stop_event.is_set():
            interval = max(0.1, self.config.polling.fast_interval_ms / 1000.0)
            if self._paused:
                self._stop_event.wait(0.15)
                continue

            t0 = time.monotonic()
            collector = self._collector
            if collector is None:
                break
            try:
                sample = collector.poll()
                self._buffer.append(sample)
                event = self._detector.analyze(self._buffer, sample)
                if event is not None:
                    self._logger.log(event)
                with self._record_lock:
                    if self._recorder.recording:
                        finished = self._recorder.record(sample, event)
                        if finished:
                            self._completed_summary = self._recorder.stop()
                try:
                    self._queue.put_nowait((sample, event))
                except queue.Full:
                    try:
                        self._queue.get_nowait()
                    except queue.Empty:
                        pass
                    self._queue.put_nowait((sample, event))
            except Exception:
                pass

            elapsed = time.monotonic() - t0
            self._stop_event.wait(max(0.02, interval - elapsed))

    # ------------------------------------------------------------------
    # Live UI Rendering Loop
    # ------------------------------------------------------------------

    def _drain_queue(self) -> None:
        latest_sample: Optional[TelemetrySample] = None
        new_events: List[SpikeEvent] = []

        while True:
            try:
                sample, event = self._queue.get_nowait()
                latest_sample = sample
                self._history.append(sample)
                if event is not None:
                    new_events.append(event)
                    self._spike_timestamps.append(event.timestamp)
            except queue.Empty:
                break

        if latest_sample is not None:
            self._last_sample = latest_sample
            self._render_kpis(latest_sample)
            if self.config.overlay.enabled and self.config.overlay.fullscreen_rtss:
                self.rtss_osd.update_sample(latest_sample)
            else:
                self.overlay.update_sample(latest_sample)
            if not self.window.isMinimized():
                if self._active_page == "overview":
                    if self.config.ui.show_graph:
                        self._render_graph()
                    self._update_status_footer()
                elif self._active_page == "full":
                    self._render_full_view(latest_sample)
                elif self._active_page == "settings":
                    self._update_rtss_status_label()

        for ev in new_events:
            self._handle_spike_event(ev)
            self.overlay.notify_spike(ev)
            self.rtss_osd.notify_spike(ev)

        # Update live Record countdown & show summary dialog when a timed recording finishes
        completed: Optional[RecordingSummary] = None
        with self._record_lock:
            is_rec = self._recorder.recording
            if self._completed_summary is not None:
                completed = self._completed_summary
                self._completed_summary = None
        if is_rec:
            self._refresh_header_state()
        if completed is not None and not self._stress_owns_recording:
            self._finalize_recording_summary(completed)

    def _set_lbl(self, widget: QLabel, text: str, fg: Optional[str] = None) -> None:
        key = id(widget)
        prev = self._label_cache.get(key)
        new_fg = fg if fg is not None else (prev[1] if prev else "")
        if prev == (text, new_fg):
            return
        self._label_cache[key] = (text, new_fg)
        widget.setText(text)
        if fg is not None:
            widget.setStyleSheet(f"color: {fg}; background: transparent;")

    def _set_pill(self, widget: QLabel, text: str, bg: str, fg: str) -> None:
        key = id(widget)
        if self._pill_cache.get(key) == (text, bg, fg):
            return
        self._pill_cache[key] = (text, bg, fg)
        widget.setText(text)
        widget.setStyleSheet(
            f"background-color: {bg}; color: {fg}; border-radius: 9px; padding: 2px 8px;"
        )

    def _thermal_pill(self, temp_c: Optional[float], warn: float, crit: float, missing_txt: str = "N/A") -> Tuple[str, str, str]:
        t = self._theme
        if temp_c is None:
            return (missing_txt, t.accent_ochre_soft if missing_txt == "Admin" else t.bg_recessed, t.accent_ochre if missing_txt == "Admin" else t.text_muted)
        if temp_c >= crit:
            return ("Hot", t.accent_clay_soft, t.accent_clay)
        if temp_c >= warn:
            return ("Warm", t.accent_ochre_soft, t.accent_ochre)
        return ("Cool", t.accent_sage_soft, t.accent_sage)

    def _render_kpis(self, s: TelemetrySample) -> None:
        t = self._theme
        if self._paused:
            self._set_lbl(self._proc_lbl, "Paused", t.accent_ochre)
        elif s.fps.process_name:
            self._set_lbl(self._proc_lbl, s.fps.process_name, t.text_secondary)
        elif self.config.ui.run_mode == "demo":
            self._set_lbl(self._proc_lbl, "Demo Simulation", t.accent_ochre)
        else:
            self._set_lbl(self._proc_lbl, "", t.text_muted)

        # 1. FPS Card (Hero: Current FPS | Pill: Frame Time | Sub: AVG & 1% LOW)
        fps_k = self._fps_kpi
        if s.fps.fps is not None:
            ft_disp = s.fps.max_frame_time_ms or s.fps.frame_time_ms or 0.0
            ft_spike = ft_disp >= self.config.thresholds.frame_time_abs_min_ms
            self._set_lbl(fps_k.hero_val, f"{s.fps.fps:.0f}", t.accent_clay if ft_spike else t.text_primary)
            self._set_lbl(fps_k.hero_unit, "fps", t.text_muted)
            self._set_pill(
                fps_k.pill,
                f"{ft_disp:.1f} ms",
                t.accent_clay_soft if ft_spike else t.accent_terracotta_soft,
                t.accent_clay if ft_spike else t.accent_terracotta,
            )
            avg_s = f"{s.fps.fps_avg:.0f}" if s.fps.fps_avg is not None else "--"
            low1_val = s.fps.fps_1pct_low
            low1_s = f"{low1_val:.0f}" if low1_val is not None else "--"
            low1_col = t.accent_ochre if (low1_val is not None and low1_val < 45.0) else t.text_primary
            self._set_lbl(fps_k.sub1_val, avg_s, t.text_primary)
            self._set_lbl(fps_k.sub2_val, low1_s, low1_col)
        else:
            self._set_lbl(fps_k.hero_val, "---", t.text_muted)
            self._set_lbl(fps_k.hero_unit, "fps", t.text_muted)
            pill_txt, pill_bg, pill_fg = "Idle", t.bg_recessed, t.text_muted
            if self._collector and self._collector.status.fps_detail:
                d = self._collector.status.fps_detail
                if "Administrator" in d or "access denied" in d.lower():
                    pill_txt, pill_bg, pill_fg = "Admin", t.accent_ochre_soft, t.accent_ochre
                elif "not found" in d.lower():
                    pill_txt = "No Src"
            self._set_pill(fps_k.pill, pill_txt, pill_bg, pill_fg)
            self._set_lbl(fps_k.sub1_val, "--", t.text_muted)
            self._set_lbl(fps_k.sub2_val, "--", t.text_muted)

        # 2. CPU Card (Hero: Temperature °C | Pill: Cool/Warm/Hot | Sub: USAGE & CLOCK)
        cpu_k = self._cpu_kpi
        cpu_crit = self.config.thresholds.cpu_thermal_temp_c
        if s.cpu_temp_c is not None:
            temp_col = _metric_color(s.cpu_temp_c, 78.0, cpu_crit, t)
            self._set_lbl(cpu_k.hero_val, f"{s.cpu_temp_c:.0f}", temp_col)
            self._set_lbl(cpu_k.hero_unit, "°C", t.text_muted)
            pt, pbg, pfg = self._thermal_pill(s.cpu_temp_c, 78.0, cpu_crit)
            self._set_pill(cpu_k.pill, pt, pbg, pfg)
        else:
            self._set_lbl(cpu_k.hero_val, "--", t.text_muted)
            self._set_lbl(cpu_k.hero_unit, "°C", t.text_muted)
            need_admin = bool(self._collector and "Administrator" in self._collector.status.lhm_detail)
            pt, pbg, pfg = self._thermal_pill(None, 78.0, cpu_crit, "Admin" if need_admin else "N/A")
            self._set_pill(cpu_k.pill, pt, pbg, pfg)

        cpu_load_col = t.accent_ochre if s.cpu_load_pct >= 90.0 else t.text_primary
        if s.cpu_power_w is not None:
            self._set_lbl(cpu_k.sub1_lbl, "LOAD · PWR", t.text_muted)
            self._set_lbl(cpu_k.sub1_val, f"{s.cpu_load_pct:.0f}% · {s.cpu_power_w:.0f}W", cpu_load_col)
        else:
            self._set_lbl(cpu_k.sub1_lbl, "USAGE", t.text_muted)
            self._set_lbl(cpu_k.sub1_val, f"{s.cpu_load_pct:.0f}%", cpu_load_col)
        clk_s = f"{s.cpu_clock_mhz / 1000.0:.2f} GHz" if s.cpu_clock_mhz else "-- GHz"
        self._set_lbl(cpu_k.sub2_val, clk_s, t.text_primary if s.cpu_clock_mhz else t.text_muted)

        # Show both Highest Core & All-Core Avg in caption when per-core clocks are available
        avg_core_mhz = (
            round(sum(s.cpu_per_core_clock_mhz) / len(s.cpu_per_core_clock_mhz), 1)
            if s.cpu_per_core_clock_mhz
            else None
        )
        if avg_core_mhz is not None and s.cpu_max_clock_mhz is not None:
            if self.config.sources.cpu_clock_mode == "avg":
                self._set_lbl(cpu_k.sub2_lbl, f"AVG · MAX {s.cpu_max_clock_mhz / 1000.0:.2f}", t.text_muted)
            else:
                self._set_lbl(cpu_k.sub2_lbl, f"MAX · AVG {avg_core_mhz / 1000.0:.2f}", t.text_muted)
            cpu_k.sub2_val.setToolTip(
                f"Highest core: {s.cpu_max_clock_mhz / 1000.0:.2f} GHz\n"
                f"All-core avg: {avg_core_mhz / 1000.0:.2f} GHz"
            )
        else:
            self._set_lbl(cpu_k.sub2_lbl, "CLOCK", t.text_muted)
            cpu_k.sub2_val.setToolTip("")

        # 3. GPU Card (Hero: Temperature °C | Pill: Cool/Warm/Hot | Sub: USAGE & CLOCK/POWER)
        gpu_k = self._gpu_kpi
        gpu_crit = self.config.thresholds.gpu_thermal_temp_c
        if s.gpu_temp_c is not None:
            gtemp_col = _metric_color(s.gpu_temp_c, 78.0, gpu_crit, t)
            self._set_lbl(gpu_k.hero_val, f"{s.gpu_temp_c:.0f}", gtemp_col)
            self._set_lbl(gpu_k.hero_unit, "°C", t.text_muted)
            pt, pbg, pfg = self._thermal_pill(s.gpu_temp_c, 78.0, gpu_crit)
            self._set_pill(gpu_k.pill, pt, pbg, pfg)
        else:
            self._set_lbl(gpu_k.hero_val, "--", t.text_muted)
            self._set_lbl(gpu_k.hero_unit, "°C", t.text_muted)
            self._set_pill(gpu_k.pill, "N/A", t.bg_recessed, t.text_muted)

        if s.gpu_load_pct is not None:
            if s.gpu_power_w is not None:
                self._set_lbl(gpu_k.sub1_lbl, "LOAD · PWR", t.text_muted)
                self._set_lbl(gpu_k.sub1_val, f"{s.gpu_load_pct:.0f}% · {s.gpu_power_w:.0f}W", t.text_primary)
            else:
                self._set_lbl(gpu_k.sub1_lbl, "USAGE", t.text_muted)
                self._set_lbl(gpu_k.sub1_val, f"{s.gpu_load_pct:.0f}%", t.text_primary)
            if s.gpu_clock_mhz is not None:
                self._set_lbl(gpu_k.sub2_lbl, "CLOCK", t.text_muted)
                self._set_lbl(gpu_k.sub2_val, f"{s.gpu_clock_mhz:.0f} MHz", t.text_primary)
            elif s.gpu_power_w is not None:
                self._set_lbl(gpu_k.sub2_lbl, "POWER", t.text_muted)
                self._set_lbl(gpu_k.sub2_val, f"{s.gpu_power_w:.0f} W", t.text_primary)
            else:
                self._set_lbl(gpu_k.sub2_val, "--", t.text_muted)
        else:
            self._set_lbl(gpu_k.sub1_lbl, "USAGE", t.text_muted)
            self._set_lbl(gpu_k.sub1_val, "--%", t.text_muted)
            self._set_lbl(gpu_k.sub2_val, "--", t.text_muted)

        # 4. Memory Card (Hero: RAM % | Pill: OK/High/Thrash | Sub: USED & PAGE/S)
        ram_k = self._ram_kpi
        ram_crit = self.config.thresholds.ram_high_pct
        pr_spike = s.page_reads_per_sec >= self.config.thresholds.page_reads_spike_per_sec
        ram_color = _metric_color(s.ram_used_pct, 82.0, ram_crit, t)
        self._set_lbl(ram_k.hero_val, f"{s.ram_used_pct:.0f}", ram_color)
        self._set_lbl(ram_k.hero_unit, "%", t.text_muted)
        if pr_spike or s.ram_used_pct >= ram_crit:
            self._set_pill(ram_k.pill, "Thrash" if pr_spike else "High", t.accent_clay_soft, t.accent_clay)
        elif s.ram_used_pct >= 82.0:
            self._set_pill(ram_k.pill, "High", t.accent_ochre_soft, t.accent_ochre)
        else:
            self._set_pill(ram_k.pill, "OK", t.accent_sage_soft, t.accent_sage)

        self._set_lbl(ram_k.sub1_val, f"{s.ram_used_gb:.1f}/{s.ram_total_gb:.0f}G", t.text_primary)
        self._set_lbl(
            ram_k.sub2_val,
            f"{s.page_reads_per_sec:.0f}/s",
            t.accent_clay if pr_spike else t.text_primary,
        )

    def _render_graph(self) -> None:
        self._chart_widget.set_data(
            self._history,
            self._spike_timestamps,
            self.config.thresholds.frame_time_abs_min_ms,
        )

    def _format_spike_row_html(self, event: SpikeEvent) -> str:
        t = self._theme
        ts = datetime.fromtimestamp(event.timestamp).strftime("%H:%M:%S")
        sev_col = (
            t.accent_clay
            if event.severity == Severity.CRITICAL
            else (t.accent_ochre if event.severity == Severity.WARNING else t.accent_terracotta)
        )
        ft_html = (
            f' <span style="color:{t.text_primary}; font-family:Consolas,monospace;">{event.frame_time_ms:.1f} ms</span>'
            if event.frame_time_ms is not None
            else ""
        )
        proc_txt = f" · {html.escape(event.process_name)}" if event.process_name else ""
        summary_html = html.escape(event.summary)
        cause_html = html.escape(event.cause.value)
        return (
            f'<div style="margin-bottom:6px; line-height:1.45;">'
            f'<span style="color:{t.text_muted}; font-family:Consolas,monospace;">{ts}</span>'
            f'&nbsp;&nbsp;<span style="color:{sev_col}; font-weight:600;">● {cause_html}</span>'
            f"{ft_html}"
            f'<span style="color:{t.text_secondary};">&nbsp;&nbsp;—&nbsp;&nbsp;{summary_html}{proc_txt}</span>'
            f"</div>"
        )

    def _rebuild_spike_log_html(self) -> None:
        if not self._recent_events:
            return
        rows = "".join(self._format_spike_row_html(ev) for ev in self._recent_events)
        self._log_text.setHtml(rows)

    def _handle_spike_event(self, event: SpikeEvent) -> None:
        self._spike_count += 1
        self._last_spike_severity = event.severity
        self._recent_events.appendleft(event)

        if self._spike_count == 1:
            self._spikes_stack.setCurrentIndex(1)

        self._update_spike_badge_style()
        self._rebuild_spike_log_html()
        self._log_text.moveCursor(QTextCursor.MoveOperation.Start)

    def _update_status_footer(self) -> None:
        if not self._collector:
            return
        t = self._theme
        st = self._collector.status

        def _set_dot(key: str, active: bool, label: str, warn: bool = False) -> None:
            dot = "●" if active else ("▲" if warn else "○")
            col = t.accent_sage if active else (t.accent_ochre if warn else t.text_muted)
            self._set_lbl(self._status_dots[key], f"{dot} {label}", col)

        fps_ok = st.fps_backend not in ("None", "Disabled", "PresentMon (Error)")
        fps_warn = st.fps_backend == "PresentMon (Error)"
        fps_lbl = "FPS: Admin needed" if (fps_warn and "Administrator" in st.fps_detail) else (
            f"FPS: {st.fps_backend}" if fps_ok else "FPS"
        )
        _set_dot("fps", fps_ok, fps_lbl, warn=fps_warn)
        _set_dot("gpu", st.gpu_backend != "None", f"GPU: {st.gpu_backend}" if st.gpu_backend != "None" else "GPU")
        _set_dot("pdh", st.pdh_active, "PDH")
        lhm_ok = st.lhm_backend != "None"
        lhm_warn = (not lhm_ok) and ("Administrator" in st.lhm_detail or "exited" in st.lhm_detail)
        lhm_lbl = (
            f"CPU Temp ({st.lhm_backend})"
            if lhm_ok
            else ("CPU Temp: Admin needed" if "Administrator" in st.lhm_detail else "CPU Temp")
        )
        _set_dot("lhm", lhm_ok, lhm_lbl, warn=lhm_warn)

    def _clear_log(self) -> None:
        self._spike_count = 0
        self._last_spike_severity = None
        self._recent_events.clear()
        self._logger.events.clear()
        self._update_spike_badge_style()
        self._log_text.clear()
        self._spikes_stack.setCurrentIndex(0)

    def _export_csv(self) -> None:
        if not self._logger.events:
            QMessageBox.information(self.window, "PerfMon", "No spike events recorded yet in this session.")
            return
        default_name = f"perfmon_spikes_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"
        chosen, _ = QFileDialog.getSaveFileName(
            self.window,
            "Export Spike Report CSV",
            default_name,
            "CSV files (*.csv);;All files (*.*)",
        )
        if chosen:
            SpikeLogger.export_csv(self._logger.events, Path(chosen))
            QMessageBox.information(self.window, "PerfMon", f"Exported {len(self._logger.events)} events to:\n{chosen}")

    def _open_logs_folder(self) -> None:
        log_dir = Path(self.config.log_dir).resolve()
        log_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.startfile(str(log_dir))  # type: ignore[attr-defined]
        except Exception:
            QMessageBox.information(self.window, "Logs Folder", str(log_dir))

    # ------------------------------------------------------------------
    # Benchmark Recording & Export
    # ------------------------------------------------------------------

    def _on_record_button_clicked(self) -> None:
        with self._record_lock:
            is_rec = self._recorder.recording
        if is_rec:
            with self._record_lock:
                summary = self._recorder.stop()
                self._completed_summary = None
            self._finalize_recording_summary(summary)
            return

        dlg = self._build_record_setup_dialog()
        dlg.exec()

    def start_recording(self, duration_seconds: float, label: str = "") -> None:
        """Start a timed benchmark recording (5s .. 3600s)."""
        with self._record_lock:
            self._completed_summary = None
            self._recorder.start(duration_seconds=duration_seconds, label=label)
        if self._paused:
            self._paused = False
        self._refresh_header_state()

    def stop_recording(self) -> Optional[RecordingSummary]:
        """Stop an active recording early and return its summary."""
        with self._record_lock:
            if not self._recorder.recording:
                return None
            summary = self._recorder.stop()
            self._completed_summary = None
        self._refresh_header_state()
        return summary

    def _recordings_dir(self) -> Path:
        return (Path(self.config.log_dir) / "recordings").resolve()

    def _open_recordings_folder(self) -> None:
        rec_dir = self._recordings_dir()
        rec_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.startfile(str(rec_dir))  # type: ignore[attr-defined]
        except Exception:
            QMessageBox.information(self.window, "Recordings Folder", str(rec_dir))

    def _auto_save_recording_csv(self, summary: RecordingSummary) -> Path:
        rec_dir = self._recordings_dir()
        rec_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.fromtimestamp(summary.started_at).strftime("%Y%m%d_%H%M%S")
        slug = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in (summary.label or "run")).strip("_") or "run"
        out_path = rec_dir / f"benchmark_{slug}_{stamp}.csv"
        return summary.export_csv(out_path)

    def _finalize_recording_summary(self, summary: RecordingSummary) -> None:
        self._last_record_summary = summary
        self._refresh_header_state()
        saved_path = self._auto_save_recording_csv(summary)
        self._show_recording_summary_dialog(summary, saved_path)

    def _build_record_setup_dialog(self) -> QDialog:
        t = self._theme
        dlg = QDialog(self.window)
        dlg.setWindowTitle("Record Benchmark")
        dlg.setModal(True)
        dlg.setFixedWidth(410)
        dlg.setStyleSheet(self._build_qss(t) + f"\nQDialog {{ background-color: {t.bg_canvas}; color: {t.text_primary}; }}")
        apply_modern_window_chrome(dlg, caption_hex=t.bg_canvas, border_hex=t.border_warm, rounded=True, dark_mode=t.is_dark)

        lay = QVBoxLayout(dlg)
        lay.setContentsMargins(20, 18, 20, 18)
        lay.setSpacing(12)

        title = QLabel("Record Benchmark Session", dlg)
        title.setFont(self._f_section)
        title.setStyleSheet(f"color: {t.text_primary}; background: transparent;")
        lay.addWidget(title)

        sub = QLabel("Track FPS, 1% lows, temps, clocks & spikes for 5s up to 60 min", dlg)
        sub.setFont(self._f_xs)
        sub.setStyleSheet(f"color: {t.text_muted}; background: transparent;")
        lay.addWidget(sub)

        # Config label
        lbl_hdr = QLabel("Configuration Label (optional)", dlg)
        lbl_hdr.setFont(self._f_xs_bold)
        lbl_hdr.setStyleSheet(f"color: {t.text_secondary}; background: transparent;")
        lay.addWidget(lbl_hdr)

        ed_label = QLineEdit(dlg)
        ed_label.setFont(self._f_sm)
        ed_label.setPlaceholderText("e.g. High Preset + DLSS Quality")
        lay.addWidget(ed_label)

        # Duration presets
        dur_hdr = QLabel("Duration", dlg)
        dur_hdr.setFont(self._f_xs_bold)
        dur_hdr.setStyleSheet(f"color: {t.text_secondary}; background: transparent;")
        lay.addWidget(dur_hdr)

        ed_dur = QLineEdit("60", dlg)
        ed_dur.setFont(self._f_mono_sm)
        ed_dur.setAlignment(Qt.AlignmentFlag.AlignRight)
        ed_dur.setFixedWidth(80)

        unit_seg = SegmentedControl(
            options=[("sec", "Seconds"), ("min", "Minutes")],
            initial="sec",
            theme=t,
            font=self._f_xs_bold,
            accent_active=True,
            parent=dlg,
        )

        presets_row = QHBoxLayout()
        presets_row.setSpacing(6)
        for p_lbl, p_val, p_unit in [("30s", "30", "sec"), ("60s", "60", "sec"), ("5m", "5", "min"), ("15m", "15", "min"), ("60m", "60", "min")]:
            btn = CozyPillButton(p_lbl, theme=t, variant="recessed", font=self._f_xs_bold, pad_x=10, pad_y=4, parent=dlg)
            btn.clicked.connect(lambda _c=False, v=p_val, u=p_unit: (ed_dur.setText(v), unit_seg.setValue(u)))
            presets_row.addWidget(btn)
        lay.addLayout(presets_row)

        custom_row = QHBoxLayout()
        custom_row.setSpacing(8)
        custom_lbl = QLabel("Custom:", dlg)
        custom_lbl.setFont(self._f_xs)
        custom_lbl.setStyleSheet(f"color: {t.text_muted}; background: transparent;")
        custom_row.addWidget(custom_lbl)
        custom_row.addWidget(ed_dur)
        custom_row.addWidget(unit_seg)
        custom_row.addStretch(1)
        lay.addLayout(custom_row)

        # Start / Cancel buttons
        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        btn_cancel = CozyPillButton("Cancel", theme=t, variant="secondary", font=self._f_sm, pad_x=14, pad_y=6, parent=dlg)
        btn_cancel.clicked.connect(dlg.reject)
        btn_start = CozyPillButton("Start Recording", theme=t, variant="primary", font=self._f_sm_bold, pad_x=16, pad_y=6, parent=dlg)

        def _on_start() -> None:
            try:
                raw_val = float(ed_dur.text().strip())
            except ValueError:
                QMessageBox.warning(dlg, "Invalid Duration", "Please enter a valid number for duration.")
                return
            secs = raw_val * 60.0 if unit_seg.value() == "min" else raw_val
            if secs < MIN_RECORD_SECONDS or secs > MAX_RECORD_SECONDS:
                QMessageBox.warning(
                    dlg,
                    "Duration Out of Range",
                    f"Duration must be between {MIN_RECORD_SECONDS} seconds and 60 minutes ({MAX_RECORD_SECONDS}s).",
                )
                return
            self.start_recording(duration_seconds=secs, label=ed_label.text())
            dlg.accept()

        btn_start.clicked.connect(_on_start)
        btn_row.addWidget(btn_cancel)
        btn_row.addWidget(btn_start)
        lay.addLayout(btn_row)
        return dlg

    def _show_recording_summary_dialog(self, summary: RecordingSummary, auto_saved_path: Path) -> None:
        t = self._theme
        dlg = QDialog(self.window)
        dlg.setWindowTitle("Benchmark Recording Summary")
        dlg.setModal(False)
        dlg.resize(540, 520)
        dlg.setStyleSheet(self._build_qss(t) + f"\nQDialog {{ background-color: {t.bg_canvas}; color: {t.text_primary}; }}")
        apply_modern_window_chrome(dlg, caption_hex=t.bg_canvas, border_hex=t.border_warm, rounded=True, dark_mode=t.is_dark)

        lay = QVBoxLayout(dlg)
        lay.setContentsMargins(20, 18, 20, 18)
        lay.setSpacing(10)

        hdr = QLabel(f"Recording Complete — {summary.label or 'Benchmark Run'}", dlg)
        hdr.setFont(self._f_section)
        hdr.setStyleSheet(f"color: {t.text_primary}; background: transparent;")
        lay.addWidget(hdr)

        saved_lbl = QLabel(f"Auto-saved CSV: {auto_saved_path}", dlg)
        saved_lbl.setFont(self._f_xs)
        saved_lbl.setWordWrap(True)
        saved_lbl.setStyleSheet(f"color: {t.accent_sage}; background: transparent;")
        lay.addWidget(saved_lbl)

        report_box = QTextEdit(dlg)
        report_box.setReadOnly(True)
        report_box.setFont(self._f_mono_sm)
        report_box.setStyleSheet(
            f"background-color: {t.bg_card}; color: {t.text_primary}; border: 1px solid {t.border_warm}; border-radius: 12px; padding: 10px;"
        )
        report_box.setPlainText(summary.format_report_text())
        lay.addWidget(report_box, 1)

        actions = QHBoxLayout()
        actions.setSpacing(8)
        stamp = datetime.fromtimestamp(summary.started_at).strftime("%Y%m%d_%H%M%S")

        def _export(kind: str) -> None:
            ext_map = {
                "csv": ("CSV files (*.csv)", f"benchmark_{stamp}.csv", summary.export_csv),
                "txt": ("Text files (*.txt)", f"benchmark_{stamp}.txt", summary.export_txt),
                "json": ("JSON files (*.json)", f"benchmark_{stamp}.json", summary.export_json),
            }
            flt, default_name, fn = ext_map[kind]
            chosen, _ = QFileDialog.getSaveFileName(dlg, f"Export {kind.upper()}", default_name, flt)
            if chosen:
                fn(Path(chosen))
                QMessageBox.information(dlg, "PerfMon", f"Exported to:\n{chosen}")

        for kind, lbl in [("csv", "Export CSV"), ("txt", "Export TXT"), ("json", "Export JSON")]:
            b = CozyPillButton(lbl, theme=t, variant="secondary", font=self._f_xs_bold, pad_x=11, pad_y=5, parent=dlg)
            b.clicked.connect(lambda _c=False, k=kind: _export(k))
            actions.addWidget(b)

        b_dir = CozyPillButton("Open Folder", theme=t, variant="ghost", font=self._f_xs, pad_x=10, pad_y=5, parent=dlg)
        b_dir.clicked.connect(lambda: os.startfile(str(auto_saved_path.parent)) if os.name == "nt" else None)
        actions.addWidget(b_dir)

        b_cmp = CozyPillButton("Compare Runs", theme=t, variant="secondary", font=self._f_xs_bold, pad_x=11, pad_y=5, parent=dlg)
        b_cmp.clicked.connect(lambda: self._open_compare_dialog(initial_a=auto_saved_path))
        actions.addWidget(b_cmp)
        actions.addStretch(1)

        b_close = CozyPillButton("Done", theme=t, variant="primary", font=self._f_xs_bold, pad_x=14, pad_y=5, parent=dlg)
        b_close.clicked.connect(dlg.accept)
        actions.addWidget(b_close)

        lay.addLayout(actions)
        dlg.show()

    def _open_compare_dialog(self, initial_a: Optional[Path] = None, initial_b: Optional[Path] = None) -> QDialog:
        dlg = self._build_compare_dialog(initial_a=initial_a, initial_b=initial_b)
        dlg.show()
        self._active_compare_dlg = dlg
        return dlg

    def _build_compare_dialog(
        self,
        initial_a: Optional[Path] = None,
        initial_b: Optional[Path] = None,
    ) -> QDialog:
        t = self._theme
        dlg = QDialog(self.window)
        dlg.setWindowTitle("Compare Benchmark Recordings")
        dlg.setModal(False)
        dlg.resize(720, 620)
        dlg.setStyleSheet(self._build_qss(t) + f"\nQDialog {{ background-color: {t.bg_canvas}; color: {t.text_primary}; }}")
        apply_modern_window_chrome(dlg, caption_hex=t.bg_canvas, border_hex=t.border_warm, rounded=True, dark_mode=t.is_dark)

        lay = QVBoxLayout(dlg)
        lay.setContentsMargins(20, 18, 20, 18)
        lay.setSpacing(12)

        hdr = QLabel("Compare Benchmark Recordings", dlg)
        hdr.setFont(self._f_section)
        hdr.setStyleSheet(f"color: {t.text_primary}; background: transparent;")
        lay.addWidget(hdr)

        sub = QLabel("Compare any two exported .csv or .json runs side by side (Target B vs Baseline A)", dlg)
        sub.setFont(self._f_xs)
        sub.setStyleSheet(f"color: {t.text_muted}; background: transparent;")
        lay.addWidget(sub)

        # Selector Bento Card
        sel_card = CozyCard(dlg, theme=t, radius=16, pad_x=16, pad_y=12)
        sel_lay = sel_card.body_layout
        sel_lay.setSpacing(8)

        cb_a = QComboBox(sel_card)
        cb_a.setFont(self._f_sm)
        cb_b = QComboBox(sel_card)
        cb_b.setFont(self._f_sm)

        def _make_picker_row(label_text: str, combo: QComboBox, on_browse: Callable[[], None]) -> QHBoxLayout:
            r = QHBoxLayout()
            r.setContentsMargins(0, 0, 0, 0)
            r.setSpacing(8)
            lbl = QLabel(label_text, sel_card)
            lbl.setFont(self._f_xs_bold)
            lbl.setFixedWidth(84)
            lbl.setStyleSheet(f"color: {t.text_secondary}; background: transparent;")
            r.addWidget(lbl)
            r.addWidget(combo, 1)
            btn = CozyPillButton("Browse…", theme=t, variant="recessed", font=self._f_xs_bold, pad_x=10, pad_y=5, parent=sel_card)
            btn.clicked.connect(on_browse)
            r.addWidget(btn)
            return r

        state: dict[str, object] = {
            "run_a": None,
            "run_b": None,
            "headline": "",
            "rows": [],
        }

        def _add_or_select_path(combo: QComboBox, path: Path) -> None:
            resolved = str(path.resolve())
            for i in range(combo.count()):
                if combo.itemData(i) == resolved:
                    combo.setCurrentIndex(i)
                    return
            combo.insertItem(0, f"{path.name}  ({path.parent.name})", resolved)
            combo.setCurrentIndex(0)

        def _browse_for(combo: QComboBox, title: str) -> None:
            start_dir = str(self._recordings_dir())
            chosen, _ = QFileDialog.getOpenFileName(
                dlg,
                title,
                start_dir,
                "PerfMon Recordings (*.csv *.json);;CSV files (*.csv);;JSON files (*.json)",
            )
            if chosen:
                _add_or_select_path(combo, Path(chosen))

        sel_lay.addLayout(_make_picker_row("Baseline (A)", cb_a, lambda: _browse_for(cb_a, "Select Baseline Recording (A)")))
        sel_lay.addLayout(_make_picker_row("Target (B)", cb_b, lambda: _browse_for(cb_b, "Select Target Recording (B)")))

        util_row = QHBoxLayout()
        util_row.setContentsMargins(0, 2, 0, 0)
        util_row.setSpacing(8)
        b_swap = CozyPillButton("Swap A ↔ B", theme=t, variant="ghost", font=self._f_xs, pad_x=10, pad_y=4, parent=sel_card)
        b_refresh = CozyPillButton("Refresh List", theme=t, variant="ghost", font=self._f_xs, pad_x=10, pad_y=4, parent=sel_card)
        b_folder = CozyPillButton("Open Folder", theme=t, variant="ghost", font=self._f_xs, pad_x=10, pad_y=4, parent=sel_card)
        b_folder.clicked.connect(self._open_recordings_folder)
        util_row.addWidget(b_swap)
        util_row.addWidget(b_refresh)
        util_row.addWidget(b_folder)
        util_row.addStretch(1)
        sel_lay.addLayout(util_row)
        lay.addWidget(sel_card)

        # Headline verdict banner
        headline_lbl = QLabel("Select two recordings above to compare performance.", dlg)
        headline_lbl.setFont(self._f_sm_bold)
        headline_lbl.setWordWrap(True)
        headline_lbl.setStyleSheet(
            f"background-color: {t.bg_recessed}; color: {t.text_primary}; "
            f"border: 1px solid {t.border_warm}; border-radius: 12px; padding: 10px 14px;"
        )
        lay.addWidget(headline_lbl)

        # Comparison table viewer (HTML with tabular monospace numbers)
        table_box = QTextEdit(dlg)
        table_box.setReadOnly(True)
        table_box.setFont(self._f_mono_sm)
        table_box.setStyleSheet(
            f"background-color: {t.bg_card}; color: {t.text_primary}; "
            f"border: 1px solid {t.border_warm}; border-radius: 14px; padding: 10px;"
        )
        lay.addWidget(table_box, 1)

        def _render_comparison() -> None:
            pa_raw = cb_a.currentData()
            pb_raw = cb_b.currentData()
            if not pa_raw or not pb_raw:
                state["run_a"] = None
                state["run_b"] = None
                state["rows"] = []
                headline_lbl.setText("Record at least two benchmark runs (or Browse for exported .csv/.json files) to compare.")
                table_box.setHtml(
                    f'<div style="color:{t.text_muted}; padding:18px; text-align:center;">'
                    f"No two recordings selected yet.</div>"
                )
                return

            try:
                run_a = load_recording_file(Path(str(pa_raw)))
                run_b = load_recording_file(Path(str(pb_raw)))
            except Exception as exc:
                state["run_a"] = None
                state["run_b"] = None
                state["rows"] = []
                headline_lbl.setText(f"Could not load recording: {exc}")
                table_box.setHtml(
                    f'<div style="color:{t.accent_clay}; padding:14px;">{html.escape(str(exc))}</div>'
                )
                return

            headline, rows = compare_recordings(run_a, run_b)
            state["run_a"] = run_a
            state["run_b"] = run_b
            state["headline"] = headline
            state["rows"] = rows
            headline_lbl.setText(headline)

            meta_html = (
                f'<div style="font-size:11px; color:{t.text_muted}; margin-bottom:10px; line-height:1.5;">'
                f'<b>Baseline (A):</b> {html.escape(run_a.display_name)} &nbsp;·&nbsp; '
                f'{html.escape(run_a.process_name)} &nbsp;·&nbsp; {html.escape(run_a.duration)}<br/>'
                f'<b>Target (B):</b> {html.escape(run_b.display_name)} &nbsp;·&nbsp; '
                f'{html.escape(run_b.process_name)} &nbsp;·&nbsp; {html.escape(run_b.duration)}'
                f"</div>"
            )

            tr_parts = [
                f'<tr style="border-bottom:1px solid {t.border_warm}; color:{t.text_secondary}; font-weight:600;">'
                f'<th align="left" style="padding:6px 8px;">Metric</th>'
                f'<th align="right" style="padding:6px 8px;">Baseline (A)</th>'
                f'<th align="right" style="padding:6px 8px;">Target (B)</th>'
                f'<th align="right" style="padding:6px 8px;">Delta</th>'
                f'<th align="right" style="padding:6px 8px;">Change</th>'
                f"</tr>"
            ]
            for r in rows:
                if r.verdict == "better":
                    col = t.accent_sage
                    badge = "▲ " if r.delta_str.startswith("+") else "▼ "
                elif r.verdict == "worse":
                    col = t.accent_clay
                    badge = "▲ " if r.delta_str.startswith("+") else "▼ "
                else:
                    col = t.text_muted
                    badge = ""
                tr_parts.append(
                    f'<tr style="border-bottom:1px solid {t.border_warm};">'
                    f'<td style="padding:6px 8px; color:{t.text_primary};">{html.escape(r.metric)}</td>'
                    f'<td align="right" style="padding:6px 8px; color:{t.text_secondary}; font-family:Consolas,monospace;">{html.escape(r.val_a)}</td>'
                    f'<td align="right" style="padding:6px 8px; color:{t.text_primary}; font-family:Consolas,monospace;">{html.escape(r.val_b)}</td>'
                    f'<td align="right" style="padding:6px 8px; color:{col}; font-weight:600; font-family:Consolas,monospace;">{badge}{html.escape(r.delta_str)}</td>'
                    f'<td align="right" style="padding:6px 8px; color:{col}; font-weight:600; font-family:Consolas,monospace;">{html.escape(r.pct_str)}</td>'
                    f"</tr>"
                )

            table_html = (
                meta_html
                + '<table width="100%" cellspacing="0" cellpadding="0" style="border-collapse:collapse; font-size:12px;">'
                + "".join(tr_parts)
                + "</table>"
            )
            table_box.setHtml(table_html)

        def _populate_lists(pick_a: Optional[Path] = None, pick_b: Optional[Path] = None) -> None:
            files = list_recording_files(self._recordings_dir())
            cb_a.blockSignals(True)
            cb_b.blockSignals(True)
            cb_a.clear()
            cb_b.clear()
            for p in files:
                cb_a.addItem(p.name, str(p.resolve()))
                cb_b.addItem(p.name, str(p.resolve()))

            if pick_a is not None and pick_a.exists():
                _add_or_select_path(cb_a, pick_a)
            elif len(files) >= 2:
                cb_a.setCurrentIndex(1)  # older run as Baseline A
            elif len(files) == 1:
                cb_a.setCurrentIndex(0)

            if pick_b is not None and pick_b.exists():
                _add_or_select_path(cb_b, pick_b)
            elif len(files) >= 1:
                # If A was explicitly pinned to files[0], select files[1] for B when available
                if pick_a is not None and len(files) >= 2 and str(pick_a.resolve()) == str(files[0].resolve()):
                    cb_b.setCurrentIndex(1)
                else:
                    cb_b.setCurrentIndex(0)  # newest run as Target B

            cb_a.blockSignals(False)
            cb_b.blockSignals(False)
            _render_comparison()

        def _swap_runs() -> None:
            da = cb_a.currentData()
            db = cb_b.currentData()
            if not da or not db:
                return
            cb_a.blockSignals(True)
            cb_b.blockSignals(True)
            _add_or_select_path(cb_a, Path(str(db)))
            _add_or_select_path(cb_b, Path(str(da)))
            cb_a.blockSignals(False)
            cb_b.blockSignals(False)
            _render_comparison()

        cb_a.currentIndexChanged.connect(lambda _i: _render_comparison())
        cb_b.currentIndexChanged.connect(lambda _i: _render_comparison())
        b_swap.clicked.connect(_swap_runs)
        b_refresh.clicked.connect(lambda: _populate_lists())

        # Footer action bar
        foot = QHBoxLayout()
        foot.setSpacing(8)
        b_export = CozyPillButton(
            "Export Comparison CSV", theme=t, variant="secondary", font=self._f_xs_bold, pad_x=12, pad_y=6, parent=dlg
        )

        def _do_export() -> None:
            run_a = state.get("run_a")
            run_b = state.get("run_b")
            rows = state.get("rows")
            headline = str(state.get("headline") or "")
            if not isinstance(run_a, LoadedRecording) or not isinstance(run_b, LoadedRecording) or not rows:
                QMessageBox.information(dlg, "PerfMon", "Select two valid recordings before exporting.")
                return
            default_path = self._recordings_dir() / f"compare_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"
            chosen, _ = QFileDialog.getSaveFileName(
                dlg,
                "Export Comparison CSV",
                str(default_path),
                "CSV files (*.csv);;All files (*.*)",
            )
            if chosen:
                export_comparison_csv(run_a, run_b, headline, rows, Path(chosen))  # type: ignore[arg-type]
                QMessageBox.information(dlg, "PerfMon", f"Comparison exported to:\n{chosen}")

        b_export.clicked.connect(_do_export)
        foot.addWidget(b_export)
        foot.addStretch(1)

        b_close = CozyPillButton("Close", theme=t, variant="primary", font=self._f_xs_bold, pad_x=16, pad_y=6, parent=dlg)
        b_close.clicked.connect(dlg.accept)
        foot.addWidget(b_close)
        lay.addLayout(foot)

        _populate_lists(pick_a=initial_a, pick_b=initial_b)
        return dlg

    def _cleanup_on_close(self) -> None:
        self._drain_timer.stop()
        if self._active_stress_runner is not None:
            try:
                self._active_stress_runner.stop_early()
                self._active_stress_runner.close()
            except Exception:
                pass
            self._active_stress_runner = None
        try:
            self.config.ui.window_width = max(700, self.window.width())
            self.config.ui.window_height = max(520, self.window.height())
            pos = self.window.pos()
            self.config.ui.window_x = pos.x()
            self.config.ui.window_y = pos.y()
        except Exception:
            pass
        self.overlay.hide()
        self.rtss_osd.stop()
        try:
            self.config.save(self.config_path)
        except Exception:
            pass
        self._stop_collector()

    def close(self) -> None:
        self._cleanup_on_close()
        self.window.close()

    def run(self) -> None:
        self.window.show()
        apply_modern_window_chrome(
            self.window,
            caption_hex=self._theme.bg_canvas,
            border_hex=self._theme.border_warm,
            rounded=True,
            dark_mode=self._theme.is_dark,
        )
        self._qt_app.exec()
