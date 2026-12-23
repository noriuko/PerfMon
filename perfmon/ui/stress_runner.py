"""Dedicated Stress Test Runner Window with OpenGL GPU Shader Workload & Live Telemetry.

Opens in its own window when a stress test starts so the user can watch live GPU
rendering (fixed 1280x720 FBO raymarching shader so window size never skews the score),
monitor live temps/wattage/clocks, and stop the test instantaneously at any time.
"""

from __future__ import annotations

import array
import ctypes
import time
from pathlib import Path
from typing import Callable, Optional, Tuple

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QCloseEvent, QOpenGLFunctions, QSurfaceFormat
from PySide6.QtOpenGL import QOpenGLBuffer, QOpenGLFramebufferObject, QOpenGLShader, QOpenGLShaderProgram
from PySide6.QtOpenGLWidgets import QOpenGLWidget
from PySide6.QtWidgets import (
    QDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QVBoxLayout,
    QWidget,
)

from ..core.recorder import RecordingSummary
from ..core.stress import (
    CPUStressEngine,
    StressResult,
    StressTestConfig,
    build_stress_result,
    compute_gpu_score,
    resolve_gpu_resolution,
)
from ..models import TelemetrySample
from .dpi import apply_modern_window_chrome
from .tokens import CozyTheme, LIGHT_THEME, make_qfont, resolve_ui_fonts
from .widgets import CozyCard, CozyPillButton

_QUAD_VERTS = array.array(
    "f",
    [
        -1.0, -1.0,
         1.0, -1.0,
        -1.0,  1.0,
         1.0,  1.0,
    ],
)

_VERT_SRC = """
#version 120
attribute vec2 aPos;
varying vec2 vUv;
void main() {
    vUv = aPos * 0.5 + 0.5;
    gl_Position = vec4(aPos, 0.0, 1.0);
}
"""

# Heavy deterministic 3D Mandelbulb raymarcher shaded in Cozy Atelier terracotta/ochre/sage tones.
# Designed to sustain ~99% GPU shader ALU utilization on both iGPUs and discrete GPUs.
_FRAG_STRESS_SRC = """
#version 120
varying vec2 vUv;
uniform float uTime;
uniform vec2 uResolution;

float deMandelbulb(vec3 p) {
    vec3 z = p;
    float dr = 1.0;
    float r = 0.0;
    float power = 8.0 + 0.35 * sin(uTime * 0.45);
    for (int i = 0; i < 8; i++) {
        r = length(z);
        if (r > 2.0) break;
        float theta = acos(clamp(z.z / max(r, 0.0001), -1.0, 1.0));
        float phi = atan(z.y, z.x);
        dr = pow(r, power - 1.0) * power * dr + 1.0;
        float zr = pow(r, power);
        theta *= power;
        phi *= power;
        z = zr * vec3(sin(theta) * cos(phi), sin(phi) * sin(theta), cos(theta));
        z += p;
    }
    return 0.5 * log(max(r, 0.0001)) * r / max(dr, 0.0001);
}

vec3 calcNormal(vec3 p) {
    vec2 e = vec2(0.0018, 0.0);
    return normalize(vec3(
        deMandelbulb(p + e.xyy) - deMandelbulb(p - e.xyy),
        deMandelbulb(p + e.yxy) - deMandelbulb(p - e.yxy),
        deMandelbulb(p + e.yyx) - deMandelbulb(p - e.yyx)
    ));
}

void main() {
    vec2 uv = (vUv * 2.0 - 1.0) * vec2(uResolution.x / uResolution.y, 1.0);
    float ang = uTime * 0.38;
    vec3 ro = vec3(2.45 * cos(ang), 0.55 * sin(uTime * 0.25), 2.45 * sin(ang));
    vec3 ta = vec3(0.0, 0.0, 0.0);
    vec3 ww = normalize(ta - ro);
    vec3 uu = normalize(cross(ww, vec3(0.0, 1.0, 0.0)));
    vec3 vv = cross(uu, ww);
    vec3 rd = normalize(uv.x * uu + uv.y * vv + 1.75 * ww);

    float t = 0.0;
    float hit = 0.0;
    float trap = 0.0;
    for (int i = 0; i < 64; i++) {
        vec3 pos = ro + rd * t;
        float d = deMandelbulb(pos);
        trap += exp(-d * 6.0);
        if (d < 0.0016) {
            hit = 1.0;
            break;
        }
        t += d * 0.85;
        if (t > 5.5) break;
    }

    // Cozy espresso dark backdrop with warm ambient glow
    vec3 bg = mix(vec3(0.11, 0.098, 0.09), vec3(0.18, 0.145, 0.125), vUv.y);
    vec3 col = bg + vec3(0.85, 0.47, 0.34) * (trap * 0.012);

    if (hit > 0.5) {
        vec3 pos = ro + rd * t;
        vec3 n = calcNormal(pos);
        vec3 l1 = normalize(vec3(0.8, 0.7, 0.5));
        vec3 l2 = normalize(vec3(-0.7, 0.4, -0.6));
        float diff1 = max(dot(n, l1), 0.0);
        float diff2 = max(dot(n, l2), 0.0);
        float rim = pow(clamp(1.0 + dot(n, rd), 0.0, 1.0), 3.0);
        vec3 terracotta = vec3(0.851, 0.467, 0.341);
        vec3 sage = vec3(0.486, 0.604, 0.510);
        vec3 ochre = vec3(0.831, 0.639, 0.349);
        col = vec3(0.16, 0.14, 0.13)
            + terracotta * diff1 * 0.85
            + sage * diff2 * 0.55
            + ochre * rim * 0.65;
    }
    gl_FragColor = vec4(pow(clamp(col, 0.0, 1.0), vec3(0.92)), 1.0);
}
"""

