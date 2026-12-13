"""ui/terminal/orbit_drawer.py - Centered, floating Orbit activity/progress panel.

Renders a compact, collapsible activity panel directly above the chat composer
(max-width 820px, 14px radius, #0c0e13) with a 2px indeterminate accent top
line, pulsing status dot, single-scroll timeline with top fade mask, segmented
Steps / Tools / Diff control, overflow menu for Web Panel & PDF Snapshot, and
proportional Markdown rendering for the final answer.
"""
from __future__ import annotations

import html
import json
import re
from time import perf_counter
from typing import Any

from PySide6.QtCore import (
    QEasingCurve,
    QPoint,
    QRectF,
    QSettings,
    Qt,
    QTimer,
    QUrl,
    QVariantAnimation,
    Signal,
)
from PySide6.QtGui import (
    QBrush,
    QColor,
    QFont,
    QLinearGradient,
    QPainter,
    QTextCharFormat,
    QTextCursor,
    QTextOption,
)
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QMenu,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QStackedWidget,
    QTextBrowser,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)


def _temp_monitor():
    """Optional temporary diagnostic monitor hook (safe to delete `temp_monitor/` anytime)."""
    try:
        import temp_monitor

        return temp_monitor
    except ImportError:
        return None


def _fmt_duration(ms: float | int | None) -> str:
    if ms is None:
        return ""
    total = max(0.0, float(ms))
    if total < 1000.0:
        return f"{int(round(total))}ms"
    secs = total / 1000.0
    if secs < 60.0:
        return f"{secs:.1f}s" if secs < 10.0 else f"{int(round(secs))}s"
    mins = int(secs // 60)
    rem = int(round(secs % 60))
    if rem == 60:
        mins += 1
        rem = 0
    return f"{mins}m {rem}s"


def _inline_md(text: str, accent_col: str) -> str:
    """Convert inline markdown (code, bold, italic, links) safely on escaped text."""
    s = html.escape(text)
    s = re.sub(
        r"`([^`]+)`",
        r'<code style="background:rgba(255,255,255,0.07); color:#e8ecf4; '
        r'font-family:\'IBM Plex Mono\',Consolas,monospace; font-size:12px; '
        r'padding:1px 5px; border-radius:4px;">\1</code>',
        s,
    )
    s = re.sub(r"\*\*([^*]+)\*\*", r'<b style="color:#f3f6fb;">\1</b>', s)
    s = re.sub(r"(?<!\*)\*([^*]+)\*(?!\*)", r"<i>\1</i>", s)
    s = re.sub(
        r"\[([^\]]+)\]\((https?://[^)\s]+)\)",
        rf'<a href="\2" style="color:{accent_col}; text-decoration:none;">\1</a>',
        s,
    )
    return s


def _markdown_to_html(md_text: str, *, text_col: str = "#e8ecf4", muted_col: str = "#8b93a5", accent_col: str = "#4f8cff") -> str:
    """Render standard Markdown (headings, lists, code blocks, tables) into proportional-font HTML."""
    lines = str(md_text or "").replace("\r\n", "\n").split("\n")
    out: list[str] = [
        f'<div style="font-family:\'Sora\',\'Inter\',\'Segoe UI\',sans-serif; '
        f'font-size:13.5px; line-height:155%; color:{text_col};">'
    ]
    i = 0
    n = len(lines)
    while i < n:
        line = lines[i]
        stripped = line.strip()

        # Fenced code block
        if stripped.startswith("```"):
            lang = html.escape(stripped[3:].strip())
            code_lines: list[str] = []
            i += 1
            while i < n and not lines[i].strip().startswith("```"):
                code_lines.append(lines[i])
                i += 1
            i += 1  # consume closing fence
            code_body = html.escape("\n".join(code_lines))
            lang_hdr = (
                f'<div style="color:{muted_col}; font-size:11px; margin-bottom:4px; '
                f'font-family:\'IBM Plex Mono\',Consolas,monospace;">{lang}</div>'
                if lang
                else ""
            )
            out.append(
                f'<div style="background:#11151d; border:1px solid rgba(255,255,255,0.07); '
                f'border-radius:8px; padding:8px 10px; margin:6px 0;">'
                f"{lang_hdr}"
                f'<pre style="margin:0; white-space:pre-wrap; font-family:\'IBM Plex Mono\',Consolas,monospace; '
                f'font-size:12.5px; line-height:145%; color:#e8ecf4;">{code_body}</pre></div>'
            )
            continue

        # Markdown table
        if (
            "|" in stripped
            and i + 1 < n
            and re.match(r"^\s*\|?[\s:\-|]+\|[\s:\-|]*$", lines[i + 1].strip())
        ):
            headers = [c.strip() for c in stripped.strip("|").split("|")]
            i += 2
            rows: list[list[str]] = []
            while i < n and "|" in lines[i].strip() and lines[i].strip():
                rows.append([c.strip() for c in lines[i].strip().strip("|").split("|")])
                i += 1
            tbl = [
                '<table width="100%" cellspacing="0" cellpadding="5" '
                'style="border-collapse:collapse; margin:6px 0; font-size:12.5px;">'
            ]
            tbl.append("<tr>")
            for h in headers:
                tbl.append(
                    f'<th align="left" style="border-bottom:1px solid rgba(255,255,255,0.14); '
                    f'color:#f3f6fb; font-weight:600; padding:4px 8px;">{_inline_md(h, accent_col)}</th>'
                )
            tbl.append("</tr>")
            for row in rows:
                tbl.append("<tr>")
                for col_idx in range(len(headers)):
                    val = row[col_idx] if col_idx < len(row) else ""
                    tbl.append(
                        f'<td style="border-bottom:1px solid rgba(255,255,255,0.06); '
                        f'color:{text_col}; padding:4px 8px;">{_inline_md(val, accent_col)}</td>'
                    )
                tbl.append("</tr>")
            tbl.append("</table>")
            out.append("".join(tbl))
            continue

        # Headings
        if m := re.match(r"^(#{1,3})\s+(.*)$", stripped):
            level = len(m.group(1))
            size = {1: "16px", 2: "14.5px", 3: "13.5px"}[level]
            out.append(
                f'<div style="font-size:{size}; font-weight:700; color:#f3f6fb; '
                f'margin:8px 0 4px 0;">{_inline_md(m.group(2), accent_col)}</div>'
            )
            i += 1
            continue

        # Unordered list
        if re.match(r"^[-*•]\s+", stripped):
            items: list[str] = []
            while i < n and re.match(r"^\s*[-*•]\s+", lines[i]):
                item_txt = re.sub(r"^\s*[-*•]\s+", "", lines[i])
                items.append(f'<li style="margin:2px 0;">{_inline_md(item_txt, accent_col)}</li>')
                i += 1
            out.append(f'<ul style="margin:4px 0 6px 18px; padding:0;">{"".join(items)}</ul>')
            continue

        # Ordered list
        if re.match(r"^\d+\.\s+", stripped):
            items = []
            while i < n and re.match(r"^\s*\d+\.\s+", lines[i]):
                item_txt = re.sub(r"^\s*\d+\.\s+", "", lines[i])
                items.append(f'<li style="margin:2px 0;">{_inline_md(item_txt, accent_col)}</li>')
                i += 1
            out.append(f'<ol style="margin:4px 0 6px 20px; padding:0;">{"".join(items)}</ol>')
            continue

        # Blank line
        if not stripped:
            i += 1
            continue

        # Paragraph
        para_lines = [stripped]
        i += 1
        while (
            i < n
            and lines[i].strip()
            and not lines[i].strip().startswith(("```", "#", "- ", "* ", "• "))
            and not re.match(r"^\d+\.\s+", lines[i].strip())
        ):
            para_lines.append(lines[i].strip())
            i += 1
        out.append(f'<p style="margin:4px 0;">{_inline_md(" ".join(para_lines), accent_col)}</p>')

    out.append("</div>")
    return "".join(out)


class _PulsingDot(QWidget):
    """Small 8px status dot that pulses smoothly while Orbit is actively running."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedSize(10, 10)
        self._color = QColor("#4f8cff")
        self._alpha = 1.0
        self._pulsing = False
        self._anim = QVariantAnimation(self)
        self._anim.setDuration(1100)
        self._anim.setStartValue(0.38)
        self._anim.setKeyValueAt(0.5, 1.0)
        self._anim.setEndValue(0.38)
        self._anim.setEasingCurve(QEasingCurve.InOutSine)
        self._anim.setLoopCount(-1)
        self._anim.valueChanged.connect(self._on_tick)

    def _on_tick(self, value) -> None:
        self._alpha = float(value)
        self.update()

    def set_state(self, color_hex: str, *, pulsing: bool) -> None:
        c = QColor(color_hex)
        if c.isValid():
            self._color = c
        if pulsing and not self._pulsing:
            self._pulsing = True
            self._anim.start()
        elif not pulsing:
            self._pulsing = False
            self._anim.stop()
            self._alpha = 1.0
        self.update()

    def paintEvent(self, event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        c = QColor(self._color)
        c.setAlphaF(max(0.0, min(1.0, self._alpha)))
        p.setPen(Qt.NoPen)
        p.setBrush(QBrush(c))
        p.drawEllipse(QRectF(1.5, 1.5, 7.0, 7.0))
        p.end()


class _ThinAccentBar(QWidget):
    """2px indeterminate accent progress bar at the top edge of the panel; fades out when done."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedHeight(2)
        self._accent = QColor("#4f8cff")
        self._pos = 0.0
        self._opacity = 0.0
        self._running = False

        self._slide_anim = QVariantAnimation(self)
        self._slide_anim.setDuration(1350)
        self._slide_anim.setStartValue(-0.35)
        self._slide_anim.setEndValue(1.05)
        self._slide_anim.setEasingCurve(QEasingCurve.InOutCubic)
        self._slide_anim.setLoopCount(-1)
        self._slide_anim.valueChanged.connect(self._on_slide)

        self._fade_anim = QVariantAnimation(self)
        self._fade_anim.setDuration(360)
        self._fade_anim.setEasingCurve(QEasingCurve.OutCubic)
        self._fade_anim.valueChanged.connect(self._on_fade)

    def _on_slide(self, value) -> None:
        self._pos = float(value)
        self.update()

    def _on_fade(self, value) -> None:
        self._opacity = float(value)
        self.update()

    def set_accent(self, color_hex: str) -> None:
        c = QColor(color_hex)
        if c.isValid():
            self._accent = c
            self.update()

    def set_running(self, running: bool) -> None:
        if running:
            self._running = True
            self._fade_anim.stop()
            self._opacity = 1.0
            if self._slide_anim.state() != QVariantAnimation.Running:
                self._slide_anim.start()
            self.update()
        else:
            if self._running or self._opacity > 0.01:
                self._running = False
                self._slide_anim.stop()
                self._fade_anim.stop()
                self._fade_anim.setStartValue(self._opacity)
                self._fade_anim.setEndValue(0.0)
                self._fade_anim.start()

    def paintEvent(self, event) -> None:
        if self._opacity <= 0.01:
            return
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        w = float(self.width())
        h = float(self.height())

        track = QColor(self._accent)
        track.setAlphaF(0.14 * self._opacity)
        p.fillRect(QRectF(0, 0, w, h), track)

        seg_w = max(48.0, w * 0.32)
        seg_x = self._pos * w if self._running else 0.0
        seg_w_draw = seg_w if self._running else w
        grad = QLinearGradient(seg_x, 0, seg_x + seg_w_draw, 0)
        c_edge = QColor(self._accent)
        c_edge.setAlphaF(0.0)
        c_mid = QColor(self._accent)
        c_mid.setAlphaF(0.95 * self._opacity)
        grad.setColorAt(0.0, c_edge)
        grad.setColorAt(0.5, c_mid)
        grad.setColorAt(1.0, c_edge)
        p.fillRect(QRectF(seg_x, 0, seg_w_draw, h), QBrush(grad))
        p.end()


class _FadeScrollView(QTextBrowser):
    """Single-scroll rich-text view with top padding and a subtle top fade mask when scrolled."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setReadOnly(True)
        self.setOpenLinks(False)
        self.setOpenExternalLinks(False)
        self.setFrameShape(QFrame.NoFrame)
        self.setLineWrapMode(QTextEdit.WidgetWidth)
        self.setWordWrapMode(QTextOption.WrapAtWordBoundaryOrAnywhere)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.document().setDocumentMargin(10)

    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        if self.verticalScrollBar().value() > 0:
            p = QPainter(self.viewport())
            fade_h = 18
            grad = QLinearGradient(0, 0, 0, fade_h)
            grad.setColorAt(0.0, QColor(12, 14, 19, 230))
            grad.setColorAt(1.0, QColor(12, 14, 19, 0))
            p.fillRect(0, 0, self.viewport().width(), fade_h, QBrush(grad))
            p.end()


class _ClickableHeader(QWidget):
    """Single-line collapsed/expanded header bar; clicking toggles expand/collapse."""

    clicked = Signal()

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.LeftButton:
            self.clicked.emit()
            event.accept()
            return
        super().mousePressEvent(event)


class OrbitActivityDrawer(QFrame):
    """Centered floating Orbit activity panel directly above the composer (max-width 820px)."""

    _SETTINGS_KEY_EXPANDED = "ui/orbit_drawer_expanded"

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("orbitActivityDrawer")
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Maximum)

        self._expanded = self._load_saved_expanded()
        self._active_tab = "activity"
        self._show_older_reasoning = False
        self._total_added = 0
        self._total_removed = 0
        self._changed_files: list[str] = []
        self._theme = None
        self._run_id: str = ""
        self._run_started_mono: float | None = None
        self._run_active: bool = False
        self._telemetry_snapshot: dict[str, Any] | None = None
        self._has_structured_telemetry: bool = False
        self._final_answer_md: str = ""

        # 2px indeterminate accent progress line at the very top
        self.accent_bar = _ThinAccentBar(self)

        # Compatibility hidden QProgressBar & phase_pill for existing tests/contracts
        self.progress_bar = QProgressBar(self)
        self.progress_bar.setObjectName("orbitStepProgress")
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.setVisible(False)

        self.phase_pill = QLabel("ORBIT", self)
        self.phase_pill.setObjectName("approvalBadge")
        self.phase_pill.setVisible(False)

        self.stats_label = QLabel("", self)
        self.stats_label.setObjectName("sessionPath")
        self.stats_label.setVisible(False)

        # Header row (single-line collapsed state)
        self.header_bar = _ClickableHeader(self)
        self.header_bar.setCursor(Qt.PointingHandCursor)
        self.header_bar.clicked.connect(self.toggle_expanded)

        self.status_dot = _PulsingDot(self.header_bar)
        self.status_label = QLabel("Ready")
        self.status_label.setObjectName("orbitDrawerStatus")
        self.status_label.setWordWrap(False)
        self.status_label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)

        # Compact segmented control: Steps | Tools | Diff
        self.seg_frame = QFrame(self.header_bar)
        self.seg_frame.setObjectName("orbitDrawerSeg")
        seg_layout = QHBoxLayout(self.seg_frame)
        seg_layout.setContentsMargins(2, 2, 2, 2)
        seg_layout.setSpacing(2)

        self.activity_tab_btn = QPushButton("Steps")
        self.activity_tab_btn.setObjectName("orbitDrawerSegBtn")
        self.activity_tab_btn.setCheckable(True)
        self.activity_tab_btn.setChecked(True)
        self.activity_tab_btn.setCursor(Qt.PointingHandCursor)

        self.tools_tab_btn = QPushButton("Tools")
        self.tools_tab_btn.setObjectName("orbitDrawerSegBtn")
        self.tools_tab_btn.setCheckable(True)
        self.tools_tab_btn.setCursor(Qt.PointingHandCursor)

        self.diff_tab_btn = QPushButton("Diff")
        self.diff_tab_btn.setObjectName("orbitDrawerSegBtn")
        self.diff_tab_btn.setCheckable(True)
        self.diff_tab_btn.setCursor(Qt.PointingHandCursor)

        seg_layout.addWidget(self.activity_tab_btn)
        seg_layout.addWidget(self.tools_tab_btn)
        seg_layout.addWidget(self.diff_tab_btn)

        # Hidden compatibility buttons (surfaced in the `...` overflow menu)
        mon_available = _temp_monitor() is not None
        self.web_panel_btn = QPushButton("Web Panel", self)
        self.web_panel_btn.setVisible(False)
        self.pdf_report_btn = QPushButton("PDF Snapshot", self)
        self.pdf_report_btn.setEnabled(False)
        self.pdf_report_btn.setVisible(False)
        self._mon_available = mon_available

        self.more_btn = QPushButton("···")
        self.more_btn.setObjectName("orbitDrawerIconBtn")
        self.more_btn.setFixedSize(26, 24)
        self.more_btn.setCursor(Qt.PointingHandCursor)
        self.more_btn.setToolTip("More actions (Web Panel, PDF Snapshot)")
        self.more_btn.setVisible(mon_available)

        self.toggle_btn = QPushButton("▾" if self._expanded else "▸")
        self.toggle_btn.setObjectName("orbitDrawerIconBtn")
        self.toggle_btn.setFixedSize(24, 24)
        self.toggle_btn.setCursor(Qt.PointingHandCursor)
        self.toggle_btn.setToolTip("Expand or collapse Orbit activity")

        self.hide_btn = QPushButton("✕")
        self.hide_btn.setObjectName("orbitDrawerIconBtn")
        self.hide_btn.setFixedSize(24, 24)
        self.hide_btn.setCursor(Qt.PointingHandCursor)
        self.hide_btn.setToolTip("Close panel")

        header = QHBoxLayout(self.header_bar)
        header.setContentsMargins(12, 8, 10, 8)
        header.setSpacing(8)
        header.addWidget(self.status_dot, 0, Qt.AlignVCenter)
        header.addWidget(self.status_label, 1)
        header.addWidget(self.seg_frame, 0, Qt.AlignVCenter)
        header.addWidget(self.more_btn, 0, Qt.AlignVCenter)
        header.addWidget(self.toggle_btn, 0, Qt.AlignVCenter)
        header.addWidget(self.hide_btn, 0, Qt.AlignVCenter)

        # Single-scroll expanded body
        self.activity_view = _FadeScrollView()
        self.activity_view.setObjectName("orbitDrawerScroll")
        self.activity_view.document().setMaximumBlockCount(600)
        self.activity_view.anchorClicked.connect(self._on_activity_link_clicked)

        self.tools_view = _FadeScrollView()
        self.tools_view.setObjectName("orbitDrawerScroll")

        self.diff_view = _FadeScrollView()
        self.diff_view.setObjectName("orbitDrawerScroll")
        self.diff_view.setLineWrapMode(QTextEdit.NoWrap)
        self.diff_view.document().setMaximumBlockCount(2000)

        self.stack = QStackedWidget()
        self.stack.addWidget(self.activity_view)
        self.stack.addWidget(self.tools_view)
        self.stack.addWidget(self.diff_view)

        # Bottom muted meta line (no bordered row)
        self.meta_strip = QLabel("")
        self.meta_strip.setObjectName("orbitDrawerMeta")
        self.meta_strip.setWordWrap(False)
        self.meta_strip.setContentsMargins(12, 2, 12, 8)
        self.meta_strip.setVisible(False)

        self.body = QWidget()
        body_layout = QVBoxLayout(self.body)
        body_layout.setContentsMargins(0, 0, 0, 0)
        body_layout.setSpacing(2)
        body_layout.addWidget(self.stack, 1)
        body_layout.addWidget(self.meta_strip)
        self.body.setMinimumHeight(140)
        self.body.setMaximumHeight(280)
        self.body.setVisible(False)

        # Final answer Markdown area (rendered below collapsed bar when run finishes)
        self.final_answer_view = _FadeScrollView()
        self.final_answer_view.setObjectName("orbitDrawerAnswer")
        self.final_answer_view.setOpenExternalLinks(True)
        self.final_answer_view.setVisible(False)
        self.final_answer_view.setMaximumHeight(260)

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        root.addWidget(self.accent_bar)
        root.addWidget(self.header_bar)
        root.addWidget(self.body)
        root.addWidget(self.final_answer_view)

        self._elapsed_timer = QTimer(self)
        self._elapsed_timer.setInterval(1000)
        self._elapsed_timer.timeout.connect(self._tick_elapsed)

        self.activity_tab_btn.clicked.connect(lambda: self.select_tab("activity"))
        self.tools_tab_btn.clicked.connect(lambda: self.select_tab("tools"))
        self.diff_tab_btn.clicked.connect(lambda: self.select_tab("diff"))
        self.more_btn.clicked.connect(self._show_more_menu)
        self.web_panel_btn.clicked.connect(self._open_web_panel)
        self.pdf_report_btn.clicked.connect(self._open_pdf_report)
        self.toggle_btn.clicked.connect(self.toggle_expanded)
        self.hide_btn.clicked.connect(self._hide_drawer)

        self._apply_drawer_stylesheet()
        self.setVisible(False)

    @classmethod
    def _load_saved_expanded(cls) -> bool:
        try:
            return bool(QSettings("RiftShell", "RiftShell").value(cls._SETTINGS_KEY_EXPANDED, False, type=bool))
        except Exception:
            return False

    @classmethod
    def _save_expanded(cls, expanded: bool) -> None:
        try:
            QSettings("RiftShell", "RiftShell").setValue(cls._SETTINGS_KEY_EXPANDED, bool(expanded))
        except Exception:
            pass

    @property
    def is_expanded(self) -> bool:
        return self._expanded

    def _max_panel_height(self) -> int:
        win = self.window()
        win_h = win.height() if win is not None and win.height() > 200 else 840
        return max(160, int(win_h * 0.40))

    def _update_max_heights(self) -> None:
        cap = self._max_panel_height()
        body_cap = max(140, cap - 44)
        self.body.setMaximumHeight(body_cap)
        self.final_answer_view.setMaximumHeight(max(120, cap - 48))

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._update_max_heights()

    def _on_activity_link_clicked(self, url: QUrl) -> None:
        if url.toString() == "toggle-reasoning":
            self._show_older_reasoning = not self._show_older_reasoning
            if self._telemetry_snapshot is not None:
                self._render_telemetry_views(self._telemetry_snapshot)

    def _show_more_menu(self) -> None:
        menu = QMenu(self)
        web_act = menu.addAction("Web Panel")
        pdf_label = "Download report.pdf" if not self._run_active and self._run_id else "PDF Snapshot"
        pdf_act = menu.addAction(pdf_label)
        pdf_act.setEnabled(bool(self._run_id))
        chosen = menu.exec(self.more_btn.mapToGlobal(QPoint(0, self.more_btn.height() + 4)))
        if chosen is web_act:
            self._open_web_panel()
        elif chosen is pdf_act:
            self._open_pdf_report()

    def _open_web_panel(self) -> None:
        mon = _temp_monitor()
        if mon is not None:
            url = mon.open_web_panel()
            if url:
                self.web_panel_btn.setToolTip(f"Web Control Panel: {url}")

    def _open_pdf_report(self) -> None:
        mon = _temp_monitor()
        if mon is not None:
            mon.open_report_pdf(self._run_id or None)

    def _apply_drawer_stylesheet(self) -> None:
        theme = self._theme
        accent = theme.accent if theme else "#4f8cff"
        text = theme.text if theme else "#e8ecf4"
        self.accent_bar.set_accent(accent)
        self.setStyleSheet(
            f"""
            QFrame#orbitActivityDrawer {{
                background-color: #0c0e13;
                border: 1px solid rgba(255, 255, 255, 0.08);
                border-radius: 14px;
            }}
            QLabel#orbitDrawerStatus {{
                color: #e8ecf4;
                font-size: 13px;
                font-weight: 500;
                background: transparent;
            }}
            QLabel#orbitDrawerMeta {{
                color: #8b93a5;
                font-size: 12px;
                background: transparent;
            }}
            QFrame#orbitDrawerSeg {{
                background-color: rgba(255, 255, 255, 0.04);
                border: 1px solid rgba(255, 255, 255, 0.07);
                border-radius: 10px;
            }}
            QPushButton#orbitDrawerSegBtn {{
                background-color: transparent;
                color: #8b93a5;
                border: none;
                border-radius: 8px;
                padding: 2px 9px;
                font-size: 11.5px;
                font-weight: 600;
                min-height: 18px;
            }}
            QPushButton#orbitDrawerSegBtn:hover {{
                color: {text};
            }}
            QPushButton#orbitDrawerSegBtn:checked {{
                background-color: rgba(255, 255, 255, 0.10);
                color: #e8ecf4;
            }}
            QPushButton#orbitDrawerIconBtn {{
                background-color: transparent;
                color: #8b93a5;
                border: none;
                border-radius: 6px;
                padding: 0px;
                font-size: 12px;
                font-weight: 600;
            }}
            QPushButton#orbitDrawerIconBtn:hover {{
                background-color: rgba(255, 255, 255, 0.07);
                color: {text};
            }}
            QTextBrowser#orbitDrawerScroll {{
                background-color: transparent;
                color: #e8ecf4;
                border: none;
                border-top: 1px solid rgba(255, 255, 255, 0.06);
                padding: 4px 10px 4px 10px;
            }}
            QTextBrowser#orbitDrawerAnswer {{
                background-color: transparent;
                color: #e8ecf4;
                border: none;
                border-top: 1px solid rgba(255, 255, 255, 0.07);
                padding: 6px 12px 8px 12px;
            }}
            """
        )

    def apply_theme(self, theme, font: QFont) -> None:
        self._theme = theme
        self.diff_view.setFont(font)
        self._apply_drawer_stylesheet()
        if self._telemetry_snapshot is not None:
            self._render_telemetry_views(self._telemetry_snapshot)
        if self._final_answer_md:
            self.set_final_answer(self._final_answer_md)

    def reset_run(self, headline: str = "Thinking") -> None:
        self._total_added = 0
        self._total_removed = 0
        self._changed_files.clear()
        self._telemetry_snapshot = None
        self._has_structured_telemetry = False
        self._show_older_reasoning = False
        self._final_answer_md = ""
        self._run_id = ""
        self._run_started_mono = perf_counter()
        self._run_active = True

        self.activity_view.clear()
        self.tools_view.clear()
        self.diff_view.clear()
        self.final_answer_view.clear()
        self.final_answer_view.setVisible(False)
        self.stats_label.setText("")
        self.stats_label.setVisible(False)
        self.meta_strip.setText("")
        self.meta_strip.setVisible(False)

        self.tools_tab_btn.setText("Tools")
        self.diff_tab_btn.setText("Diff")
        self.pdf_report_btn.setEnabled(False)
        self.pdf_report_btn.setText("PDF Snapshot")

        accent = self._theme.accent if self._theme else "#4f8cff"
        self.status_dot.set_state(accent, pulsing=True)
        self.accent_bar.set_running(True)
        self.phase_pill.setText("WORKING")
        self.status_label.setText(f"Thinking · 0s · 0 steps")
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(10)
        self._elapsed_timer.start()
        self.select_tab("activity", auto_expand=False)
        # Collapsed by default while running (or restore remembered user preference)
        self.set_expanded(self._load_saved_expanded(), persist=False)
        self._update_max_heights()
        self.setVisible(True)

    def _status_summary_line(self, status: str, events: list, dur_txt: str, total_tools: int, phase_raw: str = "") -> str:
        n_steps = len(events)
        step_lbl = f"{n_steps} step" if n_steps == 1 else f"{n_steps} steps"
        tool_lbl = f"{total_tools} tool" if total_tools == 1 else f"{total_tools} tools"
        if status == "running":
            verb = "Running tool" if phase_raw.lower().startswith("tool") else "Thinking"
            return f"{verb} · {dur_txt} · {step_lbl}"
        if status == "awaiting_approval":
            return f"Approval needed · {dur_txt} · {step_lbl}"
        if status == "completed":
            tail = tool_lbl if total_tools > 0 else step_lbl
            return f"Done · {dur_txt} · {tail}"
        if status == "stopped":
            return f"Stopped · {dur_txt} · {step_lbl}"
        if status == "dismissed":
            return f"Dismissed · {dur_txt}"
        return f"Failed · {dur_txt} · {step_lbl}"

    def _tick_elapsed(self) -> None:
        if not self._run_active or self._run_started_mono is None:
            self._elapsed_timer.stop()
            return
        elapsed = (perf_counter() - self._run_started_mono) * 1000.0
        dur_txt = _fmt_duration(elapsed)
        if self._telemetry_snapshot is not None:
            events = self._telemetry_snapshot.get("events") or []
            total_tools = int(self._telemetry_snapshot.get("total_tool_calls") or 0)
            phase_raw = str(self._telemetry_snapshot.get("current_phase") or "")
            self.status_label.setText(self._status_summary_line("running", events, dur_txt, total_tools, phase_raw))
        else:
            self.status_label.setText(f"Thinking · {dur_txt}")

    def set_stream_status(self, text: str) -> None:
        if text and not self._has_structured_telemetry:
            self.status_label.setText(text[:130])
            self.setVisible(True)

    def set_expanded(self, expanded: bool, *, persist: bool = True) -> None:
        self._expanded = bool(expanded)
        self.body.setVisible(self._expanded)
        self.toggle_btn.setText("▾" if self._expanded else "▸")
        if persist:
            self._save_expanded(self._expanded)
        self._update_max_heights()

    def toggle_expanded(self) -> None:
        self.set_expanded(not self._expanded, persist=True)

    def _hide_drawer(self) -> None:
        self.set_expanded(False, persist=False)
        self.setVisible(False)

    def select_tab(self, tab: str, *, auto_expand: bool = True) -> None:
        if tab == "diff":
            self._active_tab = "diff"
            self.stack.setCurrentWidget(self.diff_view)
        elif tab == "tools":
            self._active_tab = "tools"
            self.stack.setCurrentWidget(self.tools_view)
        else:
            self._active_tab = "activity"
            self.stack.setCurrentWidget(self.activity_view)
        self.activity_tab_btn.setChecked(self._active_tab == "activity")
        self.tools_tab_btn.setChecked(self._active_tab == "tools")
        self.diff_tab_btn.setChecked(self._active_tab == "diff")
        if auto_expand and not self._expanded:
            self.set_expanded(True, persist=True)

    def set_final_answer(self, markdown_text: str) -> None:
        """Render the final answer below the collapsed summary bar as proportional Markdown."""
        clean = str(markdown_text or "").strip()
        self._final_answer_md = clean
        if not clean:
            self.final_answer_view.clear()
            self.final_answer_view.setVisible(False)
            return
        theme = self._theme
        text_col = theme.text if theme else "#e8ecf4"
        muted_col = "#8b93a5"
        accent_col = theme.accent if theme else "#4f8cff"
        self.final_answer_view.setHtml(
            _markdown_to_html(clean, text_col=text_col, muted_col=muted_col, accent_col=accent_col)
        )
        self.final_answer_view.setVisible(True)
        # Auto-fit height within viewport cap
        self.final_answer_view.document().setTextWidth(max(360, self.width() - 32))
        doc_h = int(self.final_answer_view.document().size().height()) + 22
        cap = max(120, self._max_panel_height() - 48)
        self.final_answer_view.setFixedHeight(max(52, min(cap, doc_h)))
        self.setVisible(True)

    def sync_telemetry(self, snapshot: dict[str, Any]) -> None:
        """Render structured live telemetry in the compact floating Orbit panel."""
        if not isinstance(snapshot, dict):
            return
        prev_active = self._run_active
        self._telemetry_snapshot = snapshot
        self._has_structured_telemetry = True
        self._run_id = str(snapshot.get("run_id") or "")
        status = str(snapshot.get("status") or "running").lower()
        self._run_active = status == "running"

        theme = self._theme
        accent_col = theme.accent if theme else "#4f8cff"
        ok_col = theme.success if theme else "#3fb950"
        err_col = theme.danger if theme else "#f85149"

        if self._run_active:
            if self._run_started_mono is None:
                self._run_started_mono = perf_counter() - float(snapshot.get("duration_ms") or 0.0) / 1000.0
            if not self._elapsed_timer.isActive():
                self._elapsed_timer.start()
            self.status_dot.set_state(accent_col, pulsing=True)
            self.accent_bar.set_running(True)
        else:
            self._elapsed_timer.stop()
            self.accent_bar.set_running(False)
            if status == "completed":
                self.status_dot.set_state(ok_col, pulsing=False)
            elif status == "awaiting_approval":
                self.status_dot.set_state(accent_col, pulsing=True)
            else:
                self.status_dot.set_state(err_col, pulsing=False)

        if self.isHidden():
            self.setVisible(True)

        phase_label = {
            "running": str(snapshot.get("current_phase") or "WORKING").upper()[:16],
            "awaiting_approval": "APPROVAL",
            "completed": "DONE",
            "failed": "FAILED",
            "stopped": "STOPPED",
            "dismissed": "DISMISSED",
        }.get(status, status.upper()[:16])
        self.phase_pill.setText(phase_label)

        events = snapshot.get("events") or []
        total_tools = int(snapshot.get("total_tool_calls") or 0)
        dur_txt = str(snapshot.get("duration_text") or _fmt_duration(snapshot.get("duration_ms") or 0))
        phase_raw = str(snapshot.get("current_phase") or "")

        self.status_label.setText(self._status_summary_line(status, events, dur_txt, total_tools, phase_raw))

        if status == "running":
            prog = min(92, max(12, 12 + len(events) * 6))
            self.progress_bar.setRange(0, 100)
            self.progress_bar.setValue(prog)
        elif status == "awaiting_approval":
            self.progress_bar.setValue(85)
        else:
            self.progress_bar.setValue(100)
            if prev_active and not self._run_active:
                self.set_expanded(False, persist=False)

        # Show count badge on Tools only when count > 0
        self.tools_tab_btn.setText(f"Tools ({total_tools})" if total_tools > 0 else "Tools")
        self.diff_tab_btn.setText(f"Diff ({len(self._changed_files)})" if self._changed_files else "Diff")

        if self._mon_available:
            self.pdf_report_btn.setEnabled(bool(self._run_id))
            self.pdf_report_btn.setText("Download report.pdf" if status != "running" else "PDF Snapshot")

        # One small muted meta line at the bottom of the expanded panel
        meta_parts: list[str] = []
        prov = str(snapshot.get("active_provider") or "").strip()
        model = str(snapshot.get("active_model") or "").strip()
        if prov or model:
            short_model = model.rsplit("/", 1)[-1] if model else "default"
            meta_parts.append(f"{prov.title() if prov else 'Local'} ({short_model})")
        llm_calls = int(snapshot.get("llm_call_count") or 0)
        if llm_calls:
            meta_parts.append(f"{llm_calls} LLM")
        tool_stats = snapshot.get("tool_stats") or {}
        if tool_stats:
            top_tools = [f"{name} ×{st.get('calls', 0)}" for name, st in list(tool_stats.items())[:5]]
            more = f" +{len(tool_stats) - 5}" if len(tool_stats) > 5 else ""
            meta_parts.append(" · ".join(top_tools) + more)
        if meta_parts:
            self.meta_strip.setText("  ·  ".join(meta_parts))
            self.meta_strip.setVisible(True)
        else:
            self.meta_strip.setVisible(False)

        self._render_telemetry_views(snapshot)

    def _render_telemetry_views(self, snapshot: dict[str, Any]) -> None:
        theme = self._theme
        text_col = "#e8ecf4"
        muted_col = "#8b93a5"
        accent_col = theme.accent if theme else "#4f8cff"
        ok_col = theme.success if theme else "#3fb950"
        err_col = theme.danger if theme else "#f85149"

        events = snapshot.get("events") or []
        rows_html: list[str] = [
            '<div style="font-family:\'Sora\',\'Inter\',\'Segoe UI\',sans-serif; font-size:13px; color:#e8ecf4;">'
        ]

        # Identify which event holds the latest thinking text
        live_thinking = str(snapshot.get("live_thinking") or "").strip()
        thinking_indices = [
            idx
            for idx, ev in enumerate(events)
            if str((ev.get("details") or {}).get("thinking_text") or "").strip()
        ]
        latest_think_idx = -1 if live_thinking else (thinking_indices[-1] if thinking_indices else -1)
        older_think_count = len(thinking_indices) - (1 if latest_think_idx >= 0 else 0)

        for idx, ev in enumerate(events):
            st = str(ev.get("status") or "info").lower()
            cat = str(ev.get("category") or "info").lower()

            # Status color applied ONLY to the small icon
            if st == "error":
                glyph, icon_col = "✕", err_col
            elif st == "running":
                glyph, icon_col = "●", accent_col
            elif st == "ok":
                glyph, icon_col = "✓", ok_col
            elif cat == "shell":
                glyph, icon_col = "❯", accent_col
            elif cat in {"provider", "thinking"}:
                glyph, icon_col = "◈", accent_col
            elif cat == "file":
                glyph, icon_col = "⚡", accent_col
            elif cat == "tool":
                glyph, icon_col = "⚙", accent_col
            else:
                glyph, icon_col = "•", muted_col

            title = html.escape(str(ev.get("title") or ""))
            badge = str(ev.get("badge") or "").strip()
            tname = str(ev.get("tool_name") or "").strip()
            dur = str(ev.get("duration_text") or "").strip()
            dur_txt = html.escape(dur) if dur else ("…" if st == "running" else "")

            meta_bits: list[str] = []
            if tname and tname.lower() not in str(ev.get("title") or "").lower():
                meta_bits.append(
                    f'<span style="color:{muted_col}; font-family:\'IBM Plex Mono\',Consolas,monospace; font-size:12px;">'
                    f"{html.escape(tname)}</span>"
                )
            if badge:
                meta_bits.append(
                    f'<span style="color:{muted_col}; font-family:\'IBM Plex Mono\',Consolas,monospace; font-size:12px;">'
                    f"{html.escape(badge[:72])}</span>"
                )
            meta_inline = ("&nbsp;&nbsp;" + "&nbsp;&nbsp;".join(meta_bits)) if meta_bits else ""

            rows_html.append(
                f'<table width="100%" cellspacing="0" cellpadding="0" style="margin:2px 0;">'
                f"<tr>"
                f'<td width="18" valign="top" style="color:{icon_col}; font-size:12px; padding-top:1px;">{glyph}</td>'
                f'<td valign="top" style="color:{text_col}; font-size:13px;">{title}{meta_inline}</td>'
                f'<td align="right" valign="top" style="color:{muted_col}; font-size:12px; '
                f'font-family:\'IBM Plex Mono\',Consolas,monospace; white-space:nowrap; padding-left:10px;">{dur_txt}</td>'
                f"</tr></table>"
            )

            details = ev.get("details") or {}
            t_raw = str(details.get("thinking_text") or "").strip()
            if t_raw:
                if idx == latest_think_idx or self._show_older_reasoning:
                    t_clean = " ".join(t_raw.split())
                    t_snip = html.escape(t_clean[:165] + ("…" if len(t_clean) > 165 else ""))
                    rows_html.append(
                        f'<div style="margin:1px 0 4px 18px; color:{muted_col}; font-size:12px; font-style:italic;">'
                        f"Thinking: {t_snip}</div>"
                    )
            if st == "error" and details.get("error"):
                err_line = html.escape(str(details["error"])[:240])
                rows_html.append(
                    f'<div style="margin:1px 0 4px 18px; color:{muted_col}; font-size:12px;">'
                    f'<span style="color:{err_col};">✕</span> {err_line}</div>'
                )

        # Latest live streaming thinking (truncated to ~2 lines, muted italic)
        if live_thinking:
            clean_live = " ".join(live_thinking.split())
            snip = html.escape(clean_live[-180:] if len(clean_live) > 180 else clean_live)
            rows_html.append(
                f'<div style="margin:3px 0 4px 18px; color:{muted_col}; font-size:12px; font-style:italic;">'
                f"Thinking: {snip}</div>"
            )

        # Collapsible "show reasoning" toggle for older thinking entries
        if older_think_count > 0:
            toggle_lbl = "hide reasoning" if self._show_older_reasoning else f"show reasoning ({older_think_count})"
            rows_html.append(
                f'<div style="margin:2px 0 4px 18px; font-size:11.5px;">'
                f'<a href="toggle-reasoning" style="color:{muted_col}; text-decoration:underline;">{toggle_lbl}</a>'
                f"</div>"
            )

        fail_diag = snapshot.get("failure_diagnosis") or {}
        if fail_diag.get("failed"):
            f_head = html.escape(str(fail_diag.get("headline") or "Execution failed"))
            f_why = html.escape(str(fail_diag.get("why") or ""))
            f_where = html.escape(str(fail_diag.get("where") or ""))
            rows_html.append(
                f'<div style="margin:6px 0 2px 18px; padding:6px 8px; background:rgba(248,81,73,0.08); '
                f'border-left:2px solid {err_col}; border-radius:4px; font-size:12px;">'
                f'<div style="color:{text_col}; font-weight:600;"><span style="color:{err_col};">✕</span> {f_head}</div>'
                f'<div style="color:{muted_col}; margin-top:2px;">Why: {f_why}</div>'
                + (f'<div style="color:{muted_col}; margin-top:2px;">Where: {f_where}</div>' if f_where else "")
                + "</div>"
            )

        rows_html.append("</div>")

        bar = self.activity_view.verticalScrollBar()
        at_bottom = bar.value() >= max(0, bar.maximum() - 8)
        self.activity_view.setHtml("".join(rows_html) if len(rows_html) > 2 else f'<span style="color:{muted_col};">Starting…</span>')
        if at_bottom:
            bar.setValue(bar.maximum())

        # Tools tab
        tool_stats = snapshot.get("tool_stats") or {}
        tool_lines: list[str] = [
            '<div style="font-family:\'Sora\',\'Inter\',\'Segoe UI\',sans-serif; font-size:13px; color:#e8ecf4;">'
        ]
        if fail_diag.get("failed"):
            f_why = html.escape(str(fail_diag.get("why") or ""))
            f_where = html.escape(str(fail_diag.get("where") or ""))
            tool_lines.append(
                f'<div style="margin-bottom:8px; padding:6px 8px; background:rgba(248,81,73,0.08); '
                f'border-left:2px solid {err_col}; border-radius:4px; font-size:12px;">'
                f'<span style="color:{err_col}; font-weight:600;">Root Cause:</span> '
                f'<span style="color:{text_col};">{f_why}</span>'
                + (f'<br><span style="color:{muted_col};">Where: {f_where}</span>' if f_where else "")
                + "</div>"
            )
        if tool_stats:
            for name, st in tool_stats.items():
                calls = st.get("calls", 0)
                ok = st.get("succeeded", 0)
                fail = st.get("failed", 0)
                tot = html.escape(str(st.get("total_text") or "0ms"))
                last_b = html.escape(str(st.get("last_badge") or "")[:64])
                dot_c = err_col if fail else ok_col
                tool_lines.append(
                    f'<table width="100%" cellspacing="0" cellpadding="0" style="margin:3px 0;">'
                    f"<tr>"
                    f'<td width="16" style="color:{dot_c}; font-size:12px;">⚙</td>'
                    f'<td style="color:{text_col}; font-size:13px;"><b>{html.escape(name)}</b>'
                    f' <span style="color:{muted_col}; font-size:12px;">×{calls} ({ok} ok'
                    + (f", {fail} failed" if fail else "")
                    + ")"
                    + (f" · {last_b}" if last_b else "")
                    + "</span></td>"
                    f'<td align="right" style="color:{muted_col}; font-size:12px; '
                    f'font-family:\'IBM Plex Mono\',Consolas,monospace;">{tot}</td>'
                    f"</tr></table>"
                )
        else:
            tool_lines.append(f'<div style="color:{muted_col}; font-size:12px;">No tools called yet in this run.</div>')
        tool_lines.append("</div>")
        self.tools_view.setHtml("".join(tool_lines))

    def add_event(self, kind: str, text: str) -> None:
        if kind == "diff":
            self._add_diff_payload(text)
            return
        if kind == "stream":
            self.set_stream_status(text)
            return
        if self.isHidden():
            self.reset_run(text)
        phase_map = {
            "phase": "PHASE",
            "read": "READING",
            "search": "SEARCH",
            "think": "THINKING",
            "plan": "ROADMAP",
            "step": "PATCHING",
            "patch": "PATCHING",
            "write": "SAVED",
            "ok": "DONE",
            "warn": "CHECK",
            "error": "ERROR",
        }
        if kind in phase_map:
            self.phase_pill.setText(phase_map[kind])
        tag_prefix = {
            "phase": "◆  [Stage]   ",
            "read": "›  [Read]    ",
            "search": "⌕  [Inspect] ",
            "think": "◈  [Model]   ",
            "note": "•  [Note]    ",
            "plan": "▦  [Plan]    ",
            "step": "▶  [Step]    ",
            "patch": "⚡ [Patch]   ",
            "write": "✓  [Saved]   ",
            "ok": "✓  [Ready]   ",
            "warn": "△  [Notice]  ",
            "error": "✕  [Issue]   ",
            "time": "◷  [Timing]  ",
        }.get(kind, "·  ")
        plain = text.replace("`", "").strip()
        plain_clean = re.sub(r"^[◆›⌕◈•▦▶⚡▪✓△✕◷·]\s+", "", plain)
        if kind == "step":
            if m := re.search(r"Step\s+(\d+)/(\d+)", plain_clean):
                cur_s, tot_s = int(m.group(1)), max(1, int(m.group(2)))
                self.progress_bar.setRange(0, 100)
                self.progress_bar.setValue(min(92, max(20, int(((cur_s - 0.5) / tot_s) * 100))))
        elif kind == "plan":
            self.progress_bar.setRange(0, 100)
            self.progress_bar.setValue(100)
        elif kind in {"explore", "read", "search", "think"} and self.progress_bar.value() < 25:
            self.progress_bar.setValue(min(25, self.progress_bar.value() + 4))

        if kind != "time" and not self._has_structured_telemetry:
            self.status_label.setText(plain_clean[:120])

        if self._has_structured_telemetry:
            return

        theme = self._theme
        color = (
            theme.accent if kind in {"phase", "step", "plan"} and theme
            else theme.success if kind in {"ok", "write"} and theme
            else theme.accent_alt if kind == "patch" and theme
            else theme.danger if kind in {"error", "warn"} and theme
            else "#8b93a5"
        )
        self._append_colored_line(
            self.activity_view,
            f"{tag_prefix}{plain_clean}",
            color,
            bold=kind in {"phase", "step", "write"},
        )

    def finish_run(self, label: str = "DONE", summary: str = "") -> None:
        self._run_active = False
        self._elapsed_timer.stop()
        self.accent_bar.set_running(False)
        self.phase_pill.setText(label)
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(100)

        theme = self._theme
        ok_col = theme.success if theme else "#3fb950"
        err_col = theme.danger if theme else "#f85149"
        is_ok = label.upper() in {"DONE", "ROADMAP", "COMPLETED"}
        self.status_dot.set_state(ok_col if is_ok else err_col, pulsing=False)

        if self._telemetry_snapshot is not None:
            events = self._telemetry_snapshot.get("events") or []
            total_tools = int(self._telemetry_snapshot.get("total_tool_calls") or 0)
            dur_txt = str(self._telemetry_snapshot.get("duration_text") or _fmt_duration(self._telemetry_snapshot.get("duration_ms") or 0))
            st = "completed" if is_ok else "failed"
            self.status_label.setText(self._status_summary_line(st, events, dur_txt, total_tools))
        elif summary:
            dur = _fmt_duration((perf_counter() - self._run_started_mono) * 1000.0) if self._run_started_mono else ""
            prefix = "Done" if is_ok else label.title()
            self.status_label.setText(f"{prefix} · {dur}" if dur else f"{prefix} · {summary[:90]}")

        if self._mon_available and self._run_id:
            self.pdf_report_btn.setEnabled(True)
            self.pdf_report_btn.setText("Download report.pdf")

        # Auto-collapse when run finishes
        self.set_expanded(False, persist=False)

    def _add_diff_payload(self, raw_json: str) -> None:
        try:
            payload = json.loads(raw_json)
        except (TypeError, ValueError):
            return
        rel = str(payload.get("path") or "file")
        added = int(payload.get("added") or 0)
        removed = int(payload.get("removed") or 0)
        diff_text = str(payload.get("diff") or "")
        self._total_added += added
        self._total_removed += removed
        if rel not in self._changed_files:
            self._changed_files.append(rel)

        self.stats_label.setText(
            f"+{self._total_added} −{self._total_removed} · {len(self._changed_files)} file(s)"
        )
        self.diff_tab_btn.setText(f"Diff ({len(self._changed_files)})")

        theme = self._theme
        accent = theme.accent if theme else "#4f8cff"
        accent_alt = theme.accent_alt if theme else "#79c0ff"
        success = theme.success if theme else "#3fb950"
        danger = theme.danger if theme else "#f85149"
        muted = "#8b93a5"

        self._append_colored_line(
            self.diff_view,
            f"=== {rel} (+{added} −{removed}) ===",
            accent,
            bold=True,
        )
        for line in diff_text.splitlines():
            if line.startswith(("--- ", "+++ ")):
                continue
            if line.startswith("@@"):
                self._append_colored_line(self.diff_view, line, accent_alt, bold=True)
            elif line.startswith("+"):
                self._append_colored_line(self.diff_view, line, success, bg="#0D2B22")
            elif line.startswith("-"):
                self._append_colored_line(self.diff_view, line, danger, bg="#2E1218")
            else:
                self._append_colored_line(self.diff_view, line, muted)
        self._append_colored_line(self.diff_view, "", muted)

        self.setVisible(True)
        self.select_tab("diff", auto_expand=True)

    @staticmethod
    def _append_colored_line(edit: QTextEdit, text: str, fg: str, *, bold: bool = False, bg: str = "") -> None:
        bar = edit.verticalScrollBar()
        at_bottom = bar.value() >= max(0, bar.maximum() - 4)
        cursor = QTextCursor(edit.document())
        cursor.movePosition(QTextCursor.End)
        fmt = QTextCharFormat()
        fmt.setForeground(QColor(fg))
        if bold:
            fmt.setFontWeight(QFont.DemiBold)
        if bg:
            fmt.setBackground(QColor(bg))
        if not edit.document().isEmpty():
            cursor.insertBlock()
        cursor.insertText(text, fmt)
        if at_bottom:
            bar.setValue(bar.maximum())
