"""ui/terminal/session.py - Unified single-input TerminalSession and CommandInput."""
from __future__ import annotations

import os
import re
from pathlib import Path
from time import perf_counter

from PySide6.QtCore import QPoint, QSettings, QStringListModel, Qt, QThread, Signal
from PySide6.QtGui import QFont, QTextOption
from PySide6.QtWidgets import (
    QApplication,
    QCompleter,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QMessageBox,
    QPushButton,
    QStackedWidget,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from ai.desktop_settings import resolve_active_workspace_root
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


class CommandInput(QLineEdit):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.history: list[str] = []
        self.history_index = 0
        self.command_names: list[str] = []
        self.slash_names: list[str] = list(slash_completion_names())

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
        if event.key() == Qt.Key_Tab and self._complete_current_command():
            return
        if event.key() == Qt.Key_Up and self.history:
            self.history_index = max(0, self.history_index - 1)
            self.setText(self.history[self.history_index])
            self.setCursorPosition(len(self.text()))
            return
        if event.key() == Qt.Key_Down and self.history:
            self.history_index = min(len(self.history), self.history_index + 1)
            self.setText("" if self.history_index == len(self.history) else self.history[self.history_index])
            self.setCursorPosition(len(self.text()))
            return
        super().keyPressEvent(event)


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
        self.input.setPlaceholderText("Enter command, /help for system tools, or @orbit to ask AI...")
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

        self.palette_inline_btn = QPushButton("Ctrl+K   ⌄")
        self.palette_inline_btn.setObjectName("inlinePaletteBtn")
        self.palette_inline_btn.setToolTip("Open Command Palette (Ctrl+K)")
        self.palette_inline_btn.setCursor(Qt.PointingHandCursor)
        self.palette_inline_btn.clicked.connect(self._open_window_palette)

        input_shell = QFrame()
        input_shell.setObjectName("commandInputShell")
        input_shell_layout = QHBoxLayout(input_shell)
        input_shell_layout.setContentsMargins(4, 2, 4, 2)
        input_shell_layout.setSpacing(6)
        input_shell_layout.addWidget(self.orbit_chip, 0, Qt.AlignVCenter)
        input_shell_layout.addWidget(self.input, 1)

        self.quick_agent_btn = QPushButton("+  Agent")
        self.quick_agent_btn.setObjectName("inlinePaletteBtn")
        self.quick_agent_btn.setToolTip("Toggle @orbit AI Agent mode")
        self.quick_agent_btn.setCursor(Qt.PointingHandCursor)
        self.quick_agent_btn.clicked.connect(self._toggle_orbit_prefix)

        self.composer_mode_hint = QLabel("Interactive  ·  Shell & AI")
        self.composer_mode_hint.setObjectName("contextMetaPill")

        self.run_button = QPushButton("Run  ↵")
        self.run_button.setObjectName("primaryButton")
        self.cancel_button = QPushButton("Cancel")
        self.cancel_button.setObjectName("stopButton")
        self.cancel_button.setEnabled(False)
        self.cancel_button.setVisible(False)

        # Attached Copilot-style interactive context strip directly above the composer
        self.context_strip = QFrame()
        self.context_strip.setObjectName("contextStripBar")
        ctx_row = QHBoxLayout(self.context_strip)
        ctx_row.setContentsMargins(6, 3, 6, 3)
        ctx_row.setSpacing(4)
        self.ctx_host_pill = QPushButton("This Computer ▾")
        self.ctx_host_pill.setObjectName("contextPillBtn")
        self.ctx_host_pill.setCursor(Qt.PointingHandCursor)
        self.ctx_host_pill.setToolTip("Local PC actions — Open in Explorer, Copy Path, Switch Drive")
        self.ctx_host_pill.clicked.connect(self._show_host_menu)

        self.ctx_project_pill = QPushButton(f"📁 {Path(shell.ctx.cwd).name or shell.ctx.cwd} ▾")
        self.ctx_project_pill.setObjectName("contextPillBtn")
        self.ctx_project_pill.setCursor(Qt.PointingHandCursor)
        self.ctx_project_pill.setToolTip("Open a project folder or switch between recent projects")
        self.ctx_project_pill.clicked.connect(self._show_project_menu)

        self.ctx_branch_pill = QLabel("")
        self.ctx_branch_pill.setObjectName("contextMetaPill")

        self.ctx_agent_pill = QPushButton("◈ Orbit")
        self.ctx_agent_pill.setObjectName("contextPillBtn")
        self.ctx_agent_pill.setCursor(Qt.PointingHandCursor)
        self.ctx_agent_pill.setToolTip("Open or hide Orbit AI Panel")
        self.ctx_agent_pill.clicked.connect(self._toggle_window_orbit)

        ctx_row.addWidget(self.ctx_host_pill)
        ctx_row.addWidget(self.ctx_project_pill)
        ctx_row.addWidget(self.ctx_branch_pill)
        ctx_row.addWidget(self.ctx_agent_pill)
        ctx_row.addStretch(1)

        self.command_dock = HUDFrame()
        self.command_dock.setObjectName("commandDock")
        dock_v = QVBoxLayout(self.command_dock)
        dock_v.setContentsMargins(12, 10, 12, 8)
        dock_v.setSpacing(6)

        top_input_row = QHBoxLayout()
        top_input_row.setContentsMargins(0, 0, 0, 0)
        top_input_row.setSpacing(8)
        self.prompt_glyph = QLabel(">_")
        self.prompt_glyph.setObjectName("promptBadge")
        self.prompt_glyph.setFixedSize(34, 30)
        self.prompt_glyph.setAlignment(Qt.AlignCenter)
        top_input_row.addWidget(self.prompt_glyph)
        top_input_row.addWidget(input_shell, 1)
        dock_v.addLayout(top_input_row)

        toolbar_row = QHBoxLayout()
        toolbar_row.setContentsMargins(2, 0, 2, 0)
        toolbar_row.setSpacing(8)
        toolbar_row.addWidget(self.quick_agent_btn)
        toolbar_row.addWidget(self.composer_mode_hint)
        toolbar_row.addStretch(1)
        toolbar_row.addWidget(self.palette_inline_btn)
        toolbar_row.addWidget(self.cancel_button)
        toolbar_row.addWidget(self.run_button)
        dock_v.addLayout(toolbar_row)

        # Stack holding the approval bar, context strip, and calm composer card
        self.approval_bar = OrbitApprovalBar(self)
        self.dock_container = QWidget()
        self.dock_container.setMinimumWidth(520)
        self.dock_container.setMaximumWidth(700)
        dock_container_layout = QVBoxLayout(self.dock_container)
        dock_container_layout.setContentsMargins(0, 0, 0, 0)
        dock_container_layout.setSpacing(0)
        dock_container_layout.addWidget(self.approval_bar)
        ctx_wrap = QHBoxLayout()
        ctx_wrap.setContentsMargins(10, 4, 10, 0)
        ctx_wrap.addWidget(self.context_strip, 0)
        ctx_wrap.addStretch(1)
        dock_container_layout.addLayout(ctx_wrap)
        dock_container_layout.addWidget(self.command_dock)

        # Centered Calm Copilot-style Hero Landing Container (shown until the first command is fired)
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
        self.hero_dock_row.addStretch(1)
        self.hero_dock_row.addWidget(self.dock_container, 1)
        self.hero_dock_row.addStretch(1)
        hero_v.addLayout(self.hero_dock_row)

        hero_v.addSpacing(8)
        tip_outer = QHBoxLayout()
        tip_outer.addStretch(1)
        self.hero_tip_card = QFrame()
        self.hero_tip_card.setObjectName("heroTipCard")
        self.hero_tip_card.setMinimumWidth(520)
        self.hero_tip_card.setMaximumWidth(700)
        tip_layout = QHBoxLayout(self.hero_tip_card)
        tip_layout.setContentsMargins(14, 9, 14, 9)
        self.hero_tip_label = QLabel(
            "Tip: Prefix @orbit to plan step-by-step, @orbit /build to implement & verify automatically, "
            "or double-click any file in the Files panel."
        )
        self.hero_tip_label.setObjectName("heroTipLabel")
        self.hero_tip_label.setWordWrap(True)
        tip_layout.addWidget(self.hero_tip_label)
        tip_outer.addWidget(self.hero_tip_card, 1)
        tip_outer.addStretch(1)
        hero_v.addLayout(tip_outer)

        hero_v.addStretch(12)

        # Bottom Dock Holder (populated when the first command settles the input bar to bottom)
        self.bottom_dock_holder = QWidget()
        self.bottom_dock_layout = QVBoxLayout(self.bottom_dock_holder)
        self.bottom_dock_layout.setContentsMargins(0, 0, 0, 0)
        self.bottom_dock_layout.setSpacing(0)

        self.header.setVisible(False)
        self.console_stack.setVisible(False)
        self.bottom_dock_holder.setVisible(False)
        self.orbit_drawer = OrbitActivityDrawer(self)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 10, 14, 10)
        layout.setSpacing(10)
        layout.addWidget(self.hero_container, 1)
        layout.addWidget(self.header)
        layout.addWidget(self.console_stack, 1)
        layout.addWidget(self.orbit_drawer)
        layout.addWidget(self.bottom_dock_holder)

        self.input.textChanged.connect(self._on_input_text_changed)
        self.run_button.clicked.connect(self.run_command)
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
        self.input.setPlaceholderText("Pitch your idea with @orbit, run a shell command, or type /help...")
        self.refresh_workspace_context()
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

    def refresh_workspace_context(self) -> None:
        cwd_path = Path(self.shell.ctx.cwd)
        folder = cwd_path.name or str(cwd_path)
        self.ctx_project_pill.setText(f"📁 {folder} ▾")
        self.ctx_project_pill.setToolTip(f"{cwd_path}\nClick to open or switch project folder")
        branch = _fast_git_branch(cwd_path)
        if branch:
            self.ctx_branch_pill.setText(f"·  Branch  ·  {branch}")
            self.ctx_branch_pill.setVisible(True)
        else:
            self.ctx_branch_pill.setText("")
            self.ctx_branch_pill.setVisible(False)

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

    def _show_host_menu(self) -> None:
        menu = QMenu(self)
        cwd_str = str(self.shell.ctx.cwd)
        open_exp = menu.addAction("Open Current Folder in File Explorer")
        copy_path = menu.addAction("Copy Current Folder Path")
        menu.addSeparator()
        drives_menu = menu.addMenu("Switch Drive")
        drive_actions = {}
        for letter in "CDEFGHIJKLMNOPQRSTUVWXYZ":
            drive_root = Path(f"{letter}:\\")
            if drive_root.exists():
                act = drives_menu.addAction(f"{letter}:\\")
                drive_actions[act] = drive_root
        menu.addSeparator()
        health_act = menu.addAction("Run System Health Check (/health)")

        chosen = menu.exec(self.ctx_host_pill.mapToGlobal(QPoint(0, self.ctx_host_pill.height() + 4)))
        if chosen is None:
            return
        if chosen is open_exp:
            try:
                os.startfile(cwd_str)  # type: ignore[attr-defined]
            except Exception:
                pass
        elif chosen is copy_path:
            QApplication.clipboard().setText(cwd_str)
        elif chosen in drive_actions:
            self.switch_directory(drive_actions[chosen])
        elif chosen is health_act:
            self._run_slash_command("/health")

    def _show_project_menu(self) -> None:
        win = self.window()
        pos = self.ctx_project_pill.mapToGlobal(QPoint(0, self.ctx_project_pill.height() + 4))
        if hasattr(win, "show_project_switcher_menu"):
            win.show_project_switcher_menu(pos)

    def _toggle_window_orbit(self) -> None:
        win = self.window()
        if hasattr(win, "toggle_orbit"):
            win.toggle_orbit()

    def _on_input_text_changed(self, text: str):
        orbit_mode = is_orbit_prefix(text)
        slash_mode = not orbit_mode and is_slash_prefix(text)
        if self.command_dock.property("orbitActive") != orbit_mode:
            self.command_dock.setProperty("orbitActive", orbit_mode)
            self.command_dock.style().unpolish(self.command_dock)
            self.command_dock.style().polish(self.command_dock)
        if orbit_mode:
            self.orbit_chip.setText("◈ ORBIT")
            self.orbit_chip.setVisible(True)
            self.prompt_glyph.setText("◈")
            self.composer_mode_hint.setText("Agent  ·  Project & Codebase")
            self.run_button.setText("Ask Orbit  ↵")
        elif slash_mode:
            self.orbit_chip.setText("/ SYSTEM")
            self.orbit_chip.setVisible(True)
            self.prompt_glyph.setText("/")
            self.composer_mode_hint.setText("System  ·  Slash Control")
            self.run_button.setText("Run /cmd  ↵")
        else:
            self.orbit_chip.setVisible(False)
            self.prompt_glyph.setText(">_")
            self.composer_mode_hint.setText("Interactive  ·  Shell & AI")
            self.run_button.setText("Run  ↵")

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
        self.dock_container.setMaximumWidth(16777215)
        self.bottom_dock_layout.addWidget(self.dock_container)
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
        self.input.setFont(font)
        if hasattr(self, "orbit_drawer"):
            self.orbit_drawer.apply_theme(self._theme(), font)
        self.name_label.setFont(QFont("Cascadia Code", 10, QFont.Bold))
        if self.native:
            self.native_console.setFont(font)
            theme = self._theme()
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
        focus = QApplication.focusWidget()
        self.input.setEnabled(not running)
        self.run_button.setEnabled(not running)
        self.clear_button.setEnabled(not running)
        self.cancel_button.setEnabled(running)
        self.cancel_button.setVisible(running)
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
