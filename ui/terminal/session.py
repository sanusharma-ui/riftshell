"""ui/terminal/session.py - Unified single-input TerminalSession and CommandInput."""
from __future__ import annotations

import os
import re
from pathlib import Path
from time import perf_counter

from PySide6.QtCore import (
    QEasingCurve,
    QPoint,
    QPointF,
    QRectF,
    QSettings,
    QSize,
    QStringListModel,
    Qt,
    QThread,
    QVariantAnimation,
    Signal,
)
from PySide6.QtGui import (
    QBrush,
    QColor,
    QFont,
    QFontMetrics,
    QIcon,
    QPainter,
    QPainterPath,
    QPalette,
    QPen,
    QPixmap,
    QTextCursor,
    QTextOption,
)
from PySide6.QtWidgets import (
    QApplication,
    QCompleter,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSizePolicy,
    QSpacerItem,
    QStackedWidget,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from ai.desktop_settings import load_mode_preferences, resolve_active_workspace_root
from ai.provider_runtime import PROVIDER_RUNTIME
from ai.safety import SafetyPolicy
from core.base import CommandResult
from core.command_blocks import build_command_badge
from core.native_terminal import native_dependency_error
from core.shell import Shell
from core.slash_commands import SLASH_ROUTER, SlashContext, slash_completion_names
from ui.input_router import ORBIT_ALIASES, is_orbit_prefix, is_slash_prefix, route_input
from ui.terminal.approval_bar import OrbitApprovalBar
from ui.terminal.orbit_drawer import OrbitActivityDrawer
from ui.terminal_output import TerminalOutput
from ui.themes import build_stylesheet, get_theme
from ui.widgets import HeroLogoWidget, HUDFrame, _mw_attr


def _resolve_hero_greeting() -> str:
    """Return a clean, universal hero headline without leaking OS/git handles."""
    try:
        custom = QSettings("RiftShell", "RiftShell").value("appearance/display_name", "", type=str).strip()
        if custom:
            return f"What are we building, {custom}?"
    except Exception:
        pass
    return "What are we building today?"


def _fast_git_branch(cwd: Path) -> str:
    cur = Path(cwd).resolve(strict=False)
    for candidate in (cur, *list(cur.parents)[:3]):
        head = candidate / ".git" / "HEAD"
        if head.is_file():
            try:
                raw = head.read_text(encoding="utf-8", errors="replace").strip()
                if raw.startswith("ref: refs/heads/"):
                    return raw[len("ref: refs/heads/"):].strip()
                return raw[:7]
            except OSError:
                return ""
    return ""


def _composer_icon(kind: str, color_hex: str = "#aeb6c6", size: int = 16) -> QIcon:
    """Render crisp HiDPI vector icons for the floating chat composer."""
    pix = QPixmap(size * 2, size * 2)
    pix.fill(Qt.transparent)
    p = QPainter(pix)
    p.setRenderHint(QPainter.Antialiasing, True)
    p.scale(2.0, 2.0)

    c = QColor(color_hex)
    pen = QPen(c, 1.55, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)
    p.setPen(pen)
    p.setBrush(Qt.NoBrush)
    cx = size / 2.0
    cy = size / 2.0

    if kind == "plus":
        r = size * 0.28
        p.drawLine(QPointF(cx, cy - r), QPointF(cx, cy + r))
        p.drawLine(QPointF(cx - r, cy), QPointF(cx + r, cy))
    elif kind == "agent":
        r = size * 0.30
        path = QPainterPath()
        path.moveTo(cx, cy - r)
        path.lineTo(cx + r, cy)
        path.lineTo(cx, cy + r)
        path.lineTo(cx - r, cy)
        path.closeSubpath()
        p.drawPath(path)
    elif kind == "folder":
        s = size / 16.0
        path = QPainterPath()
        path.moveTo(2.4 * s, 4.4 * s)
        path.lineTo(6.4 * s, 4.4 * s)
        path.lineTo(7.8 * s, 5.8 * s)
        path.lineTo(13.6 * s, 5.8 * s)
        path.lineTo(13.6 * s, 12.2 * s)
        path.lineTo(2.4 * s, 12.2 * s)
        path.closeSubpath()
        p.drawPath(path)
    elif kind == "git_branch":
        s = size / 16.0
        p.drawEllipse(QPointF(5.0 * s, 3.8 * s), 1.6 * s, 1.6 * s)
        p.drawEllipse(QPointF(5.0 * s, 12.2 * s), 1.6 * s, 1.6 * s)
        p.drawEllipse(QPointF(11.4 * s, 6.2 * s), 1.6 * s, 1.6 * s)
        p.drawLine(QPointF(5.0 * s, 5.4 * s), QPointF(5.0 * s, 10.6 * s))
        branch = QPainterPath()
        branch.moveTo(11.4 * s, 7.8 * s)
        branch.cubicTo(11.4 * s, 10.2 * s, 5.0 * s, 9.2 * s, 5.0 * s, 10.6 * s)
        p.drawPath(branch)
    elif kind == "model":
        s = size / 16.0
        p.drawRoundedRect(QRectF(4.2 * s, 4.2 * s, 7.6 * s, 7.6 * s), 1.8 * s, 1.8 * s)
        p.setBrush(QBrush(c))
        p.drawEllipse(QPointF(8.0 * s, 8.0 * s), 1.1 * s, 1.1 * s)
    elif kind == "send_arrow":
        pen_arrow = QPen(c, 1.9, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)
        p.setPen(pen_arrow)
        s = size / 16.0
        p.drawLine(QPointF(8.0 * s, 12.4 * s), QPointF(8.0 * s, 3.8 * s))
        path = QPainterPath()
        path.moveTo(4.2 * s, 7.4 * s)
        path.lineTo(8.0 * s, 3.6 * s)
        path.lineTo(11.8 * s, 7.4 * s)
        p.drawPath(path)
    elif kind == "stop_square":
        p.setPen(Qt.NoPen)
        p.setBrush(QBrush(c))
        s = size / 16.0
        p.drawRoundedRect(QRectF(4.4 * s, 4.4 * s, 7.2 * s, 7.2 * s), 1.6 * s, 1.6 * s)

    p.end()
    return QIcon(pix)


def _truncate_text(text: str, max_len: int) -> str:
    if len(text) <= max_len:
        return text
    return text[: max(1, max_len - 1)].rstrip() + "…"


def _resolve_active_model(preferences: dict) -> tuple[str, str]:
    """Return (short_display_name, full_tooltip_label) for the active AI model."""
    provider = str(preferences.get("ai_provider", "auto") or "auto").strip().lower()
    mapping = {
        "nvidia": ("NVIDIA", str(preferences.get("nvidia_model", "") or "").strip()),
        "openai": ("OpenAI", str(preferences.get("openai_model", "") or "").strip()),
        "groq": ("Groq", str(preferences.get("groq_model", "") or "").strip()),
        "ollama": ("Ollama", str(preferences.get("ollama_model", "") or "").strip()),
        "gemini": ("Gemini", "gemini"),
    }
    if provider in mapping:
        prov_label, raw_model = mapping[provider]
        if raw_model:
            short = raw_model.rsplit("/", 1)[-1]
            return short, f"{prov_label}: {raw_model}"
        return prov_label, f"{prov_label} (default)"
    for key in ("nvidia", "openai", "groq", "ollama"):
        prov_label, raw_model = mapping[key]
        if raw_model:
            short = raw_model.rsplit("/", 1)[-1]
            return short, f"Auto ({prov_label}): {raw_model}"
    return "Auto", "Auto model selection"


class ComposerFrame(QFrame):
    """Floating rounded composer card with smooth 200ms focus-within border & glow ring."""

    width_changed = Signal(int)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("commandDock")
        self._focus_progress = 0.0
        self._accent_color = QColor(90, 140, 255)
        self._bg_color = QColor("#0c0e13")
        self._anim = QVariantAnimation(self)
        self._anim.setDuration(200)
        self._anim.setEasingCurve(QEasingCurve.OutCubic)
        self._anim.valueChanged.connect(self._on_anim_value)
        if app := QApplication.instance():
            app.focusChanged.connect(self._on_focus_changed)

    def set_accent_color(self, color_hex: str) -> None:
        c = QColor(color_hex)
        if c.isValid():
            self._accent_color = c
            self.update()

    def _on_anim_value(self, value) -> None:
        self._focus_progress = float(value)
        self.update()

    def _on_focus_changed(self, _old, new) -> None:
        focused = new is not None and (new is self or self.isAncestorOf(new))
        target = 1.0 if focused else 0.0
        if abs(self._focus_progress - target) < 0.001 and self._anim.state() != QVariantAnimation.Running:
            return
        self._anim.stop()
        self._anim.setStartValue(self._focus_progress)
        self._anim.setEndValue(target)
        self._anim.start()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self.width_changed.emit(self.width())

    def paintEvent(self, event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)

        t = self._focus_progress
        orbit_active = bool(self.property("orbitActive"))
        eff_t = max(t, 0.55 if orbit_active else 0.0)

        card_rect = QRectF(self.rect()).adjusted(4.5, 4.5, -4.5, -4.5)
        radius = 16.0

        if eff_t > 0.01:
            glow_color = QColor(
                self._accent_color.red(),
                self._accent_color.green(),
                self._accent_color.blue(),
                int(round(22 * eff_t)),
            )
            glow_pen = QPen(glow_color, 4.0)
            p.setPen(glow_pen)
            p.setBrush(Qt.NoBrush)
            p.drawRoundedRect(card_rect.adjusted(-1.5, -1.5, 1.5, 1.5), radius + 1.5, radius + 1.5)

        p.setPen(Qt.NoPen)
        p.setBrush(QBrush(self._bg_color))
        p.drawRoundedRect(card_rect, radius, radius)

        base_r, base_g, base_b, base_a = 255, 255, 255, 20
        acc_r = self._accent_color.red()
        acc_g = self._accent_color.green()
        acc_b = self._accent_color.blue()
        acc_a = 140
        border_color = QColor(
            int(round(base_r + (acc_r - base_r) * eff_t)),
            int(round(base_g + (acc_g - base_g) * eff_t)),
            int(round(base_b + (acc_b - base_b) * eff_t)),
            int(round(base_a + (acc_a - base_a) * eff_t)),
        )
        p.setPen(QPen(border_color, 1.0))
        p.setBrush(Qt.NoBrush)
        p.drawRoundedRect(card_rect, radius, radius)
        p.end()


class CommandInput(QPlainTextEdit):
    """Auto-growing multiline composer textarea with QLineEdit-compatible API."""

    returnPressed = Signal()

    MIN_LINES = 1
    MAX_LINES = 8

    def __init__(self, parent=None):
        super().__init__(parent)
        self.history: list[str] = []
        self.history_index = 0
        self.command_names: list[str] = []
        self.slash_names: list[str] = list(slash_completion_names())
        self._completer: QCompleter | None = None

        self.setFrameShape(QFrame.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.setWordWrapMode(QTextOption.WrapAtWordBoundaryOrAnywhere)
        self.setTabChangesFocus(False)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.document().setDocumentMargin(2)

        mono = QFont("IBM Plex Mono")
        mono.setPixelSize(14)
        mono.setStyleHint(QFont.Monospace)
        self.setFont(mono)
        self._apply_placeholder_palette()

        self.document().contentsChanged.connect(self._update_height)
        self._update_height()

    def _apply_placeholder_palette(self) -> None:
        pal = self.palette()
        pal.setColor(QPalette.PlaceholderText, QColor(255, 255, 255, 160))
        self.setPalette(pal)

    def setFont(self, font: QFont) -> None:
        super().setFont(font)
        self._update_height()

    def text(self) -> str:
        return self.toPlainText()

    def setText(self, text: str) -> None:
        self.setPlainText(text)
        self.setCursorPosition(len(text))
        self._update_height()

    def setCursorPosition(self, pos: int) -> None:
        cursor = self.textCursor()
        clamped = max(0, min(pos, len(self.toPlainText())))
        cursor.setPosition(clamped)
        self.setTextCursor(cursor)

    def setCompleter(self, completer: QCompleter | None) -> None:
        if self._completer is not None:
            try:
                self._completer.activated.disconnect(self._insert_completion)
            except Exception:
                pass
        self._completer = completer
        if completer is not None:
            completer.setWidget(self)
            completer.setCompletionMode(QCompleter.PopupCompletion)
            completer.activated.connect(self._insert_completion)

    def completer(self) -> QCompleter | None:
        return self._completer

    def _insert_completion(self, completion: str) -> None:
        text = self.text()
        parts = text.split(maxsplit=1)
        rest = f" {parts[1]}" if len(parts) > 1 else ""
        suffix = " " if completion.startswith("@") and not rest else ""
        self.setText(completion + rest + suffix)

    def _update_height(self) -> None:
        fm = QFontMetrics(self.font())
        line_h = max(20, fm.lineSpacing())
        doc_lines = max(1, int(round(self.document().size().height())))
        visible_lines = max(self.MIN_LINES, min(self.MAX_LINES, doc_lines))
        margins = self.contentsMargins()
        target_h = int(visible_lines * line_h + margins.top() + margins.bottom() + 10)
        if self.height() != target_h or self.minimumHeight() != target_h:
            self.setFixedHeight(target_h)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._update_height()

    def set_history(self, history: list[str]):
        self.history = history[:]
        self.history_index = len(self.history)

    def set_completion_items(self, items: list[str]):
        merged = {item.lower() for item in items}
        merged.update(ORBIT_ALIASES)
        merged.update(self.slash_names)
        self.command_names = sorted(merged)

    def _complete_current_command(self) -> bool:
        text = self.text()
        if not text.strip():
            return False
        parts = text.split(maxsplit=1)
        prefix = parts[0]
        rest = f" {parts[1]}" if len(parts) > 1 else ""
        if prefix.startswith("@"):
            orbit_matches = [alias for alias in ORBIT_ALIASES if alias.startswith(prefix.lower())]
            if orbit_matches:
                chosen = orbit_matches[0]
                completed = f"{chosen}{rest}" if rest else f"{chosen} "
                self.setText(completed)
                self.setCursorPosition(len(chosen) + (0 if rest else 1))
                return True
        if prefix.startswith("/"):
            slash_matches = [cmd for cmd in self.slash_names if cmd.startswith(prefix.lower())]
            if slash_matches:
                chosen = slash_matches[0]
                self.setText(chosen + rest)
                self.setCursorPosition(len(chosen))
                return True
        matches = [name for name in self.command_names if name.startswith(prefix.lower())]
        if not matches:
            return False
        self.setText(matches[0] + rest)
        self.setCursorPosition(len(matches[0]))
        return True

    def keyPressEvent(self, event):
        if self._completer and self._completer.popup().isVisible():
            if event.key() in {Qt.Key_Enter, Qt.Key_Return, Qt.Key_Escape, Qt.Key_Tab, Qt.Key_Backtab}:
                event.ignore()
                return

        if event.key() == Qt.Key_Tab and self._complete_current_command():
            event.accept()
            return

        if event.key() in {Qt.Key_Return, Qt.Key_Enter}:
            if event.modifiers() & Qt.ShiftModifier:
                super().keyPressEvent(event)
                self._update_height()
                return
            self.returnPressed.emit()
            event.accept()
            return

        no_mods = not (event.modifiers() & (Qt.ShiftModifier | Qt.ControlModifier | Qt.AltModifier))
        if event.key() == Qt.Key_Up and no_mods and self.history:
            if self.textCursor().blockNumber() == 0:
                self.history_index = max(0, self.history_index - 1)
                self.setText(self.history[self.history_index])
                event.accept()
                return
        if event.key() == Qt.Key_Down and no_mods and self.history:
            if self.textCursor().blockNumber() == max(0, self.blockCount() - 1):
                self.history_index = min(len(self.history), self.history_index + 1)
                self.setText("" if self.history_index == len(self.history) else self.history[self.history_index])
                event.accept()
                return

        super().keyPressEvent(event)

        if self._completer is not None:
            raw = self.text()
            if "\n" not in raw and raw and " " not in raw and (raw.startswith("@") or raw.startswith("/")):
                self._completer.setCompletionPrefix(raw)
                if self._completer.completionCount() > 0:
                    cr = self.cursorRect()
                    cr.setWidth(
                        max(
                            220,
                            self._completer.popup().sizeHintForColumn(0)
                            + self._completer.popup().verticalScrollBar().sizeHint().width()
                            + 16,
                        )
                    )
                    self._completer.complete(cr)
                else:
                    self._completer.popup().hide()
            else:
                self._completer.popup().hide()


class CommandWorker(QThread):
    result_ready = Signal(object)

    def __init__(self, shell: Shell, command: str, parent=None):
        super().__init__(parent)
        self.shell = shell
        self.command = command

    def run(self):
        self.shell.clear_cancel()
        if self.isInterruptionRequested():
            self.result_ready.emit(CommandResult(output="Command cancelled before execution.", success=False))
            return
        started = perf_counter()
        try:
            result = self.shell.execute_line(self.command)
        except Exception as exc:
            result = CommandResult(output=f"Command failed: {exc}", success=False)
        PROVIDER_RUNTIME.record("execution", elapsed_seconds=perf_counter() - started, success=result.success)
        self.result_ready.emit(result)


class TerminalSession(QWidget):
    session_changed = Signal()
    history_added = Signal(str)
    close_requested = Signal(object)
    command_completed = Signal(str, object)
    orbit_requested = Signal(str)
    orbit_focus_requested = Signal()
    orbit_decision_requested = Signal(str)

    def __init__(self, shell: Shell, title: str, preferences: dict, parent=None):
        super().__init__(parent)
        self.shell, self.title, self.preferences = shell, title, preferences
        self.safety = SafetyPolicy()
        self.worker: CommandWorker | None = None
        self.native = None
        self._active_native = False
        self.active_command = ""
        self.last_command = ""
        self.last_exit_code: int | None = None
        self.last_duration_ms: float | None = None
        self._is_hero_mode = True

        self.name_label = QLabel(title)
        self.name_label.setFont(QFont("Cascadia Code", 10, QFont.Bold))
        self.path_label = QLabel(f"{shell.ctx.cwd}")
        self.path_label.setObjectName("sessionPath")
        self.state_label = QLabel("READY")
        self.state_label.setObjectName("statusPill")

        self.clear_button = QPushButton("Clear")
        self.copy_button = QPushButton("Copy")
        self.copy_button.setToolTip("Copy selected text, or all output")
        self.wrap_button = QPushButton("Wrap")
        self.wrap_button.setObjectName("wrapToggle")
        self.wrap_button.setCheckable(True)
        self.wrap_button.setChecked(True)
        self.wrap_button.setToolTip("Toggle line wrap (default On)")
        self.wrap_button.toggled.connect(self._toggle_wrap)

        self.header = HUDFrame()
        self.header.setObjectName("terminalHeader")
        header_layout = QHBoxLayout(self.header)
        header_layout.setContentsMargins(14, 8, 14, 8)
        header_layout.setSpacing(10)
        session_icon = QLabel(">_")
        session_icon.setObjectName("promptBadge")
        header_layout.addWidget(session_icon)
        header_layout.addWidget(self.name_label)
        header_layout.addWidget(self.path_label, 1)
        header_layout.addWidget(self.clear_button)
        header_layout.addWidget(self.copy_button)
        header_layout.addWidget(self.wrap_button)
        header_layout.addWidget(self.state_label)

        self.console = TerminalOutput()
        self.console.setReadOnly(True)
        self.console.setObjectName("terminalOutput")
        self.console.document().setMaximumBlockCount(5000)
        self.console.setLineWrapMode(QTextEdit.WidgetWidth)
        self.console.setWordWrapMode(QTextOption.WrapAtWordBoundaryOrAnywhere)
        self.console.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.console_stack = QStackedWidget()
        self.console_stack.addWidget(self.console)

        self.input = CommandInput()
        self.input.setObjectName("commandInput")
        self.input.setPlaceholderText("Ask Orbit or run a command... (@orbit, /help)")
        self.input.set_history(shell.ctx.history)
        names = list(ORBIT_ALIASES) + list(slash_completion_names()) + shell.registry.all_names()
        self.input.set_completion_items(names)
        completer = QCompleter(QStringListModel(names, self), self)
        completer.setCaseSensitivity(Qt.CaseInsensitive)
        completer.setFilterMode(Qt.MatchContains)
        completer.setMaxVisibleItems(8)
        completer.popup().setObjectName("commandSuggestions")
        completer.popup().setUniformItemSizes(True)
        self.legacy_completer = completer
        self.input.setCompleter(completer)

        self.orbit_chip = QLabel("◈ ORBIT")
        self.orbit_chip.setObjectName("orbitModeChip")
        self.orbit_chip.setVisible(False)

        input_shell = QFrame()
        input_shell.setObjectName("commandInputShell")
        input_shell_layout = QHBoxLayout(input_shell)
        input_shell_layout.setContentsMargins(0, 0, 0, 0)
        input_shell_layout.setSpacing(6)
        input_shell_layout.addWidget(self.orbit_chip, 0, Qt.AlignTop)
        input_shell_layout.addWidget(self.input, 1)

        # Bottom-row controls inside the floating composer container
        self._composer_compact_level = 0  # 0=wide, 1=medium, 2=narrow (icon-only)
        self._running_state = False
        self._folder_display_name = Path(shell.ctx.cwd).name or str(shell.ctx.cwd)
        self._branch_display_name = ""
        self._model_display_name = "Auto"
        self._model_tooltip = "Active AI model"
        self._agent_mode_label = "Agent"

        self.attach_btn = QPushButton()
        self.attach_btn.setObjectName("composerIconBtn")
        self.attach_btn.setFixedSize(26, 26)
        self.attach_btn.setIcon(_composer_icon("plus", "#aeb6c6", 14))
        self.attach_btn.setIconSize(QSize(14, 14))
        self.attach_btn.setToolTip("Attach file or workspace action")
        self.attach_btn.setCursor(Qt.PointingHandCursor)
        self.attach_btn.clicked.connect(self._show_attach_menu)

        self.agent_mode_chip = QPushButton("Agent ▾")
        self.agent_mode_chip.setObjectName("composerChip")
        self.agent_mode_chip.setIcon(_composer_icon("agent", "#aeb6c6", 13))
        self.agent_mode_chip.setIconSize(QSize(13, 13))
        self.agent_mode_chip.setToolTip("Select Agent / Interactive mode & Orbit profile")
        self.agent_mode_chip.setCursor(Qt.PointingHandCursor)
        self.agent_mode_chip.clicked.connect(self._show_agent_mode_menu)

        self.ctx_project_pill = QPushButton(f"{self._folder_display_name} ▾")
        self.ctx_project_pill.setObjectName("composerChip")
        self.ctx_project_pill.setIcon(_composer_icon("folder", "#aeb6c6", 13))
        self.ctx_project_pill.setIconSize(QSize(13, 13))
        self.ctx_project_pill.setCursor(Qt.PointingHandCursor)
        self.ctx_project_pill.setToolTip("Open a project folder or switch between recent projects")
        self.ctx_project_pill.clicked.connect(self._show_project_menu)

        self.ctx_branch_pill = QPushButton("")
        self.ctx_branch_pill.setObjectName("composerChip")
        self.ctx_branch_pill.setIcon(_composer_icon("git_branch", "#aeb6c6", 13))
        self.ctx_branch_pill.setIconSize(QSize(13, 13))
        self.ctx_branch_pill.setCursor(Qt.PointingHandCursor)
        self.ctx_branch_pill.setToolTip("Active git branch")
        self.ctx_branch_pill.clicked.connect(self._show_branch_menu)
        self.ctx_branch_pill.setVisible(False)

        self.model_chip = QPushButton("Auto ▾")
        self.model_chip.setObjectName("composerChip")
        self.model_chip.setIcon(_composer_icon("model", "#aeb6c6", 13))
        self.model_chip.setIconSize(QSize(13, 13))
        self.model_chip.setCursor(Qt.PointingHandCursor)
        self.model_chip.setToolTip("Switch AI model or provider")
        self.model_chip.clicked.connect(self._show_model_menu)

        self.mode_toggle_frame = QFrame()
        self.mode_toggle_frame.setObjectName("composerSegToggle")
        seg_layout = QHBoxLayout(self.mode_toggle_frame)
        seg_layout.setContentsMargins(2, 2, 2, 2)
        seg_layout.setSpacing(2)
        self.seg_shell_btn = QPushButton("Shell")
        self.seg_shell_btn.setObjectName("composerSegBtn")
        self.seg_shell_btn.setCheckable(True)
        self.seg_shell_btn.setChecked(True)
        self.seg_shell_btn.setCursor(Qt.PointingHandCursor)
        self.seg_shell_btn.setToolTip("Run native shell commands")
        self.seg_shell_btn.clicked.connect(lambda: self._set_input_lane("shell"))
        self.seg_ai_btn = QPushButton("AI")
        self.seg_ai_btn.setObjectName("composerSegBtn")
        self.seg_ai_btn.setCheckable(True)
        self.seg_ai_btn.setChecked(False)
        self.seg_ai_btn.setCursor(Qt.PointingHandCursor)
        self.seg_ai_btn.setToolTip("Ask Orbit AI (@orbit)")
        self.seg_ai_btn.clicked.connect(lambda: self._set_input_lane("ai"))
        seg_layout.addWidget(self.seg_shell_btn)
        seg_layout.addWidget(self.seg_ai_btn)

        self.palette_inline_btn = QPushButton("Ctrl+K")
        self.palette_inline_btn.setObjectName("composerHintBtn")
        self.palette_inline_btn.setToolTip("Open Command Palette (Ctrl+K)")
        self.palette_inline_btn.setCursor(Qt.PointingHandCursor)
        self.palette_inline_btn.clicked.connect(self._open_window_palette)

        self.run_button = QPushButton("")
        self.run_button.setObjectName("composerSendBtn")
        self.run_button.setFixedSize(34, 34)
        self.run_button.setIcon(_composer_icon("send_arrow", "#aeb6c6", 16))
        self.run_button.setIconSize(QSize(16, 16))
        self.run_button.setCursor(Qt.PointingHandCursor)
        self.run_button.setToolTip("Run command or ask Orbit (Enter)")
        self.run_button.setProperty("hasText", False)
        self.run_button.setProperty("running", False)

        self.cancel_button = QPushButton("")
        self.cancel_button.setObjectName("stopButton")
        self.cancel_button.setEnabled(False)
        self.cancel_button.setVisible(False)

        self.command_dock = ComposerFrame()
        self.command_dock.width_changed.connect(self._update_composer_responsive)
        dock_v = QVBoxLayout(self.command_dock)
        # 4px inset for focus glow ring + (14, 12, 14, 10) container padding
        dock_v.setContentsMargins(18, 16, 18, 14)
        dock_v.setSpacing(8)
        dock_v.addWidget(input_shell)

        toolbar_row = QHBoxLayout()
        toolbar_row.setContentsMargins(0, 0, 0, 0)
        toolbar_row.setSpacing(6)
        toolbar_row.addWidget(self.attach_btn, 0, Qt.AlignVCenter)
        toolbar_row.addWidget(self.agent_mode_chip, 0, Qt.AlignVCenter)
        toolbar_row.addWidget(self.ctx_project_pill, 0, Qt.AlignVCenter)
        toolbar_row.addWidget(self.ctx_branch_pill, 0, Qt.AlignVCenter)
        toolbar_row.addStretch(1)
        toolbar_row.addWidget(self.model_chip, 0, Qt.AlignVCenter)
        toolbar_row.addWidget(self.mode_toggle_frame, 0, Qt.AlignVCenter)
        toolbar_row.addWidget(self.palette_inline_btn, 0, Qt.AlignVCenter)
        toolbar_row.addWidget(self.run_button, 0, Qt.AlignVCenter)
        dock_v.addLayout(toolbar_row)

        # Stack holding the centered Orbit activity panel, approval bar, and composer (max-width 820px, 8px gap)
        self.orbit_drawer = OrbitActivityDrawer(self)
        self.approval_bar = OrbitApprovalBar(self)
        self.dock_container = QWidget()
        self.dock_container.setMinimumWidth(0)
        self.dock_container.setMaximumWidth(820)
        self.dock_container.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        dock_container_layout = QVBoxLayout(self.dock_container)
        dock_container_layout.setContentsMargins(0, 0, 0, 0)
        dock_container_layout.setSpacing(8)
        dock_container_layout.addWidget(self.orbit_drawer)
        dock_container_layout.addWidget(self.approval_bar)
        dock_container_layout.addWidget(self.command_dock)

        # Centered Hero Landing Container (shown until the first command is fired)
        self.hero_container = QWidget()
        hero_v = QVBoxLayout(self.hero_container)
        hero_v.setContentsMargins(24, 24, 24, 36)
        hero_v.setSpacing(10)
        hero_v.addStretch(10)

        logo_row = QHBoxLayout()
        logo_row.addStretch(1)
        self.hero_logo = HeroLogoWidget(self.hero_container)
        self.hero_logo.setVisible(False)
        logo_row.addWidget(self.hero_logo)
        logo_row.addStretch(1)
        hero_v.addLayout(logo_row)

        self.hero_title = QLabel(_resolve_hero_greeting())
        self.hero_title.setObjectName("heroTitle")
        self.hero_title.setAlignment(Qt.AlignCenter)
        hero_v.addWidget(self.hero_title)

        self.hero_subtitle = QLabel("Calm AI-Native Developer Workspace")
        self.hero_subtitle.setObjectName("heroSubtitle")
        self.hero_subtitle.setAlignment(Qt.AlignCenter)
        self.hero_subtitle.setVisible(False)
        hero_v.addWidget(self.hero_subtitle)

        hero_v.addSpacing(18)

        self.hero_dock_row = QHBoxLayout()
        self.hero_dock_row.setContentsMargins(0, 0, 0, 0)
        self.hero_dock_row.setSpacing(0)
        self.hero_dock_row.addSpacerItem(QSpacerItem(0, 0, QSizePolicy.Expanding, QSizePolicy.Minimum))
        self.hero_dock_row.addWidget(self.dock_container, 1)
        self.hero_dock_row.addSpacerItem(QSpacerItem(0, 0, QSizePolicy.Expanding, QSizePolicy.Minimum))
        hero_v.addLayout(self.hero_dock_row)

        hero_v.addStretch(12)

        # Bottom Dock Holder (centered, max-width 820px, 20px margin from bottom)
        self.bottom_dock_holder = QWidget()
        self.bottom_dock_layout = QHBoxLayout(self.bottom_dock_holder)
        self.bottom_dock_layout.setContentsMargins(0, 4, 0, 10)
        self.bottom_dock_layout.setSpacing(0)

        self.header.setVisible(False)
        self.console_stack.setVisible(False)
        self.bottom_dock_holder.setVisible(False)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 10, 14, 10)
        layout.setSpacing(10)
        layout.addWidget(self.hero_container, 1)
        layout.addWidget(self.header)
        layout.addWidget(self.console_stack, 1)
        layout.addWidget(self.bottom_dock_holder)

        self.input.textChanged.connect(self._on_input_text_changed)
        self.run_button.clicked.connect(self._on_send_or_stop_clicked)
        self.input.returnPressed.connect(self.run_command)
        self.cancel_button.clicked.connect(self.request_cancel)
        self.clear_button.clicked.connect(self.clear_console)
        self.copy_button.clicked.connect(self.copy_output)
        self.apply_preferences(preferences)
        self.append_system("Workspace terminal ready. Type /help for system tools, or @orbit to ask AI.")
        dep_checker = _mw_attr("native_dependency_error", native_dependency_error)
        dependency_error = dep_checker()
        if not dependency_error:
            from ui.native_session import NativeSession
            from ui.terminal_widget import TerminalWidget

            self.native_console = TerminalWidget(self)
            self.console_stack.addWidget(self.native_console)
            self.native = NativeSession(shell, self.native_console, self)
            self.shell.native_context_provider = self.native.context_summary
            self.native.changed.connect(self._native_changed)
            self.native.completed.connect(self._native_completed)
            self.native.failed.connect(self._native_failed)
            self.console_stack.setCurrentWidget(self.native_console)
            clean_names = sorted(set(ORBIT_ALIASES) | set(slash_completion_names()))
            self.input.set_completion_items(clean_names)
            self.legacy_completer.setModel(QStringListModel(clean_names, self))
            self.append_system("RiftShell ready. Native shell, /slash system tools, and @orbit AI share this terminal.")
        else:
            self.append_error(dependency_error)
        self.input.setPlaceholderText("Ask Orbit or run a command... (@orbit, /help)")
        self.refresh_workspace_context()
        self._refresh_model_chip()
        self._set_running(self.is_busy)
        self.apply_preferences(preferences)

    def _toggle_orbit_prefix(self):
        current = self.input.text()
        if is_orbit_prefix(current):
            cleaned = re.sub(r"^\s*@(?:orbit|o)\s*:?\s*", "", current, flags=re.IGNORECASE)
            self.input.setText(cleaned)
        else:
            stripped = current.lstrip()
            self.input.setText(f"@orbit {stripped}" if stripped else "@orbit ")
        self.input.setCursorPosition(len(self.input.text()))
        self.input.setFocus()

    def _set_input_lane(self, lane: str) -> None:
        current = self.input.text()
        if lane == "ai":
            if not is_orbit_prefix(current):
                stripped = current.lstrip()
                self.input.setText(f"@orbit {stripped}" if stripped else "@orbit ")
        else:
            if is_orbit_prefix(current):
                cleaned = re.sub(r"^\s*@(?:orbit|o)\s*:?\s*", "", current, flags=re.IGNORECASE)
                self.input.setText(cleaned)
        self.input.setCursorPosition(len(self.input.text()))
        self.input.setFocus()

    def _refresh_chip_labels(self) -> None:
        lvl = self._composer_compact_level
        if lvl >= 2:
            self.agent_mode_chip.setText("")
            self.ctx_project_pill.setText("")
            self.ctx_branch_pill.setText("")
            self.model_chip.setText("")
            self.palette_inline_btn.setVisible(False)
        elif lvl == 1:
            self.agent_mode_chip.setText(f"{self._agent_mode_label} ▾")
            self.ctx_project_pill.setText(f"{_truncate_text(self._folder_display_name, 12)} ▾")
            self.ctx_branch_pill.setText(_truncate_text(self._branch_display_name, 10) if self._branch_display_name else "")
            self.model_chip.setText(f"{_truncate_text(self._model_display_name, 10)} ▾")
            self.palette_inline_btn.setVisible(False)
        else:
            self.agent_mode_chip.setText(f"{self._agent_mode_label} ▾")
            self.ctx_project_pill.setText(f"{_truncate_text(self._folder_display_name, 18)} ▾")
            self.ctx_branch_pill.setText(_truncate_text(self._branch_display_name, 16) if self._branch_display_name else "")
            self.model_chip.setText(f"{_truncate_text(self._model_display_name, 16)} ▾")
            self.palette_inline_btn.setVisible(True)

    def _update_composer_responsive(self, width: int) -> None:
        if width < 500:
            level = 2
        elif width < 640:
            level = 1
        else:
            level = 0
        if level != self._composer_compact_level:
            self._composer_compact_level = level
            self._refresh_chip_labels()

    def _refresh_model_chip(self) -> None:
        short, full = _resolve_active_model(self.preferences)
        self._model_display_name = short
        self._model_tooltip = f"{full}\nClick to switch provider or open settings"
        self.model_chip.setToolTip(self._model_tooltip)
        self._refresh_chip_labels()

    def refresh_workspace_context(self) -> None:
        cwd_path = Path(self.shell.ctx.cwd)
        folder = cwd_path.name or str(cwd_path)
        self._folder_display_name = folder
        self.ctx_project_pill.setToolTip(f"{cwd_path}\nClick to open or switch project folder")
        branch = _fast_git_branch(cwd_path)
        self._branch_display_name = branch
        if branch:
            self.ctx_branch_pill.setToolTip(f"Git branch: {branch}\nClick for quick git actions")
            self.ctx_branch_pill.setVisible(True)
        else:
            self.ctx_branch_pill.setVisible(False)
        self._refresh_chip_labels()

    def switch_directory(self, target_dir: Path | str) -> bool:
        """Switch this terminal session and live native shell directly to ``target_dir``."""
        resolved = Path(target_dir).expanduser().resolve(strict=False)
        if not resolved.is_dir():
            return False
        self.shell.ctx.cwd = resolved
        self.path_label.setText(str(resolved))
        self.refresh_workspace_context()
        if self.native and not self.native.exited and not self.native.busy:
            escaped = str(resolved).replace("'", "''")
            self.native.submit(f"Set-Location -LiteralPath '{escaped}'")
        self.session_changed.emit()
        return True

    def _show_attach_menu(self) -> None:
        menu = QMenu(self)
        cwd_str = str(self.shell.ctx.cwd)
        attach_file = menu.addAction("Attach File to Prompt…")
        menu.addSeparator()
        open_exp = menu.addAction("Open Current Folder in File Explorer")
        copy_path = menu.addAction("Copy Current Folder Path")
        drives_menu = menu.addMenu("Switch Drive")
        drive_actions = {}
        for letter in "CDEFGHIJKLMNOPQRSTUVWXYZ":
            drive_root = Path(f"{letter}:\\")
            if drive_root.exists():
                act = drives_menu.addAction(f"{letter}:\\")
                drive_actions[act] = drive_root
        menu.addSeparator()
        toggle_orbit = menu.addAction("Toggle Orbit AI Panel")
        health_act = menu.addAction("Run System Health Check (/health)")

        chosen = menu.exec(self.attach_btn.mapToGlobal(QPoint(0, self.attach_btn.height() + 4)))
        if chosen is None:
            return
        if chosen is attach_file:
            picked, _ = QFileDialog.getOpenFileName(self, "Attach File to Prompt", cwd_str)
            if picked:
                try:
                    rel = str(Path(picked).resolve().relative_to(Path(cwd_str).resolve()))
                except Exception:
                    rel = picked
                current = self.input.text()
                if not current.strip():
                    self.input.setText(f"@orbit {rel} ")
                elif current.endswith((" ", "\n")):
                    self.input.setText(f"{current}{rel} ")
                else:
                    self.input.setText(f"{current} {rel} ")
                self.input.setFocus()
        elif chosen is open_exp:
            try:
                os.startfile(cwd_str)  # type: ignore[attr-defined]
            except Exception:
                pass
        elif chosen is copy_path:
            QApplication.clipboard().setText(cwd_str)
        elif chosen in drive_actions:
            self.switch_directory(drive_actions[chosen])
        elif chosen is toggle_orbit:
            self._toggle_window_orbit()
        elif chosen is health_act:
            self._run_slash_command("/health")

    def _show_agent_mode_menu(self) -> None:
        menu = QMenu(self)
        in_orbit = is_orbit_prefix(self.input.text())
        agent_act = menu.addAction("Agent (@orbit)")
        agent_act.setCheckable(True)
        agent_act.setChecked(in_orbit)
        interactive_act = menu.addAction("Interactive (Shell)")
        interactive_act.setCheckable(True)
        interactive_act.setChecked(not in_orbit)

        profile_actions = {}
        try:
            modes, selected = load_mode_preferences()
        except Exception:
            modes, selected = (), None
        if modes:
            menu.addSeparator()
            for mode in modes:
                act = menu.addAction(f"Profile: {mode.name}")
                act.setCheckable(True)
                act.setChecked(selected is not None and mode.name == selected.name)
                profile_actions[act] = mode.name

        menu.addSeparator()
        config_modes = menu.addAction("Configure Orbit Modes…")

        chosen = menu.exec(self.agent_mode_chip.mapToGlobal(QPoint(0, self.agent_mode_chip.height() + 4)))
        if chosen is None:
            return
        if chosen is agent_act:
            self._set_input_lane("ai")
        elif chosen is interactive_act:
            self._set_input_lane("shell")
        elif chosen in profile_actions:
            settings = QSettings("RiftShell", "RiftShell")
            settings.setValue("ai/mode", profile_actions[chosen])
            settings.sync()
            win = self.window()
            if hasattr(win, "orbit") and hasattr(win.orbit, "_reload_modes"):
                win.orbit._reload_modes()
        elif chosen is config_modes:
            from ui.orbit_modes import OrbitModesDialog

            dialog = OrbitModesDialog(self)
            if dialog.exec():
                win = self.window()
                if hasattr(win, "orbit") and hasattr(win.orbit, "_reload_modes"):
                    win.orbit._reload_modes()

    def _show_branch_menu(self) -> None:
        if not self._branch_display_name:
            return
        menu = QMenu(self)
        copy_branch = menu.addAction(f"Copy branch '{self._branch_display_name}'")
        status_act = menu.addAction("Run git status")
        diff_act = menu.addAction("Run git diff --stat")
        chosen = menu.exec(self.ctx_branch_pill.mapToGlobal(QPoint(0, self.ctx_branch_pill.height() + 4)))
        if chosen is None:
            return
        if chosen is copy_branch:
            QApplication.clipboard().setText(self._branch_display_name)
        elif chosen is status_act:
            self.input.setText("git status")
            self.run_command()
        elif chosen is diff_act:
            self.input.setText("git diff --stat")
            self.run_command()

    def _show_model_menu(self) -> None:
        menu = QMenu(self)
        active = str(self.preferences.get("ai_provider", "auto") or "auto").strip().lower()
        provider_options = [
            ("auto", "Auto (Best Available)"),
            ("nvidia", f"NVIDIA NIM ({self.preferences.get('nvidia_model') or 'default'})"),
            ("openai", f"OpenAI ({self.preferences.get('openai_model') or 'gpt-4.1'})"),
            ("groq", f"Groq ({self.preferences.get('groq_model') or 'llama-3.3-70b-versatile'})"),
            ("ollama", f"Ollama ({self.preferences.get('ollama_model') or 'local'})"),
        ]
        prov_actions = {}
        for key, label in provider_options:
            act = menu.addAction(label)
            act.setCheckable(True)
            act.setChecked(active == key)
            prov_actions[act] = key
        menu.addSeparator()
        open_settings_act = menu.addAction("Model & Provider Settings…")

        chosen = menu.exec(self.model_chip.mapToGlobal(QPoint(0, self.model_chip.height() + 4)))
        if chosen is None:
            return
        win = self.window()
        if chosen in prov_actions:
            updated = dict(self.preferences)
            updated["ai_provider"] = prov_actions[chosen]
            if hasattr(win, "save_preferences"):
                win.save_preferences(updated)
            else:
                self.preferences = updated
                self._refresh_model_chip()
        elif chosen is open_settings_act and hasattr(win, "open_settings"):
            win.open_settings()

    def _show_project_menu(self) -> None:
        win = self.window()
        pos = self.ctx_project_pill.mapToGlobal(QPoint(0, self.ctx_project_pill.height() + 4))
        if hasattr(win, "show_project_switcher_menu"):
            win.show_project_switcher_menu(pos)

    def _toggle_window_orbit(self) -> None:
        win = self.window()
        if hasattr(win, "toggle_orbit"):
            win.toggle_orbit()

    def _sync_send_button_state(self, running: bool | None = None) -> None:
        if running is None:
            running = bool(self._running_state or self.is_busy)
        has_text = bool(self.input.text().strip())
        orbit_mode = is_orbit_prefix(self.input.text())
        slash_mode = not orbit_mode and is_slash_prefix(self.input.text())

        changed = False
        if self.run_button.property("running") != running:
            self.run_button.setProperty("running", running)
            changed = True
        if self.run_button.property("hasText") != (has_text and not running):
            self.run_button.setProperty("hasText", has_text and not running)
            changed = True
        if changed:
            self.run_button.style().unpolish(self.run_button)
            self.run_button.style().polish(self.run_button)

        if running:
            self.run_button.setEnabled(True)
            self.run_button.setIcon(_composer_icon("stop_square", "#F4F0FA", 16))
            self.run_button.setToolTip("Stop running command")
        elif has_text:
            self.run_button.setEnabled(True)
            self.run_button.setIcon(_composer_icon("send_arrow", "#FFFFFF", 16))
            if orbit_mode:
                self.run_button.setToolTip("Ask Orbit (Enter)")
            elif slash_mode:
                self.run_button.setToolTip("Run /cmd (Enter)")
            else:
                self.run_button.setToolTip("Run command (Enter)")
        else:
            self.run_button.setEnabled(True)
            self.run_button.setIcon(_composer_icon("send_arrow", "#7D8596", 16))
            self.run_button.setToolTip("Ask Orbit or run a command (Enter)")

    def _on_send_or_stop_clicked(self) -> None:
        if self._running_state or self.is_busy:
            self.request_cancel()
        else:
            self.run_command()

    def _on_input_text_changed(self, text: str | None = None):
        if text is None:
            text = self.input.text()
        orbit_mode = is_orbit_prefix(text)
        slash_mode = not orbit_mode and is_slash_prefix(text)
        if self.command_dock.property("orbitActive") != orbit_mode:
            self.command_dock.setProperty("orbitActive", orbit_mode)
            self.command_dock.update()

        self.seg_ai_btn.blockSignals(True)
        self.seg_shell_btn.blockSignals(True)
        self.seg_ai_btn.setChecked(orbit_mode)
        self.seg_shell_btn.setChecked(not orbit_mode)
        self.seg_ai_btn.blockSignals(False)
        self.seg_shell_btn.blockSignals(False)

        if self.agent_mode_chip.property("active") != orbit_mode:
            self.agent_mode_chip.setProperty("active", orbit_mode)
            self.agent_mode_chip.style().unpolish(self.agent_mode_chip)
            self.agent_mode_chip.style().polish(self.agent_mode_chip)

        if orbit_mode:
            self.orbit_chip.setText("◈ ORBIT")
            self.orbit_chip.setVisible(True)
            self._agent_mode_label = "Agent"
        elif slash_mode:
            self.orbit_chip.setText("/ SYSTEM")
            self.orbit_chip.setVisible(True)
            self._agent_mode_label = "System"
        else:
            self.orbit_chip.setVisible(False)
            self._agent_mode_label = "Agent"
        self._refresh_chip_labels()
        self._sync_send_button_state()

    def show_orbit_approval(self, headline: str, detail: str = "") -> None:
        self._settle_to_bottom()
        self.approval_bar.show_request(headline, detail)

    def clear_orbit_approval(self) -> None:
        self.approval_bar.clear_request()

    def _open_window_palette(self):
        win = self.window()
        if hasattr(win, "open_palette"):
            win.open_palette()

    def _settle_to_bottom(self):
        """Move the command input dock from the centered Hero screen to the bottom of the terminal."""
        if not self._is_hero_mode:
            return
        self._is_hero_mode = False
        self.hero_container.setVisible(False)
        self.hero_dock_row.removeWidget(self.dock_container)
        self.dock_container.setMinimumWidth(0)
        self.dock_container.setMaximumWidth(820)
        self.bottom_dock_layout.addSpacerItem(QSpacerItem(0, 0, QSizePolicy.Expanding, QSizePolicy.Minimum))
        self.bottom_dock_layout.addWidget(self.dock_container, 1)
        self.bottom_dock_layout.addSpacerItem(QSpacerItem(0, 0, QSizePolicy.Expanding, QSizePolicy.Minimum))
        self.header.setVisible(True)
        self.console_stack.setVisible(True)
        self.bottom_dock_holder.setVisible(True)
        if self.native:
            self.native_console._resize_screen()

    @property
    def is_busy(self) -> bool:
        return bool(self.worker is not None and self.worker.isRunning() or self.native and self.native.busy)

    def _uses_native(self, command, from_orbit=False):
        if not self.native:
            return False
        name = command.split(maxsplit=1)[0].lower()
        if name in {"run", "exec", "native"}:
            return True
        if from_orbit:
            return False  # Orbit's catalog actions retain their reviewed semantics until Step 3.
        return True

    def _native_changed(self):
        if self.native.context_available:
            self.path_label.setText(f"{self.shell.ctx.cwd}")
            self.refresh_workspace_context()
        else:
            self.path_label.setText(f"{self.native.location} (non-filesystem)")
        self._set_running(self.is_busy)
        if self.native.exited:
            self.state_label.setText("EXITED")
        elif not self.native.ready:
            self.state_label.setText("STARTING")
        if self.native.ready and not self.native.busy:
            self.console_stack.setCurrentWidget(self.console)

    def _native_failed(self, message):
        self.append_error(message)
        self.state_label.setText("ERROR")
        if not self._active_native:
            self.console_stack.setCurrentWidget(self.console)

    def _native_completed(self, command, result):
        self._active_native = False
        output = self.native_console.finish_capture()
        if output:
            (self.append_output if result.success else self.append_error)(output)
        elif result.output:
            (self.append_output if result.success else self.append_error)(result.output)
        self.console_stack.setCurrentWidget(self.console)
        if command and getattr(result, "duration_ms", None) is not None:
            badge = build_command_badge(
                getattr(result, "exit_code", None), result.duration_ms
            )
            theme = self._theme()
            self.append_html(badge.text, theme.success if badge.ok else theme.error, badge.glyph)
        self._on_finished(result, display_output=False)
        self._native_changed()

    def shutdown(self) -> bool:
        self.approval_bar.clear_request()
        if not self.native:
            return True
        self.native.close()
        return self.native.transport.stopped

    def set_title(self, title: str):
        self.title = title
        self.name_label.setText(title)
        self.session_changed.emit()

    def _toggle_wrap(self, checked: bool):
        self.console.set_wrap_mode(checked)

    def apply_preferences(self, preferences: dict):
        self.preferences = preferences
        font_size = max(1, int(preferences.get("font_size", 11)))
        font = QFont(preferences["font_family"], font_size)
        font.setStyleHint(QFont.Monospace)
        font.setFixedPitch(True)
        family = font.family().replace(chr(34), "").replace(";", "")
        pt = font.pointSize() if font.pointSize() > 0 else font_size
        font_css = f'font-family: "{family}"; font-size: {pt}pt;'
        self.legacy_completer.popup().setStyleSheet(
            build_stylesheet(self._theme())
            + f"QAbstractItemView#commandSuggestions {{{font_css}}}"
        )
        self.legacy_completer.popup().setFont(font)
        self.console.setFont(font)
        composer_font = QFont("IBM Plex Mono")
        composer_font.setPixelSize(14)
        composer_font.setStyleHint(QFont.Monospace)
        composer_font.setFixedPitch(True)
        self.input.setFont(composer_font)
        self.input._apply_placeholder_palette()
        theme = self._theme()
        self.command_dock.set_accent_color(theme.accent)
        self._refresh_model_chip()
        if hasattr(self, "orbit_drawer"):
            self.orbit_drawer.apply_theme(theme, font)
        self.name_label.setFont(QFont("Cascadia Code", 10, QFont.Bold))
        if self.native:
            self.native_console.setFont(font)
            self.native_console.set_colors(theme.text, theme.terminalBg, theme.selection, theme.accent)
            self.native_console._resize_screen()

    def _theme(self):
        return get_theme(self.preferences["theme"])

    def append_html(self, text: str, color: str, label: str = ""):
        self.console.append_output(text, color, label, self._theme().accent)

    def append_system(self, text: str):
        self.append_html(text, self._theme().muted, "•")

    def append_output(self, text: str):
        self.append_html(text, self._theme().output)

    def append_error(self, text: str):
        self.append_html(text, self._theme().error, "!")

    def append_external_command(self, command: str, result):
        """Display a command executed by a remote control channel."""
        self._settle_to_bottom()
        self.append_html(f"{self.shell.prompt()}{command}", self._theme().accent_alt, "$")
        if result.output:
            (self.append_output if result.success else self.append_error)(result.output)
        self.shell.ctx.history.append(command)
        self.input.set_history(self.shell.ctx.history)
        self.path_label.setText(f"{self.shell.ctx.cwd}")
        self.session_changed.emit()

    def clear_console(self):
        self.console.clear()
        if self.native:
            self.native_console.clear()
            self.native.transport.write("\x0c")
        self.append_system("Console cleared.")

    def copy_output(self):
        widget = self.console_stack.currentWidget()
        if isinstance(widget, QTextEdit) and widget.textCursor().hasSelection():
            widget.copy()
            self.state_label.setText("COPIED")
            return
        if hasattr(widget, "copy_selection") and widget.copy_selection():
            self.state_label.setText("COPIED")
            return
        QApplication.clipboard().setText(widget.toPlainText())
        self.state_label.setText("COPIED")

    def _approval_decision(self, command: str):
        if not self.preferences["confirm_risky"]:
            return None
        decision = self.safety.check_shell_command(command)
        return decision if decision.requires_approval else None

    def _record_orbit_history(self, raw_text: str):
        self.shell.ctx.history.append(raw_text)
        self.input.set_history(self.shell.ctx.history)
        self.history_added.emit(raw_text)

    def _build_slash_context(self) -> SlashContext:
        raw_ws = self.preferences.get("workspace_root")
        configured_ws = (
            Path(str(raw_ws)).expanduser().resolve(strict=False)
            if raw_ws
            else (self.shell.ctx.workspace_root or self.shell.ctx.cwd)
        )
        ws_root = resolve_active_workspace_root(configured_ws, self.shell.ctx.cwd)
        plugin_by_name: dict[str, list[str]] = {}
        plugin_cmds: set[str] = set()
        builtin_names = {
            meta.name for meta in self.shell.registry.list_metadata() if meta.source != "plugin"
        }
        for meta in self.shell.registry.list_metadata():
            if meta.source == "plugin":
                plugin_cmds.add(meta.name)
                plugin_cmds.update(meta.aliases)
                if meta.plugin:
                    plugin_by_name.setdefault(meta.plugin, []).append(meta.name)
        # Also detect dynamically registered test/runtime commands not in core built-ins
        for cmd_name in self.shell.registry.all_names():
            meta = self.shell.registry.metadata_for(cmd_name)
            if meta is None or (meta.source == "plugin"):
                plugin_cmds.add(cmd_name.lower())
            elif meta.name not in builtin_names:
                plugin_cmds.add(cmd_name.lower())

        return SlashContext(
            cwd=self.shell.ctx.cwd,
            workspace_root=ws_root,
            allow_outside_workspace=bool(self.preferences.get("allow_outside_workspace", False)),
            history=list(self.shell.ctx.history),
            last_command=self.last_command,
            last_output=self.shell.ctx.last_output,
            last_exit_code=self.last_exit_code,
            last_duration_ms=self.last_duration_ms,
            native_available=bool(self.native and not self.native.exited),
            native_ready=bool(self.native and self.native.ready and not self.native.exited),
            native_shell_name=self.native.transport.shell_name if self.native else "PowerShell",
            virtual_env=(
                self.native.virtual_env if self.native else os.environ.get("VIRTUAL_ENV", "")
            ),
            current_theme=str(self.preferences.get("theme", "ember-grove")),
            plugins_report=self.shell.ctx.plugins,
            shell_executor=self.shell.execute_line,
            plugin_commands_by_plugin={k: tuple(v) for k, v in plugin_by_name.items()},
            plugin_command_names=plugin_cmds,
        )

    def _run_slash_command(self, raw_text: str) -> bool:
        self._settle_to_bottom()
        self._record_orbit_history(raw_text)
        self.input.clear()
        self.input.setFocus()
        outcome = SLASH_ROUTER.execute(raw_text, self._build_slash_context())
        if outcome.clear_console:
            self.clear_console()
            return True
        self.append_html(raw_text, self._theme().accent_alt, "/")
        if outcome.output:
            (self.append_output if outcome.success else self.append_error)(outcome.output)
        win = self.window()
        if outcome.switch_theme:
            self.preferences["theme"] = outcome.switch_theme
            if hasattr(win, "apply_theme"):
                win.apply_theme(outcome.switch_theme)
        if outcome.switch_mode:
            settings = QSettings("RiftShell", "RiftShell")
            settings.setValue("ai/mode", outcome.switch_mode)
            settings.sync()
            if hasattr(win, "orbit") and hasattr(win.orbit, "_reload_modes"):
                win.orbit._reload_modes()
        if outcome.check_updates and hasattr(win, "update_controller"):
            win.update_controller.check(silent=False)
        if outcome.orbit_prompt:
            self.orbit_requested.emit(outcome.orbit_prompt)
        self.session_changed.emit()
        return True

    def run_command(self, approval_granted: bool = False, from_orbit: bool = False):
        raw_text = self.input.text().strip()
        if not raw_text:
            return False

        if not from_orbit:
            route = route_input(raw_text, orbit_pending=self.approval_bar.is_active)
            if route.kind == "orbit_empty":
                self._settle_to_bottom()
                self.input.setText("@orbit ")
                self.input.setCursorPosition(len(self.input.text()))
                self.input.setFocus()
                self.orbit_focus_requested.emit()
                return True
            if route.kind in {"orbit_approve", "orbit_reject"}:
                self._settle_to_bottom()
                self._record_orbit_history(raw_text)
                self.input.clear()
                self.input.setFocus()
                self.orbit_decision_requested.emit(
                    "approve" if route.kind == "orbit_approve" else "reject"
                )
                return True
            if route.kind == "orbit_prompt":
                self._settle_to_bottom()
                self._record_orbit_history(raw_text)
                self.append_html(f"@orbit  {route.payload}", self._theme().accent_alt, "◈")
                self.input.clear()
                self.input.setFocus()
                self.orbit_requested.emit(route.payload)
                return True
            if route.kind == "slash_empty":
                self._settle_to_bottom()
                self.append_system(
                    "System slash commands: /health, /fix, /trace, /audit, /checkpoint, /rollback, /mode, /theme, /plugins, /clear, /help"
                )
                self.input.setFocus()
                return True
            if route.kind == "slash":
                return self._run_slash_command(raw_text)

        command = raw_text
        if self.is_busy:
            return False
        if command.lower() in {"clear", "cls"}:
            self._settle_to_bottom()
            self.clear_console()
            self.input.clear()
            self.input.setFocus()
            return True
        use_native = self._uses_native(command, from_orbit)
        if approval_granted:
            decision = None
        elif use_native and self.preferences["confirm_risky"]:
            decision = (
                self.safety.check_powershell_command(command)
                if from_orbit
                else self.safety.check_manual_powershell_command(command)
            )
        else:
            decision = self._approval_decision(command)
        if decision and not decision.requires_approval:
            decision = None
        if decision:
            dialog = QMessageBox(self)
            dialog.setIcon(QMessageBox.Warning)
            dialog.setWindowTitle("Confirm command")
            dialog.setText(decision.reason)
            dialog.setInformativeText(f"Command:\n{command}")
            dialog.setStandardButtons(QMessageBox.Cancel | QMessageBox.Yes)
            dialog.setDefaultButton(QMessageBox.Cancel)
            if dialog.exec() != QMessageBox.Yes:
                self.append_system("Command cancelled before execution.")
                return False
        self._settle_to_bottom()
        if use_native:
            self.console_stack.setCurrentWidget(self.native_console)
            self.native_console._resize_screen()
            self.native_console.start_capture()
            if not self.native.submit(command):
                self.native_console.finish_capture()
                self.console_stack.setCurrentWidget(self.console)
                self.append_error("PowerShell is unavailable. Open a new tab to restart it.")
                return False
            self.append_html(f"{self.shell.prompt()}{command}", self._theme().accent_alt, "$")
            self.active_command = command
            self._active_native = True
            self.shell.ctx.history.append(command)
            self.input.clear()
            self.console_stack.setCurrentWidget(self.native_console)
            self.native_console.setFocus()
            self._set_running(True)
            return True
        self.append_html(f"{self.shell.prompt()}{command}", self._theme().accent_alt, "$")
        self.active_command = command
        self._set_running(True)
        self.worker = CommandWorker(self.shell, command, self)
        self.worker.result_ready.connect(self._on_finished)
        self.worker.finished.connect(self._worker_finished)
        self.worker.start()
        return True

    def request_cancel(self):
        if self.native and self.native.busy:
            self.native.cancel()
            self.state_label.setText("STOPPING")
            return
        if self.worker:
            self.worker.requestInterruption()
            self.shell.request_cancel()
            self.cancel_button.setEnabled(False)
            self.append_system("Stop requested. Native processes stop immediately; other commands finish their current safe step.")

    def _worker_finished(self):
        self._set_running(False)

    def _on_finished(self, result, display_output=True):
        if self.active_command:
            self.last_command = self.active_command
            self.last_exit_code = (
                result.exit_code
                if getattr(result, "exit_code", None) is not None
                else (0 if result.success else 1)
            )
            self.last_duration_ms = getattr(result, "duration_ms", None)
        if display_output and result.output:
            (self.append_output if result.success else self.append_error)(result.output)
        if result.actions.get("theme"):
            self.window().apply_theme(str(result.actions["theme"]))
        if result.actions.get("update"):
            if hasattr(self.window(), "update_controller"):
                self.window().update_controller.check(silent=False)
        self.path_label.setText(f"{self.shell.ctx.cwd}")
        self.refresh_workspace_context()
        self.input.set_history(self.shell.ctx.history)
        if self.shell.ctx.history:
            self.history_added.emit(self.shell.ctx.history[-1])
        self.input.clear()
        self.session_changed.emit()
        self.command_completed.emit(self.active_command, result)
        self.active_command = ""
        if result.exit_shell:
            self.close_requested.emit(self)

    def _set_running(self, running: bool):
        was_running = not self.input.isEnabled()
        self._running_state = bool(running)
        focus = QApplication.focusWidget()
        self.input.setEnabled(not running)
        self.clear_button.setEnabled(not running)
        self.cancel_button.setEnabled(running)
        self.cancel_button.setVisible(False)
        self._sync_send_button_state(running)
        self.state_label.setText("RUNNING" if running else "READY")
        if was_running and not running and focus is not None and self.isAncestorOf(focus):
            self.input.setFocus(Qt.OtherFocusReason)
        self.session_changed.emit()

    def can_close(self) -> bool:
        if self.native and self.native.busy:
            if QMessageBox.question(
                self,
                "Close terminal",
                "Close this terminal and terminate its shell and running processes?",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            ) != QMessageBox.Yes:
                return False
            self.native.close()
            return True
        if not self.is_busy:
            return True
        QMessageBox.warning(
            self,
            "Command still running",
            "Request stop, then wait for the command to finish before closing this session.",
        )
        return False
