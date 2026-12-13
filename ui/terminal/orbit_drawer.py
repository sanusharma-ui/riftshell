"""ui/terminal/orbit_drawer.py - Main-screen human-readable Orbit execution timeline & code-diff drawer.

Displayed directly on the main terminal screen (never inside OrbitPanel) so every
AI decision, model selection, tool invocation, tool call count, duration, and
code diff is visible in real time.
"""
from __future__ import annotations

import html
import json
import re
from time import perf_counter
from typing import Any

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QColor, QFont, QTextCharFormat, QTextCursor, QTextOption
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QPushButton,
    QStackedWidget,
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


class OrbitActivityDrawer(QFrame):
    """Collapsible main-screen HUD inside TerminalSession showing live AI decisions, tool calls, counts, and diffs."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("orbitActivityDrawer")
        self._expanded = False
        self._active_tab = "activity"
        self._total_added = 0
        self._total_removed = 0
        self._changed_files: list[str] = []
        self._theme = None
        self._run_id: str = ""
        self._run_started_mono: float | None = None
        self._run_active: bool = False
        self._telemetry_snapshot: dict[str, Any] | None = None
        self._has_structured_telemetry: bool = False

        self.phase_pill = QLabel("ORBIT")
        self.phase_pill.setObjectName("approvalBadge")

        self.status_label = QLabel("Ready")
        self.status_label.setObjectName("approvalDetail")
        self.status_label.setWordWrap(False)

        self.stats_label = QLabel("")
        self.stats_label.setObjectName("sessionPath")
        self.stats_label.setVisible(False)

        self.activity_tab_btn = QPushButton("Steps")
        self.activity_tab_btn.setObjectName("inlinePaletteBtn")
        self.activity_tab_btn.setCheckable(True)
        self.activity_tab_btn.setChecked(True)
        self.activity_tab_btn.setCursor(Qt.PointingHandCursor)

        self.tools_tab_btn = QPushButton("Tools (0)")
        self.tools_tab_btn.setObjectName("inlinePaletteBtn")
        self.tools_tab_btn.setCheckable(True)
        self.tools_tab_btn.setCursor(Qt.PointingHandCursor)

        self.diff_tab_btn = QPushButton("Diff (0)")
        self.diff_tab_btn.setObjectName("inlinePaletteBtn")
        self.diff_tab_btn.setCheckable(True)
        self.diff_tab_btn.setCursor(Qt.PointingHandCursor)

        mon_available = _temp_monitor() is not None
        self.web_panel_btn = QPushButton("Web Panel")
        self.web_panel_btn.setObjectName("inlinePaletteBtn")
        self.web_panel_btn.setCursor(Qt.PointingHandCursor)
        self.web_panel_btn.setToolTip("Open temporary live Web Control Panel in browser")
        self.web_panel_btn.setVisible(mon_available)

        self.pdf_report_btn = QPushButton("PDF Report")
        self.pdf_report_btn.setObjectName("inlinePaletteBtn")
        self.pdf_report_btn.setCursor(Qt.PointingHandCursor)
        self.pdf_report_btn.setToolTip("Download in-memory diagnostic report.pdf from the web panel")
        self.pdf_report_btn.setEnabled(False)
        self.pdf_report_btn.setVisible(mon_available)

        self.toggle_btn = QPushButton("▸ Expand")
        self.toggle_btn.setObjectName("inlinePaletteBtn")
        self.toggle_btn.setCursor(Qt.PointingHandCursor)
        self.toggle_btn.setToolTip("Expand or collapse live Orbit execution details")

        self.hide_btn = QPushButton("✕")
        self.hide_btn.setObjectName("inlinePaletteBtn")
        self.hide_btn.setFixedWidth(28)
        self.hide_btn.setCursor(Qt.PointingHandCursor)
        self.hide_btn.setToolTip("Hide this drawer")

        header = QHBoxLayout()
        header.setContentsMargins(10, 6, 8, 4)
        header.setSpacing(6)
        header.addWidget(self.phase_pill)
        header.addWidget(self.status_label, 1)
        header.addWidget(self.stats_label)
        header.addWidget(self.activity_tab_btn)
        header.addWidget(self.tools_tab_btn)
        header.addWidget(self.diff_tab_btn)
        header.addWidget(self.web_panel_btn)
        header.addWidget(self.pdf_report_btn)
        header.addWidget(self.toggle_btn)
        header.addWidget(self.hide_btn)

        # Live compact telemetry summary bar (Provider/Model, LLM turns, Tool Call Counts)
        self.meta_strip = QLabel("")
        self.meta_strip.setObjectName("sessionPath")
        self.meta_strip.setWordWrap(True)
        self.meta_strip.setContentsMargins(12, 0, 12, 4)
        self.meta_strip.setVisible(False)

        self.activity_view = QTextEdit()
        self.activity_view.setReadOnly(True)
        self.activity_view.setObjectName("terminalOutput")
        self.activity_view.setLineWrapMode(QTextEdit.WidgetWidth)
        self.activity_view.setWordWrapMode(QTextOption.WrapAtWordBoundaryOrAnywhere)
        self.activity_view.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.activity_view.document().setMaximumBlockCount(600)

        self.tools_view = QTextEdit()
        self.tools_view.setReadOnly(True)
        self.tools_view.setObjectName("terminalOutput")
        self.tools_view.setLineWrapMode(QTextEdit.WidgetWidth)
        self.tools_view.setWordWrapMode(QTextOption.WrapAtWordBoundaryOrAnywhere)
        self.tools_view.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)

        self.diff_view = QTextEdit()
        self.diff_view.setReadOnly(True)
        self.diff_view.setObjectName("terminalOutput")
        self.diff_view.setLineWrapMode(QTextEdit.NoWrap)
        self.diff_view.document().setMaximumBlockCount(2000)

        self.stack = QStackedWidget()
        self.stack.addWidget(self.activity_view)
        self.stack.addWidget(self.tools_view)
        self.stack.addWidget(self.diff_view)

        self.body = QWidget()
        body_layout = QVBoxLayout(self.body)
        body_layout.setContentsMargins(8, 0, 8, 8)
        body_layout.setSpacing(4)
        body_layout.addWidget(self.stack)
        self.body.setMinimumHeight(190)
        self.body.setMaximumHeight(320)
        self.body.setVisible(False)

        self.progress_bar = QProgressBar()
        self.progress_bar.setObjectName("orbitStepProgress")
        self.progress_bar.setTextVisible(False)
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.setFixedHeight(4)

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        root.addLayout(header)
        root.addWidget(self.meta_strip)
        root.addWidget(self.progress_bar)
        root.addWidget(self.body)

        self._elapsed_timer = QTimer(self)
        self._elapsed_timer.setInterval(1000)
        self._elapsed_timer.timeout.connect(self._tick_elapsed)

        self.activity_tab_btn.clicked.connect(lambda: self.select_tab("activity"))
        self.tools_tab_btn.clicked.connect(lambda: self.select_tab("tools"))
        self.diff_tab_btn.clicked.connect(lambda: self.select_tab("diff"))
        self.web_panel_btn.clicked.connect(self._open_web_panel)
        self.pdf_report_btn.clicked.connect(self._open_pdf_report)
        self.toggle_btn.clicked.connect(self.toggle_expanded)
        self.hide_btn.clicked.connect(self._hide_drawer)
        self.setVisible(False)

    @property
    def is_expanded(self) -> bool:
        return self._expanded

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

    def apply_theme(self, theme, font: QFont) -> None:
        self._theme = theme
        self.activity_view.setFont(font)
        self.tools_view.setFont(font)
        self.diff_view.setFont(font)
        bg = theme.panel if theme.panel != "transparent" else "#1E2127"
        self.setStyleSheet(
            f"QFrame#orbitActivityDrawer {{"
            f"background-color: {bg};"
            f"border: 1px solid {theme.panelBorder};"
            f"border-radius: 10px;"
            f"}}"
        )
        if self._telemetry_snapshot is not None:
            self._render_telemetry_views(self._telemetry_snapshot)

    def reset_run(self, headline: str = "Working…") -> None:
        self._total_added = 0
        self._total_removed = 0
        self._changed_files.clear()
        self._telemetry_snapshot = None
        self._has_structured_telemetry = False
        self._run_id = ""
        self._run_started_mono = perf_counter()
        self._run_active = True
        self.activity_view.clear()
        self.tools_view.clear()
        self.diff_view.clear()
        self.stats_label.setText("")
        self.stats_label.setVisible(False)
        self.meta_strip.setText("")
        self.meta_strip.setVisible(False)
        self.tools_tab_btn.setText("Tools (0)")
        self.diff_tab_btn.setText("Diff (0)")
        self.pdf_report_btn.setEnabled(False)
        self.phase_pill.setText("WORKING")
        self.status_label.setText(headline[:120])
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(10)
        self.progress_bar.setVisible(True)
        self._elapsed_timer.start()
        self.select_tab("activity")
        self.set_expanded(True)
        self.setVisible(True)

    def _tick_elapsed(self) -> None:
        if not self._run_active or self._run_started_mono is None:
            self._elapsed_timer.stop()
            return
        if self._telemetry_snapshot is not None:
            elapsed = (perf_counter() - self._run_started_mono) * 1000.0
            step_count = len(self._telemetry_snapshot.get("events") or ())
            cur_act = str(self._telemetry_snapshot.get("current_activity") or "Working...")
            self.status_label.setText(f"Running {step_count} step(s) · {_fmt_duration(elapsed)} — {cur_act}"[:140])

    def set_stream_status(self, text: str) -> None:
        if text:
            self.status_label.setText(text[:130])
            self.setVisible(True)

    def set_expanded(self, expanded: bool) -> None:
        self._expanded = bool(expanded)
        self.body.setVisible(self._expanded)
        self.toggle_btn.setText("▾ Collapse" if self._expanded else "▸ Expand")

    def toggle_expanded(self) -> None:
        self.set_expanded(not self._expanded)

    def _hide_drawer(self) -> None:
        self.set_expanded(False)
        self.setVisible(False)

    def select_tab(self, tab: str) -> None:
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
        if not self._expanded:
            self.set_expanded(True)

    def sync_telemetry(self, snapshot: dict[str, Any]) -> None:
        """Render rich structured live telemetry directly onto the main screen drawer."""
        if not isinstance(snapshot, dict):
            return
        self._telemetry_snapshot = snapshot
        self._has_structured_telemetry = True
        self._run_id = str(snapshot.get("run_id") or "")
        status = str(snapshot.get("status") or "running").lower()
        self._run_active = status == "running"
        if self._run_active:
            if self._run_started_mono is None:
                self._run_started_mono = perf_counter() - float(snapshot.get("duration_ms") or 0.0) / 1000.0
            if not self._elapsed_timer.isActive():
                self._elapsed_timer.start()
        else:
            self._elapsed_timer.stop()

        if self.isHidden():
            self.setVisible(True)
            self.set_expanded(True)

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
        dur_txt = str(snapshot.get("duration_text") or _fmt_duration(snapshot.get("duration_ms") or 0))
        if status == "running":
            cur = str(snapshot.get("current_activity") or "Thinking...")
            self.status_label.setText(f"Running {len(events)} step(s) · {dur_txt} — {cur}"[:140])
            prog = min(92, max(12, 12 + len(events) * 6))
            self.progress_bar.setRange(0, 100)
            self.progress_bar.setValue(prog)
        elif status == "awaiting_approval":
            self.status_label.setText(f"Paused for approval · {len(events)} step(s) in {dur_txt}"[:140])
            self.progress_bar.setValue(85)
        else:
            verb = "Completed" if status == "completed" else status.title()
            self.status_label.setText(f"{verb} {len(events)} step(s) in {dur_txt}"[:140])
            self.progress_bar.setValue(100)

        total_tools = int(snapshot.get("total_tool_calls") or 0)
        self.tools_tab_btn.setText(f"Tools ({total_tools})")

        # Enable direct in-memory PDF download button as soon as run has data / completes
        if self.pdf_report_btn.isVisible():
            self.pdf_report_btn.setEnabled(bool(self._run_id))
            if status != "running":
                self.pdf_report_btn.setText("Download report.pdf")
            else:
                self.pdf_report_btn.setText("PDF Snapshot")

        # Update compact live telemetry bar (active provider/model, LLM turns, tool counts)
        meta_parts: list[str] = []
        prov = str(snapshot.get("active_provider") or "").strip()
        model = str(snapshot.get("active_model") or "").strip()
        if prov or model:
            meta_parts.append(f"Model: {prov.title() if prov else 'Local'} ({model or 'default'})")
        llm_calls = int(snapshot.get("llm_call_count") or 0)
        if llm_calls:
            meta_parts.append(f"LLM: {llm_calls}")
        tool_stats = snapshot.get("tool_stats") or {}
        if tool_stats:
            top_tools = [f"{name} ×{st.get('calls', 0)}" for name, st in list(tool_stats.items())[:6]]
            more = f" +{len(tool_stats) - 6}" if len(tool_stats) > 6 else ""
            meta_parts.append(f"Tools ({total_tools}): " + " · ".join(top_tools) + more)
        file_edit = snapshot.get("file_edit_report") or {}
        if status != "running" and file_edit:
            fe_code = str(file_edit.get("status_code") or "not_edited")
            fe_tag = "Applied" if fe_code == "applied" else ("Staged" if fe_code == "staged" else "Not edited")
            meta_parts.append(f"File Edit: {fe_tag}")
        if meta_parts:
            self.meta_strip.setText("   |   ".join(meta_parts))
            self.meta_strip.setVisible(True)

        self._render_telemetry_views(snapshot)

    def _render_telemetry_views(self, snapshot: dict[str, Any]) -> None:
        theme = self._theme
        text_col = theme.text if theme else "#E6EDF3"
        muted_col = theme.textMuted if theme else "#93A1B5"
        accent_col = theme.accent if theme else "#14B88A"
        info_col = theme.accent_alt if theme else "#58A6FF"
        ok_col = theme.success if theme else "#34D399"
        err_col = theme.danger if theme else "#F87171"
        warn_col = "#E3A23B"

        # 1. Human-readable screenshot-style vertical timeline in Steps tab
        events = snapshot.get("events") or []
        rows_html: list[str] = []
        live_thinking = str(snapshot.get("live_thinking") or "")
        if live_thinking:
            escaped = html.escape(live_thinking[-8000:]).replace("\n", "<br>")
            rows_html.append(f'<div style="color:{muted_col}; margin:6px 0;">'
                             f'<b>Thinking</b><br>{escaped}</div>')
        for ev in events:
            st = str(ev.get("status") or "info").lower()
            cat = str(ev.get("category") or "info").lower()
            if st == "error":
                glyph, col = "✕", err_col
            elif cat == "shell":
                glyph, col = "❯", accent_col
            elif cat in {"provider", "thinking"}:
                glyph, col = "◈", info_col
            elif cat == "routing":
                glyph, col = "›", info_col
            elif cat == "file":
                glyph, col = "⚡", accent_col
            elif cat == "approval":
                glyph, col = "△", warn_col
            elif cat == "tool":
                glyph, col = "⚙", accent_col
            elif st == "ok":
                glyph, col = "✓", ok_col
            else:
                glyph, col = "•", muted_col

            title = html.escape(str(ev.get("title") or ""))
            badge = str(ev.get("badge") or "").strip()
            badge_html = (
                f'&nbsp;<span style="background:#10151e; color:#d2b185; '
                f'font-family:Consolas,monospace; padding:1px 5px;">{html.escape(badge)}</span>'
                if badge
                else ""
            )
            tname = str(ev.get("tool_name") or "")
            tidx = ev.get("tool_call_index")
            count_html = (
                f'&nbsp;<span style="color:{info_col}; font-family:Consolas,monospace;">[{html.escape(tname)} #{tidx}]</span>'
                if tname and tidx
                else ""
            )
            dur = str(ev.get("duration_text") or "")
            dur_html = (
                f'&nbsp;<span style="color:{muted_col};">- {html.escape(dur)}</span>'
                if dur
                else (f'&nbsp;<span style="color:{info_col};">running...</span>' if st == "running" else "")
            )
            line_html = (
                f'<div style="margin:3px 0; padding-left:8px; border-left:2px solid #263042;">'
                f'<span style="color:{col}; font-weight:600;">{glyph}</span>&nbsp;&nbsp;'
                f'<span style="color:{text_col};">{title}</span>'
                f'{badge_html}{count_html}{dur_html}'
                f'</div>'
            )
            details = ev.get("details") or {}
            if details.get("thinking_text"):
                t_snip = html.escape(" ".join(str(details["thinking_text"]).split())[:220])
                line_html += (
                    f'<div style="margin:1px 0 3px 22px; color:{muted_col}; font-family:Consolas,monospace;">'
                    f'◌ Thinking: {t_snip}</div>'
                )
            if details.get("decision_summary"):
                d_snip = html.escape(str(details["decision_summary"])[:220])
                line_html += (
                    f'<div style="margin:1px 0 3px 22px; color:{info_col}; font-family:Consolas,monospace;">'
                    f'→ {d_snip}</div>'
                )
            if st == "error" and details.get("error"):
                err_line = html.escape(str(details["error"])[:260])
                line_html += (
                    f'<div style="margin:1px 0 4px 22px; color:{err_col}; font-family:Consolas,monospace;">'
                    f'✕ {err_line}</div>'
                )
            rows_html.append(line_html)

        fail_diag = snapshot.get("failure_diagnosis") or {}
        if fail_diag.get("failed"):
            f_head = html.escape(str(fail_diag.get("headline") or "Execution failed"))
            f_why = html.escape(str(fail_diag.get("why") or ""))
            f_where = html.escape(str(fail_diag.get("where") or ""))
            rows_html.append(
                f'<div style="margin:6px 0 2px; padding:6px 8px; background:#2c1418; '
                f'border-left:3px solid {err_col}; font-family:Consolas,monospace;">'
                f'<div style="color:{err_col}; font-weight:600;">✕ {f_head}</div>'
                f'<div style="color:{text_col}; margin-top:2px;">Why: {f_why}</div>'
                + (f'<div style="color:{warn_col}; margin-top:2px;">Where: {f_where}</div>' if f_where else "")
                + '</div>'
            )

        bar = self.activity_view.verticalScrollBar()
        at_bottom = bar.value() >= max(0, bar.maximum() - 8)
        self.activity_view.setHtml("".join(rows_html) if rows_html else f'<span style="color:{muted_col};">Starting…</span>')
        if at_bottom:
            bar.setValue(bar.maximum())

        # 2. Live Tool Usage & Diagnostics breakdown in Tools tab
        tool_stats = snapshot.get("tool_stats") or {}
        tool_lines: list[str] = []
        if fail_diag.get("failed"):
            f_why = html.escape(str(fail_diag.get("why") or ""))
            f_where = html.escape(str(fail_diag.get("where") or ""))
            tool_lines.append(
                f'<div style="margin-bottom:8px; padding:6px 8px; background:#2c1418; '
                f'border-left:3px solid {err_col}; font-family:Consolas,monospace;">'
                f'<span style="color:{err_col}; font-weight:600;">Root Cause:</span> '
                f'<span style="color:{text_col};">{f_why}</span>'
                + (f'<br><span style="color:{warn_col};">Where: {f_where}</span>' if f_where else "")
                + '</div>'
            )
        if tool_stats:
            tool_lines.append(
                f'<div style="color:{accent_col}; font-weight:600; margin-bottom:6px;">'
                f'Tool Usage Summary ({snapshot.get("total_tool_calls", 0)} total calls · '
                f'{snapshot.get("total_tool_failures", 0)} failed)</div>'
            )
            for name, st in tool_stats.items():
                calls = st.get("calls", 0)
                ok = st.get("succeeded", 0)
                fail = st.get("failed", 0)
                skip = st.get("skipped", 0)
                tot = html.escape(str(st.get("total_text") or "0ms"))
                avg = html.escape(str(st.get("avg_text") or "0ms"))
                last_b = html.escape(str(st.get("last_badge") or ""))
                fail_html = f' <span style="color:{err_col};">({fail} failed)</span>' if fail else ""
                skip_html = f' <span style="color:{warn_col};">({skip} skipped)</span>' if skip else ""
                tool_lines.append(
                    f'<div style="margin:3px 0; font-family:Consolas,monospace;">'
                    f'<span style="color:{text_col}; font-weight:600;">⚙ {html.escape(name)}</span>'
                    f' &nbsp;×<b>{calls}</b> &nbsp;·&nbsp; '
                    f'<span style="color:{ok_col};">{ok} ok</span>{fail_html}{skip_html}'
                    f' &nbsp;·&nbsp; <span style="color:{muted_col};">total {tot} (avg {avg})</span>'
                    + (f'<br><span style="color:{muted_col};">&nbsp;&nbsp;&nbsp;last: {last_b}</span>' if last_b else "")
                    + "</div>"
                )
        else:
            tool_lines.append(f'<div style="color:{muted_col};">No tools called yet in this run.</div>')

        prov_calls = snapshot.get("provider_calls") or []
        if prov_calls:
            tool_lines.append(
                f'<div style="color:{info_col}; font-weight:600; margin-top:10px; margin-bottom:4px;">'
                f'LLM Turns ({len(prov_calls)})</div>'
            )
            for pc in prov_calls:
                p_lbl = html.escape(f"#{pc.get('index')} {pc.get('provider', '')} ({pc.get('model', '')})")
                p_dur = html.escape(str(pc.get("duration_text") or "0ms"))
                p_out = html.escape(str(pc.get("outcome") or ""))
                p_tok = int(pc.get("estimated_prompt_tokens") or 0)
                p_dec = html.escape(str(pc.get("decision_summary") or "")[:180])
                p_thk = html.escape(" ".join(str(pc.get("thinking_preview") or "").split())[:180])
                tool_lines.append(
                    f'<div style="margin:3px 0; font-family:Consolas,monospace; color:{muted_col};">'
                    f'◈ <span style="color:{text_col};">{p_lbl}</span> · ~{p_tok} tok · {p_dur} · {p_out}'
                    + (f'<br>&nbsp;&nbsp;<span style="color:{muted_col};">◌ {p_thk}</span>' if p_thk else "")
                    + (f'<br>&nbsp;&nbsp;<span style="color:{info_col};">→ {p_dec}</span>' if p_dec else "")
                    + '</div>'
                )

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

        if kind != "time":
            self.status_label.setText(plain_clean[:120])

        # When structured telemetry is actively rendering the Steps tab, avoid duplicating raw lines
        if self._has_structured_telemetry:
            return

        theme = self._theme
        color = (
            theme.accent if kind in {"phase", "step", "plan"} and theme
            else theme.success if kind in {"ok", "write"} and theme
            else theme.accent_alt if kind == "patch" and theme
            else theme.danger if kind in {"error", "warn"} and theme
            else theme.textMuted if theme
            else "#CBD5E1"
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
        self.phase_pill.setText(label)
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(100)
        if summary:
            self.status_label.setText(summary[:120])
        if self.pdf_report_btn.isVisible() and self._run_id:
            self.pdf_report_btn.setEnabled(True)
            self.pdf_report_btn.setText("Download report.pdf")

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
        self.stats_label.setVisible(True)
        self.diff_tab_btn.setText(f"Diff ({len(self._changed_files)})")

        theme = self._theme
        accent = theme.accent if theme else "#14B88A"
        accent_alt = theme.accent_alt if theme else "#38BDF8"
        success = theme.success if theme else "#34D399"
        danger = theme.danger if theme else "#F87171"
        muted = theme.textMuted if theme else "#94A3B8"
        text_col = theme.text if theme else "#E2E8F0"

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
                self._append_colored_line(self.diff_view, line, muted or text_col)
        self._append_colored_line(self.diff_view, "", muted)

        # Auto-expand the collapsible diff window so added/deleted code is immediately inspectable.
        self.setVisible(True)
        self.select_tab("diff")
        self.set_expanded(True)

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
