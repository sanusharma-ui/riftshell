"""ui/terminal/orbit_drawer.py - Collapsible main-screen Orbit activity & code-diff window."""
from __future__ import annotations

import json
import re

from PySide6.QtCore import Qt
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


class OrbitActivityDrawer(QFrame):
    """Collapsible HUD drawer inside TerminalSession showing live Orbit work and +/- code diffs."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("orbitActivityDrawer")
        self._expanded = False
        self._active_tab = "activity"
        self._total_added = 0
        self._total_removed = 0
        self._changed_files: list[str] = []
        self._theme = None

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

        self.diff_tab_btn = QPushButton("Diff (0)")
        self.diff_tab_btn.setObjectName("inlinePaletteBtn")
        self.diff_tab_btn.setCheckable(True)
        self.diff_tab_btn.setCursor(Qt.PointingHandCursor)

        self.toggle_btn = QPushButton("▸ Expand")
        self.toggle_btn.setObjectName("inlinePaletteBtn")
        self.toggle_btn.setCursor(Qt.PointingHandCursor)
        self.toggle_btn.setToolTip("Expand or collapse Orbit activity and code diffs")

        self.hide_btn = QPushButton("✕")
        self.hide_btn.setObjectName("inlinePaletteBtn")
        self.hide_btn.setFixedWidth(28)
        self.hide_btn.setCursor(Qt.PointingHandCursor)
        self.hide_btn.setToolTip("Hide this drawer")

        header = QHBoxLayout()
        header.setContentsMargins(10, 6, 8, 6)
        header.setSpacing(8)
        header.addWidget(self.phase_pill)
        header.addWidget(self.status_label, 1)
        header.addWidget(self.stats_label)
        header.addWidget(self.activity_tab_btn)
        header.addWidget(self.diff_tab_btn)
        header.addWidget(self.toggle_btn)
        header.addWidget(self.hide_btn)

        self.activity_view = QTextEdit()
        self.activity_view.setReadOnly(True)
        self.activity_view.setObjectName("terminalOutput")
        self.activity_view.setLineWrapMode(QTextEdit.WidgetWidth)
        self.activity_view.setWordWrapMode(QTextOption.WrapAtWordBoundaryOrAnywhere)
        self.activity_view.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.activity_view.document().setMaximumBlockCount(400)

        self.diff_view = QTextEdit()
        self.diff_view.setReadOnly(True)
        self.diff_view.setObjectName("terminalOutput")
        self.diff_view.setLineWrapMode(QTextEdit.NoWrap)
        self.diff_view.document().setMaximumBlockCount(2000)

        self.stack = QStackedWidget()
        self.stack.addWidget(self.activity_view)
        self.stack.addWidget(self.diff_view)

        self.body = QWidget()
        body_layout = QVBoxLayout(self.body)
        body_layout.setContentsMargins(8, 0, 8, 8)
        body_layout.setSpacing(4)
        body_layout.addWidget(self.stack)
        self.body.setMinimumHeight(170)
        self.body.setMaximumHeight(260)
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
        root.addWidget(self.progress_bar)
        root.addWidget(self.body)

        self.activity_tab_btn.clicked.connect(lambda: self.select_tab("activity"))
        self.diff_tab_btn.clicked.connect(lambda: self.select_tab("diff"))
        self.toggle_btn.clicked.connect(self.toggle_expanded)
        self.hide_btn.clicked.connect(self._hide_drawer)
        self.setVisible(False)

    @property
    def is_expanded(self) -> bool:
        return self._expanded

    def apply_theme(self, theme, font: QFont) -> None:
        self._theme = theme
        self.activity_view.setFont(font)
        self.diff_view.setFont(font)
        bg = theme.panel if theme.panel != "transparent" else "#1E2127"
        self.setStyleSheet(
            f"QFrame#orbitActivityDrawer {{"
            f"background-color: {bg};"
            f"border: 1px solid {theme.panelBorder};"
            f"border-radius: 10px;"
            f"}}"
        )

    def reset_run(self, headline: str = "Working…") -> None:
        self._total_added = 0
        self._total_removed = 0
        self._changed_files.clear()
        self.activity_view.clear()
        self.diff_view.clear()
        self.stats_label.setText("")
        self.stats_label.setVisible(False)
        self.diff_tab_btn.setText("Diff (0)")
        self.phase_pill.setText("WORKING")
        self.status_label.setText(headline[:120])
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(10)
        self.progress_bar.setVisible(True)
        self.select_tab("activity")
        self.set_expanded(True)
        self.setVisible(True)

    def set_stream_status(self, text: str) -> None:
        if text:
            self.status_label.setText(text[:120])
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
        self._active_tab = "diff" if tab == "diff" else "activity"
        is_diff = self._active_tab == "diff"
        self.stack.setCurrentWidget(self.diff_view if is_diff else self.activity_view)
        self.activity_tab_btn.setChecked(not is_diff)
        self.diff_tab_btn.setChecked(is_diff)
        if not self._expanded:
            self.set_expanded(True)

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
        # Strip leading duplicate glyph if caller already prefixed one (e.g. "› main.py")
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
        self.phase_pill.setText(label)
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(100)
        if summary:
            self.status_label.setText(summary[:120])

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