_FRAG_BLIT_SRC = """
#version 120
varying vec2 vUv;
uniform sampler2D uTex;
void main() {
    gl_FragColor = texture2D(uTex, vUv);
}
"""


_VERT_CORE_SRC = _VERT_SRC.replace("#version 120", "#version 150").replace("attribute ", "in ").replace("varying ", "out ")
_FRAG_STRESS_CORE_SRC = (
    _FRAG_STRESS_SRC.replace("#version 120", "#version 150")
    .replace("varying ", "in ")
    .replace("void main() {", "out vec4 fragColor;\nvoid main() {")
    .replace("gl_FragColor =", "fragColor =")
)
_FRAG_BLIT_CORE_SRC = (
    _FRAG_BLIT_SRC.replace("#version 120", "#version 150")
    .replace("varying ", "in ")
    .replace("texture2D(", "texture(")
    .replace("void main() {", "out vec4 fragColor;\nvoid main() {")
    .replace("gl_FragColor =", "fragColor =")
)


class GPUStressGLWidget(QOpenGLWidget):
    """Fixed-resolution (720p / 1080p / 1440p) OpenGL fragment-shader GPU stress widget."""

    def __init__(self, resolution: str = "1080p", parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        fmt = QSurfaceFormat()
        fmt.setSwapInterval(0)  # Disable VSync so FPS scales freely with GPU throughput
        self.setFormat(fmt)

        self.res_key, self.fbo_width, self.fbo_height = resolve_gpu_resolution(resolution)
        self.frame_count: int = 0
        self.gl_ready: bool = False
        self.gl_error: Optional[str] = None
        self._running: bool = False
        self._started_mono: float = time.monotonic()
        self._first_frame_mono: Optional[float] = None
        self._active_render_sec: float = 0.0
        self._last_frame_mono: Optional[float] = None

        self._fbo: Optional[QOpenGLFramebufferObject] = None
        self._vbo: Optional[QOpenGLBuffer] = None
        self._stress_prog: Optional[QOpenGLShaderProgram] = None
        self._blit_prog: Optional[QOpenGLShaderProgram] = None
        self._gl: Optional[QOpenGLFunctions] = None
        self._u_time_loc: int = -1
        self._u_res_loc: int = -1
        self._u_tex_loc: int = -1
        self._a_pos_stress: int = -1
        self._a_pos_blit: int = -1

        self._loop_timer = QTimer(self)
        self._loop_timer.setInterval(0)
        self._loop_timer.timeout.connect(self._tick_frame)

    def start_workload(self) -> None:
        self.frame_count = 0
        self._started_mono = time.monotonic()
        self._first_frame_mono = None
        self._active_render_sec = 0.0
        self._last_frame_mono = None
        self._running = True
        self._loop_timer.start()

    def active_elapsed_sec(self, fallback_elapsed: float) -> float:
        """Elapsed rendering time excluding lazy shader compilation and minimized idle gaps."""
        if self._active_render_sec > 0.05:
            return self._active_render_sec
        if self._first_frame_mono is not None:
            return max(0.05, time.monotonic() - self._first_frame_mono)
        return max(0.05, fallback_elapsed)

    def stop_workload(self) -> None:
        self._running = False
        self._loop_timer.stop()

    def _tick_frame(self) -> None:
        parent_win = self.window()
        visible_active = (
            self._running
            and self.isVisible()
            and not (parent_win is not None and parent_win.isMinimized())
        )
        if visible_active:
            if self._loop_timer.interval() != 0:
                self._loop_timer.setInterval(0)
            self.update()
        else:
            # Don't count minimized pause time against GPU FPS or busy-spin the Qt thread
            self._last_frame_mono = None
            if self._running and self._loop_timer.interval() != 200:
                self._loop_timer.setInterval(200)

    def initializeGL(self) -> None:
        try:
            ctx = self.context()
            if ctx is None:
                self.gl_error = "OpenGL context unavailable"
                return
            gl = QOpenGLFunctions(ctx)
            gl.initializeOpenGLFunctions()
            self._gl = gl

            stress = QOpenGLShaderProgram(self)
            vert_src, frag_src, blit_src = _VERT_SRC, _FRAG_STRESS_SRC, _FRAG_BLIT_SRC
            if not (
                stress.addShaderFromSourceCode(QOpenGLShader.ShaderTypeBit.Vertex, vert_src)
                and stress.addShaderFromSourceCode(QOpenGLShader.ShaderTypeBit.Fragment, frag_src)
                and stress.link()
            ):
                # Fallback to GLSL 1.50 core profile on strict drivers
                stress = QOpenGLShaderProgram(self)
                vert_src, frag_src, blit_src = _VERT_CORE_SRC, _FRAG_STRESS_CORE_SRC, _FRAG_BLIT_CORE_SRC
                if not stress.addShaderFromSourceCode(QOpenGLShader.ShaderTypeBit.Vertex, vert_src):
                    self.gl_error = f"Vertex shader error: {stress.log()}"
                    return
                if not stress.addShaderFromSourceCode(QOpenGLShader.ShaderTypeBit.Fragment, frag_src):
                    self.gl_error = f"Stress fragment shader error: {stress.log()}"
                    return
                if not stress.link():
                    self.gl_error = f"Stress shader link error: {stress.log()}"
                    return
            self._stress_prog = stress

            blit = QOpenGLShaderProgram(self)
            if not blit.addShaderFromSourceCode(QOpenGLShader.ShaderTypeBit.Vertex, vert_src):
                self.gl_error = f"Blit vertex error: {blit.log()}"
                return
            if not blit.addShaderFromSourceCode(QOpenGLShader.ShaderTypeBit.Fragment, blit_src):
                self.gl_error = f"Blit fragment error: {blit.log()}"
                return
            if not blit.link():
                self.gl_error = f"Blit shader link error: {blit.log()}"
                return
            self._blit_prog = blit

            self._fbo = QOpenGLFramebufferObject(self.fbo_width, self.fbo_height)
            if not self._fbo.isValid():
                self.gl_error = f"Failed to allocate {self.fbo_width}x{self.fbo_height} OpenGL FBO"
                return

            vbo = QOpenGLBuffer(QOpenGLBuffer.Type.VertexBuffer)
            if not vbo.create():
                self.gl_error = "Failed to create OpenGL vertex buffer"
                return
            vbo.bind()
            raw_verts = _QUAD_VERTS.tobytes()
            vbo.allocate(raw_verts, len(raw_verts))
            vbo.release()
            self._vbo = vbo

            self._u_time_loc = stress.uniformLocation("uTime")
            self._u_res_loc = stress.uniformLocation("uResolution")
            self._a_pos_stress = stress.attributeLocation("aPos")
            self._u_tex_loc = blit.uniformLocation("uTex")
            self._a_pos_blit = blit.attributeLocation("aPos")

            self.gl_ready = True
        except Exception as exc:
            self.gl_error = str(exc)
            self.gl_ready = False

    def paintGL(self) -> None:
        if (
            not self.gl_ready
            or self._gl is None
            or self._fbo is None
            or self._vbo is None
            or self._stress_prog is None
            or self._blit_prog is None
        ):
            return
        gl = self._gl
        try:
            elapsed = time.monotonic() - self._started_mono

            # Pass 1: Render heavy raymarch shader into fixed-resolution offscreen FBO
            self._fbo.bind()
            gl.glViewport(0, 0, self.fbo_width, self.fbo_height)
            self._stress_prog.bind()
            self._vbo.bind()
            if self._u_time_loc >= 0:
                gl.glUniform1f(self._u_time_loc, float(elapsed))
            if self._u_res_loc >= 0:
                gl.glUniform2f(self._u_res_loc, float(self.fbo_width), float(self.fbo_height))
            if self._a_pos_stress >= 0:
                self._stress_prog.enableAttributeArray(self._a_pos_stress)
                self._stress_prog.setAttributeBuffer(self._a_pos_stress, 0x1406, 0, 2, 0)  # GL_FLOAT
                gl.glDrawArrays(0x0005, 0, 4)  # GL_TRIANGLE_STRIP
                self._stress_prog.disableAttributeArray(self._a_pos_stress)
            self._vbo.release()
            self._stress_prog.release()
            self._fbo.release()

            # Rebind QOpenGLWidget's own framebuffer (not FBO 0) so every frame updates live on screen
            gl.glBindFramebuffer(0x8D40, self.defaultFramebufferObject())  # GL_FRAMEBUFFER

            # Pass 2: Blit FBO texture to visible widget
            dpr = self.devicePixelRatioF()
            vw = max(1, int(round(self.width() * dpr)))
            vh = max(1, int(round(self.height() * dpr)))
            gl.glViewport(0, 0, vw, vh)
            self._blit_prog.bind()
            self._vbo.bind()
            gl.glActiveTexture(0x84C0)  # GL_TEXTURE0
            gl.glBindTexture(0x0DE1, self._fbo.texture())  # GL_TEXTURE_2D
            if self._u_tex_loc >= 0:
                gl.glUniform1i(self._u_tex_loc, 0)
            if self._a_pos_blit >= 0:
                self._blit_prog.enableAttributeArray(self._a_pos_blit)
                self._blit_prog.setAttributeBuffer(self._a_pos_blit, 0x1406, 0, 2, 0)
                gl.glDrawArrays(0x0005, 0, 4)
                self._blit_prog.disableAttributeArray(self._a_pos_blit)
            self._vbo.release()
            gl.glBindTexture(0x0DE1, 0)
            self._blit_prog.release()

            # Flush every frame for pipeline overlap; sync periodically so GPU frame count stays honest
            if self._running:
                if self.frame_count == 0 or (self.frame_count % 8) == 0:
                    gl.glFinish()
                else:
                    gl.glFlush()
                now_f = time.monotonic()
                if self._first_frame_mono is None:
                    self._first_frame_mono = now_f
                if self._last_frame_mono is not None:
                    self._active_render_sec += max(0.0, now_f - self._last_frame_mono)
                self._last_frame_mono = now_f
                self.frame_count += 1
        except Exception as exc:
            self.gl_error = str(exc)
            self.gl_ready = False

    def flush_and_sync(self) -> None:
        """Drain queued GPU frames before capturing final stress-test frame count."""
        if self._gl is not None and self.gl_ready:
            try:
                self.makeCurrent()
                self._gl.glFinish()
                self.doneCurrent()
            except Exception:
                pass

    def cleanup_gl(self) -> None:
        self.stop_workload()
        try:
            self.makeCurrent()
            if self._vbo is not None:
                self._vbo.destroy()
                self._vbo = None
            self._fbo = None
            self._stress_prog = None
            self._blit_prog = None
            self.doneCurrent()
        except Exception:
            pass


class StressRunnerWindow(QDialog):
    """Dedicated top-level window that executes a timed CPU (+ optional GPU) stress test."""

    def __init__(
        self,
        cfg: StressTestConfig,
        theme: CozyTheme = LIGHT_THEME,
        get_latest_sample: Optional[Callable[[], Optional[TelemetrySample]]] = None,
        on_start_recording: Optional[Callable[[StressTestConfig], None]] = None,
        on_stop_recording: Optional[Callable[[], Tuple[Optional[RecordingSummary], Optional[Path]]]] = None,
        on_finished: Optional[Callable[[StressResult, Optional[RecordingSummary], Optional[Path]], None]] = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.cfg = cfg
        self._theme = theme
        self._get_latest_sample = get_latest_sample
        self._on_start_recording = on_start_recording
        self._on_stop_recording = on_stop_recording
        self._on_finished = on_finished

        self._cpu_engine = CPUStressEngine(single_core=cfg.single_core)
        self._gl_widget: Optional[GPUStressGLWidget] = None
        self._started_mono: float = 0.0
        self._running: bool = False
        self._finalized: bool = False
        self._aborted_reason: Optional[str] = None
        self._thermal_hot_streak: int = 0
        self.result: Optional[StressResult] = None

        f_disp, f_sans, f_mono = resolve_ui_fonts()

        self._f_title = make_qfont(f_disp, 15, bold=True)
        self._f_sm = make_qfont(f_sans, 12)
        self._f_sm_bold = make_qfont(f_sans, 12, semibold=True)
        self._f_xs = make_qfont(f_sans, 11)
        self._f_micro = make_qfont(f_sans, 9, bold=True)
        self._f_mono_lg = make_qfont(f_mono, 18, bold=True, tabular=True)
        self._f_mono_md = make_qfont(f_mono, 13, bold=True, tabular=True)
        self._f_mono_sm = make_qfont(f_mono, 11, tabular=True)

        self.setWindowTitle(f"PerfMon Stress Test — {cfg.name or cfg.mode_label}")
        self.setModal(False)
        self.resize(740, 560 if cfg.enable_gpu else 390)
        self.setMinimumSize(640, 360)

        self._build_ui()

        self._ui_timer = QTimer(self)
        self._ui_timer.setInterval(250)
        self._ui_timer.timeout.connect(self._on_ui_tick)

    def _build_ui(self) -> None:
        t = self._theme
        self.setStyleSheet(
            f"QDialog {{ background-color: {t.bg_canvas}; color: {t.text_primary}; }}"
            f"QProgressBar {{ background-color: {t.bg_track_off}; border: none; border-radius: 6px; height: 12px; }}"
            f"QProgressBar::chunk {{ background-color: {t.accent_sage}; border-radius: 6px; }}"
        )
        apply_modern_window_chrome(
            self,
            caption_hex=t.bg_canvas,
            border_hex=t.border_warm,
            rounded=True,
            dark_mode=t.is_dark,
        )

        root = QVBoxLayout(self)
        root.setContentsMargins(20, 16, 20, 18)
        root.setSpacing(12)

        # Header row: Title + Mode Badge + Countdown + Stop Button
        hdr = QHBoxLayout()
        hdr.setSpacing(10)

        title_col = QVBoxLayout()
        title_col.setSpacing(2)
        run_title = self.cfg.name.strip() or f"{self.cfg.mode_label} Stress Test"
        self._title_lbl = QLabel(run_title, self)
        self._title_lbl.setFont(self._f_title)
        self._title_lbl.setStyleSheet(f"color: {t.text_primary}; background: transparent;")
        title_col.addWidget(self._title_lbl)

        self._sub_lbl = QLabel(
            f"{self.cfg.mode_label}  ·  {self._cpu_engine.thread_count} CPU thread"
            f"{'s' if self._cpu_engine.thread_count != 1 else ''}  ·  Auto-recording telemetry",
            self,
        )
        self._sub_lbl.setFont(self._f_xs)
        self._sub_lbl.setStyleSheet(f"color: {t.text_muted}; background: transparent;")
        title_col.addWidget(self._sub_lbl)
        hdr.addLayout(title_col, 1)

        self._timer_lbl = QLabel(self._fmt_mmss(self.cfg.duration_sec), self)
        self._timer_lbl.setFont(self._f_mono_lg)
        self._timer_lbl.setStyleSheet(f"color: {t.accent_terracotta}; background: transparent;")
        hdr.addWidget(self._timer_lbl)

        self._btn_stop = CozyPillButton(
            "■ Stop Test",
            theme=t,
            variant="clay",
            font=self._f_sm_bold,
            pad_x=16,
            pad_y=7,
            parent=self,
        )
        self._btn_stop.clicked.connect(self.stop_early)
        hdr.addWidget(self._btn_stop)
        root.addLayout(hdr)

        # Sage progress bar
        self._progress = QProgressBar(self)
        self._progress.setRange(0, max(1, int(self.cfg.duration_sec * 10)))
        self._progress.setValue(0)
        self._progress.setTextVisible(False)
        root.addWidget(self._progress)

        # Center viewport: OpenGL GPU Shader or CPU-Only Live Monitor Card
        viewport_card = CozyCard(self, theme=t, radius=16, pad_x=12, pad_y=12)
        vp_lay = viewport_card.body_layout

        if self.cfg.enable_gpu:
            self._gl_widget = GPUStressGLWidget(resolution=self.cfg.gpu_resolution, parent=viewport_card)
            self._gl_widget.setMinimumHeight(250)
            vp_lay.addWidget(self._gl_widget, 1)

            self._gl_status_lbl = QLabel(
                f"Rendering 3D Mandelbulb raymarcher at fixed {self._gl_widget.fbo_width}×{self._gl_widget.fbo_height} "
                f"({self._gl_widget.res_key}) FBO (VSync off)",
                viewport_card,
            )
            self._gl_status_lbl.setFont(self._f_xs)
            self._gl_status_lbl.setStyleSheet(f"color: {t.text_muted}; background: transparent;")
            vp_lay.addWidget(self._gl_status_lbl)
        else:
            cpu_banner = QLabel("CPU-Only Stress Mode Active", viewport_card)
            cpu_banner.setFont(self._f_sm_bold)
            cpu_banner.setAlignment(Qt.AlignmentFlag.AlignCenter)
            cpu_banner.setStyleSheet(f"color: {t.accent_terracotta}; background: transparent;")
            vp_lay.addWidget(cpu_banner)

            self._cpu_work_lbl = QLabel("Warming up native CPU workers…", viewport_card)
            self._cpu_work_lbl.setFont(self._f_mono_md)
            self._cpu_work_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            self._cpu_work_lbl.setStyleSheet(f"color: {t.text_primary}; background: transparent; padding: 14px;")
            vp_lay.addWidget(self._cpu_work_lbl)

            hint = QLabel("GPU stress shader disabled — testing pure CPU throughput, thermals & boost stability.", viewport_card)
            hint.setFont(self._f_xs)
            hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
            hint.setStyleSheet(f"color: {t.text_muted}; background: transparent;")
            vp_lay.addWidget(hint)

        root.addWidget(viewport_card, 1)

        # Live telemetry & score readout strip
        metrics_card = CozyCard(self, theme=t, radius=16, pad_x=14, pad_y=10)
        grid = QGridLayout()
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(6)

        box_css = (
            f"background-color: {t.bg_recessed}; "
            f"border: 1px solid {t.border_warm}; "
            f"border-radius: 10px;"
        )

        def _make_cell(col: int, caption: str) -> Tuple[QLabel, QLabel]:
            f = QFrame(metrics_card)
            f.setStyleSheet(box_css)
            fl = QVBoxLayout(f)
            fl.setContentsMargins(10, 7, 10, 7)
            fl.setSpacing(2)
            c = QLabel(caption, f)
            c.setFont(self._f_micro)
            c.setStyleSheet(f"color: {t.text_muted}; background: transparent; border: none;")
            v = QLabel("--", f)
            v.setFont(self._f_mono_md)
            v.setStyleSheet(f"color: {t.text_primary}; background: transparent; border: none;")
            s = QLabel("", f)
            s.setFont(self._f_xs)
            s.setStyleSheet(f"color: {t.text_muted}; background: transparent; border: none;")
            fl.addWidget(c)
            fl.addWidget(v)
            fl.addWidget(s)
            grid.addWidget(f, 0, col)
            grid.setColumnStretch(col, 1)
            return v, s

        self._v_cpu_score, self._s_cpu_score = _make_cell(0, "CPU SCORE")
        self._v_gpu_score, self._s_gpu_score = _make_cell(1, "GPU SCORE" if self.cfg.enable_gpu else "WORK RATE")
        self._v_cpu_hw, self._s_cpu_hw = _make_cell(2, "CPU THERMALS")
        self._v_gpu_hw, self._s_gpu_hw = _make_cell(3, "GPU THERMALS")

        metrics_card.body_layout.addLayout(grid)
        root.addWidget(metrics_card)

    @staticmethod
    def _fmt_mmss(seconds: float) -> str:
        s = max(0, int(round(seconds)))
        m, rem = divmod(s, 60)
        return f"{m:02d}:{rem:02d}"

    def start_test(self) -> None:
        if self._running:
            return
        self._finalized = False
        self._started_mono = time.monotonic()
        self._running = True
        if self._on_start_recording is not None:
            self._on_start_recording(self.cfg)
        self._cpu_engine.start()
        if self._gl_widget is not None:
            self._gl_widget.start_workload()
        self._ui_timer.start()

    def stop_early(self, suppress_dialog: bool = False) -> None:
        self._finish_test(completed=False, suppress_dialog=suppress_dialog)

    def _on_ui_tick(self) -> None:
        if not self._running:
            return
        elapsed = time.monotonic() - self._started_mono
        remaining = max(0.0, self.cfg.duration_sec - elapsed)

        self._timer_lbl.setText(self._fmt_mmss(remaining))
        self._progress.setValue(min(self._progress.maximum(), int(elapsed * 10)))

        # Update live scores
        cpu_sc = self._cpu_engine.current_score()
        rate = self._cpu_engine.units_per_sec()
        self._v_cpu_score.setText(f"{cpu_sc:,}")
        self._s_cpu_score.setText(f"{rate:.0f} u/s")

        if self._gl_widget is not None:
            if self._gl_widget.gl_error:
                self._v_gpu_score.setText("N/A")
                self._s_gpu_score.setText("GL Error")
                self._gl_status_lbl.setText(f"OpenGL unavailable: {self._gl_widget.gl_error}")
            else:
                gpu_el = self._gl_widget.active_elapsed_sec(max(0.1, elapsed))
                g_sc, g_fps = compute_gpu_score(
                    self._gl_widget.frame_count, gpu_el, True, self.cfg.gpu_resolution
                )
                self._v_gpu_score.setText(f"{g_sc:,}")
                self._s_gpu_score.setText(f"{g_fps:.1f} fps" if g_fps is not None else "Starting…")
        else:
            self._v_gpu_score.setText(f"{rate:.0f} u/s")
            self._s_gpu_score.setText(f"{self._cpu_engine.total_units():,} total")
            if hasattr(self, "_cpu_work_lbl"):
                self._cpu_work_lbl.setText(f"Live Score: {cpu_sc:,} pts  ·  {rate:.0f} units/s")

        # Update live hardware stats from collector sample
        sample = self._get_latest_sample() if self._get_latest_sample else None
        if sample is not None:
            ct = f"{sample.cpu_temp_c:.0f}°C" if sample.cpu_temp_c is not None else "--°C"
            cp = f"{sample.cpu_power_w:.0f}W" if sample.cpu_power_w is not None else "--W"
            cc = f"{sample.cpu_clock_mhz / 1000.0:.2f} GHz" if sample.cpu_clock_mhz else "-- GHz"
            self._v_cpu_hw.setText(f"{ct} · {cp}")
            self._s_cpu_hw.setText(f"{sample.cpu_load_pct:.0f}% · {cc}")

            gt = f"{sample.gpu_temp_c:.0f}°C" if sample.gpu_temp_c is not None else "--°C"
            gp = f"{sample.gpu_power_w:.0f}W" if sample.gpu_power_w is not None else "--W"
            gl_s = f"{sample.gpu_load_pct:.0f}%" if sample.gpu_load_pct is not None else "--%"
            gc = f"{sample.gpu_clock_mhz:.0f} MHz" if sample.gpu_clock_mhz else "-- MHz"
            self._v_gpu_hw.setText(f"{gt} · {gp}")
            self._s_gpu_hw.setText(f"{gl_s} · {gc}")

            # Safety thermal cutoff (3 consecutive ticks ~0.75s to ignore transient spikes)
            cpu_hot = (
                self.cfg.max_cpu_temp_c is not None
                and sample.cpu_temp_c is not None
                and sample.cpu_temp_c >= self.cfg.max_cpu_temp_c
            )
            gpu_hot = (
                self.cfg.max_gpu_temp_c is not None
                and sample.gpu_temp_c is not None
                and sample.gpu_temp_c >= self.cfg.max_gpu_temp_c
            )
            if cpu_hot or gpu_hot:
                self._thermal_hot_streak += 1
                if self._thermal_hot_streak >= 3:
                    reason = (
                        f"Thermal safety stop: CPU {sample.cpu_temp_c:.1f}°C (limit {self.cfg.max_cpu_temp_c:.0f}°C)"
                        if cpu_hot
                        else f"Thermal safety stop: GPU {sample.gpu_temp_c:.1f}°C (limit {self.cfg.max_gpu_temp_c:.0f}°C)"
                    )
                    self._aborted_reason = reason
                    self._finish_test(completed=False)
                    return
            else:
                self._thermal_hot_streak = 0

        if elapsed >= self.cfg.duration_sec:
            self._finish_test(completed=True)

    def _finish_test(self, completed: bool, suppress_dialog: bool = False) -> None:
        if self._finalized:
            return
        self._finalized = True
        self._running = False
        self._ui_timer.stop()

        self._cpu_engine.stop()
        elapsed = max(0.05, self._cpu_engine.elapsed_sec())
        gpu_frames = 0
        gpu_error: Optional[str] = None
        if self._gl_widget is not None:
            self._gl_widget.stop_workload()
            self._gl_widget.flush_and_sync()
            gpu_frames = self._gl_widget.frame_count
            gpu_error = self._gl_widget.gl_error
            gpu_elapsed = self._gl_widget.active_elapsed_sec(elapsed)
            self._gl_widget.cleanup_gl()
        else:
            gpu_elapsed = elapsed

        summary: Optional[RecordingSummary] = None
        saved_csv: Optional[Path] = None
        if self._on_stop_recording is not None:
            summary, saved_csv = self._on_stop_recording()

        # Use GPU active elapsed time for GPU score while CPU uses exact CPU engine elapsed
        res = build_stress_result(
            cfg=self.cfg,
            cpu_engine=self._cpu_engine,
            gpu_frames=gpu_frames,
            elapsed_sec=elapsed,
            completed=completed,
            summary=summary,
            recording_csv=saved_csv,
            gpu_error=gpu_error,
            aborted_reason=self._aborted_reason,
        )
        if self.cfg.enable_gpu and not gpu_error and gpu_frames > 0 and gpu_elapsed > 0:
            g_score, g_fps = compute_gpu_score(gpu_frames, gpu_elapsed, True, self.cfg.gpu_resolution)
            res.gpu_score = g_score
            res.gpu_avg_fps = g_fps
            res.total_score = res.cpu_score + res.gpu_score
        self.result = res

        if self._on_finished is not None and not suppress_dialog:
            self._on_finished(res, summary, saved_csv)

        self.accept()

    def closeEvent(self, event: QCloseEvent) -> None:
        if self._running and not self._finalized:
            self._finish_test(completed=False)
        elif self._gl_widget is not None:
            self._gl_widget.cleanup_gl()
        super().closeEvent(event)
