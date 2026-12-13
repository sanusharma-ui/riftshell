"""ui/main_window.py - Top-level RiftShell window orchestration.

Coordinates the left workspace rail/sidebar, multi-tab unified TerminalSessions,
and the right output-only OrbitPanel. Re-exports modular UI components for
backwards compatibility.
"""
from __future__ import annotations

import ctypes
import sys
from pathlib import Path

from PySide6.QtCore import (
    QEasingCurve,
    QEvent,
    QPoint,
    QPointF,
    QPropertyAnimation,
    QSettings,
    QSize,
    Qt,
    QThread,
    QTimer,
    Signal,
)
from PySide6.QtGui import (
    QColor,
    QFont,
    QIcon,
    QKeySequence,
    QLinearGradient,
    QPainter,
    QRadialGradient,
    QShortcut,
)
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QSplitter,
    QStackedWidget,
    QTabWidget,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from ai.code_writer import WriteResult
from ai.config import AIConfig
from ai.desktop_settings import (
    load_desktop_config,
    resolve_active_workspace_root,
    saved_telegram_token_exists,
)
from ai.telegram_control import TelegramControlService
from core.native_terminal import native_dependency_error  # noqa: F401
from core.shell import Shell
from ui.dialogs import (
    CommandExplorerDialog,
    CommandPalette,
    HistoryDialog,
    PluginsDialog,
    PreferencesDialog,
)
from ui.input_router import (
    ORBIT_ALIASES,
    SLASH_PREFIX,
    InputRoute,
    fuzzy_score,
    is_orbit_prefix,
    is_slash_prefix,
    pending_action_reply,
    route_input,
)
from ui.orbit import (
    FileWriteWorker,
    OrbitPanel,
    OrbitWorker,
    PreviewWorker,
    ToolWorker,
)
from ui.terminal import (
    CommandInput,
    CommandWorker,
    OrbitApprovalBar,
    TerminalSession,
)
from ui.themes import build_stylesheet, get_theme
from ui.widgets import (
    CustomTitleBar,
    HeroLogoWidget,
    HUDFrame,
    _make_vector_icon,
    _paint_hud_brackets,
    animate_dialog_flip_open,
)
from ui.workspace_explorer import WorkspaceExplorer
from update_ui import UpdateController
from version import __version__


class _ElidedStatusLabel(QLabel):
    """Status bar label with left padding and right-ellipsis overflow so text never clips at window edges."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._full_text = ""
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.setContentsMargins(12, 0, 8, 0)

    def setText(self, text: str) -> None:
        self._full_text = str(text or "")
        self.setToolTip(self._full_text)
        self._update_elided()

    def text(self) -> str:
        return self._full_text

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._update_elided()

    def _update_elided(self) -> None:
        avail = max(40, self.contentsRect().width())
        elided = self.fontMetrics().elidedText(self._full_text, Qt.ElideRight, avail)
        super().setText(elided)


class MainWindow(QMainWindow):
    telegram_command_received = Signal(str, object)
    _temp_monitor_signal = Signal(str, object)

    def __init__(self):
        super().__init__()
        self.setWindowFlags(Qt.Window | Qt.FramelessWindowHint)
        self.settings = QSettings("RiftShell", "RiftShell")
        self.preferences = self._load_preferences()
        self.telegram_service = TelegramControlService()
        self.telegram_command_received.connect(self._display_telegram_command)
        self._unsubscribe_temp_monitor = None
        self._temp_monitor_signal.connect(self._on_temp_monitor_update)
        try:
            import temp_monitor

            self._unsubscribe_temp_monitor = temp_monitor.get_monitor().subscribe(
                lambda ev_type, payload: self._temp_monitor_signal.emit(ev_type, payload)
            )
        except Exception:
            self._unsubscribe_temp_monitor = None
        self.theme = get_theme(self.preferences["theme"])
        self.history = self._load_history() if self.preferences["restore_history"] else []
        self._orbit_execution: tuple[TerminalSession, str] | None = None
        self._orbit_write_worker: FileWriteWorker | None = None
        self._pending_approval_state: tuple[bool, str, str] = (False, "", "")
        self._left_collapsed = True
        self._right_collapsed = True
        self._explorer_collapsed = False
        self._shown_once = False
        self._close_fade_done = False
        self._recent_projects_cache: list[str] | None = None
        self.setWindowTitle(f"RiftShell v{__version__} — Developer Workspace")
        icon_path = Path(__file__).resolve().parent.parent / "assets" / "icon.ico"
        if icon_path.exists():
            self.setWindowIcon(QIcon(str(icon_path)))
        self.resize(1460, 890)
        self.setMinimumSize(1080, 680)
        stylesheet = build_stylesheet(self.theme)
        self.setStyleSheet(stylesheet)
        if app := QApplication.instance():
            app.setStyleSheet(stylesheet)
        self.setFont(QFont("Segoe UI Variable Text", 10))
        self.update_controller = UpdateController(self)
        self._build_workspace()
        self._install_shortcuts()
        self.new_session()
        self._refresh_workspace()
        self.apply_theme(self.theme.key)
        if self.preferences.get("telegram_enabled"):
            QTimer.singleShot(0, lambda: self._configure_telegram(notify=False))
        QTimer.singleShot(3000, lambda: self.update_controller.check(silent=True))

    def _load_preferences(self) -> dict:
        try:
            ai = AIConfig.from_env()
            defaults = (
                ai.ai_provider, ai.groq_model, ai.ollama_base_url, ai.ollama_model,
                str(ai.workspace_root), ai.allow_outside_workspace,
                ai.openai_model, ai.openai_base_url,
                ai.nvidia_model, ai.nvidia_base_url, ai.nvidia_thinking,
            )
        except ValueError:
            defaults = (
                "auto", "llama-3.3-70b-versatile", "http://127.0.0.1:11434", "",
                str(Path.home()), False, "gpt-4.1", "",
                "", "https://integrate.api.nvidia.com/v1", "auto",
            )
        ollama_url = self.settings.value("ai/ollama_base_url", defaults[2], type=str)
        default_source = "colab" if "ngrok" in str(ollama_url).lower() else "local"
        ollama_source = self.settings.value("ai/ollama_source", default_source, type=str)
        return {
            "ai_provider": self.settings.value("ai/provider", defaults[0], type=str),
            "nvidia_model": self.settings.value("ai/nvidia_model", defaults[8], type=str),
            "nvidia_base_url": self.settings.value("ai/nvidia_base_url", defaults[9], type=str),
            "nvidia_thinking": self.settings.value("ai/nvidia_thinking", defaults[10], type=str),
            "openai_model": self.settings.value("ai/openai_model", defaults[6], type=str),
            "openai_base_url": self.settings.value("ai/openai_base_url", defaults[7], type=str),
            "groq_model": self.settings.value("ai/groq_model", defaults[1], type=str),
            "ollama_source": ollama_source,
            "ollama_base_url": ollama_url,
            "ollama_colab_url": self.settings.value(
                "ai/ollama_colab_url", ollama_url if ollama_source == "colab" else "", type=str
            ),
            "ollama_local_url": self.settings.value(
                "ai/ollama_local_url",
                ollama_url if ollama_source == "local" else "http://127.0.0.1:11434",
                type=str,
            ),
            "ollama_model": self.settings.value("ai/ollama_model", defaults[3], type=str),
            "workspace_root": self.settings.value("ai/workspace_root", defaults[4], type=str),
            "allow_outside_workspace": self.settings.value("ai/allow_outside_workspace", defaults[5], type=bool),
            "theme": self._stored_theme_key(),
            "font_family": self.settings.value("appearance/font_family", "JetBrains Mono", type=str),
            "font_size": self.settings.value("appearance/font_size", 11, type=int),
            "confirm_risky": self.settings.value("safety/confirm_risky", True, type=bool),
            "restore_history": self.settings.value("workspace/restore_history", True, type=bool),
            "telegram_enabled": self.settings.value("controls/telegram_enabled", False, type=bool),
            "telegram_allowed_user_ids": self.settings.value("controls/telegram_allowed_user_ids", "", type=str),
            "telegram_allow_unlisted_users": self.settings.value(
                "controls/telegram_allow_unlisted_users", False, type=bool
            ),
            "telegram_token_saved": self._telegram_token_saved(),
        }

    def _stored_theme_key(self) -> str:
        if not self.settings.value("appearance/calm_ui_v2", False, type=bool):
            self.settings.setValue("appearance/calm_ui_v2", True)
            self.settings.setValue("appearance/theme", "github-dark")
        stored = self.settings.value("appearance/theme", "github-dark", type=str)
        try:
            return get_theme(stored).key
        except KeyError:
            return "github-dark"

    def _telegram_token_saved(self) -> bool:
        try:
            return saved_telegram_token_exists()
        except Exception:
            return False

    def _load_history(self) -> list[str]:
        value = self.settings.value("workspace/history", [])
        return value if isinstance(value, list) else []

    def _build_workspace(self):
        self.title_bar = CustomTitleBar(self)
        self.title_bar.menu_btn.clicked.connect(self.show_hamburger_menu)
        self.title_bar.center_pill.clicked.connect(
            lambda: self.show_project_switcher_menu(
                self.title_bar.center_pill.mapToGlobal(QPoint(0, self.title_bar.center_pill.height() + 4))
            )
        )
        self.title_bar.files_toggle_btn.clicked.connect(self.toggle_file_explorer)
        self.title_bar.orbit_toggle_btn.clicked.connect(self.toggle_orbit)
        root = QSplitter(Qt.Horizontal)
        root.setHandleWidth(2)
        root.setChildrenCollapsible(False)

        self.left_panel_stack = QStackedWidget()
        self.left_rail = self._build_left_rail()
        self.sidebar_expanded = self._build_sidebar()
        self.left_panel_stack.addWidget(self.left_rail)
        self.left_panel_stack.addWidget(self.sidebar_expanded)
        root.addWidget(self.left_panel_stack)

        self.tabs = QTabWidget()
        self.tabs.setObjectName("workspaceTabs")
        self.tabs.setTabsClosable(True)
        self.tabs.setDocumentMode(True)
        self.tabs.setTabBarAutoHide(True)
        self.tabs.currentChanged.connect(self._refresh_workspace)
        self.tabs.tabCloseRequested.connect(self.close_session_at)
        root.addWidget(self.tabs)

        self.file_explorer = WorkspaceExplorer(self)
        self.file_explorer.setMinimumWidth(235)
        self.file_explorer.setMaximumWidth(340)
        self.file_explorer.file_activated.connect(self._on_explorer_file_activated)
        self.file_explorer.collapse_requested.connect(lambda: self.set_explorer_collapsed(True))
        self.file_explorer.project_menu_requested.connect(self.show_project_switcher_menu)
        self.file_explorer.open_folder_requested.connect(self.open_project_folder_dialog)
        root.addWidget(self.file_explorer)

        self.right_panel_stack = QStackedWidget()
        self.right_rail = self._build_right_rail()
        self.orbit = OrbitPanel(self.current_session)
        self.orbit.setMinimumWidth(330)
        self.orbit.action_requested.connect(self._run_orbit_action)
        self.orbit.output_ready.connect(self._show_orbit_output)
        self.orbit.activity_posted.connect(self._show_orbit_activity)
        self.orbit.stream_status.connect(self._show_orbit_stream_status)
        self.orbit.collapse_requested.connect(lambda: self.set_right_collapsed(True))
        self.orbit.approval_state_changed.connect(self._on_orbit_approval_state_changed)

        self.orbit_wrapper = QWidget()
        orbit_wrap_layout = QVBoxLayout(self.orbit_wrapper)
        orbit_wrap_layout.setContentsMargins(4, 8, 12, 10)
        orbit_wrap_layout.addWidget(self.orbit)

        self.right_panel_stack.addWidget(self.right_rail)
        self.right_panel_stack.addWidget(self.orbit_wrapper)
        root.addWidget(self.right_panel_stack)

        self.root_splitter = root
        self.set_left_collapsed(True)
        self.set_right_collapsed(True)

        container = QWidget()
        container.setObjectName("windowContainer")
        container_layout = QVBoxLayout(container)
        container_layout.setContentsMargins(0, 0, 0, 0)
        container_layout.setSpacing(0)
        container_layout.addWidget(self.title_bar)
        container_layout.addWidget(root, 1)
        self.setCentralWidget(container)

        self.status_label = _ElidedStatusLabel()
        self.statusBar().addWidget(self.status_label, 1)
        self.safety_label = QLabel("⛨  SAFE MODE")
        self.safety_label.setObjectName("statusPill")
        self.statusBar().addPermanentWidget(self.safety_label)
        self._refresh_rail_icons()

    def _build_left_rail(self) -> QWidget:
        wrapper = QWidget()
        wrapper.setFixedWidth(78)
        wrap_layout = QVBoxLayout(wrapper)
        wrap_layout.setContentsMargins(12, 8, 6, 10)
        wrap_layout.setSpacing(0)

        rail = QFrame()
        rail.setObjectName("leftRail")
        layout = QVBoxLayout(rail)
        layout.setContentsMargins(8, 14, 8, 14)
        layout.setSpacing(12)

        self.rail_new_btn = QPushButton()
        self.rail_new_btn.setObjectName("railPrimaryBtn")
        self.rail_new_btn.setFixedSize(44, 44)
        self.rail_new_btn.setIconSize(QSize(24, 24))
        self.rail_new_btn.setToolTip("New Terminal Session (Ctrl+Shift+T)")
        self.rail_new_btn.setCursor(Qt.PointingHandCursor)
        self.rail_new_btn.clicked.connect(self.new_session)
        layout.addWidget(self.rail_new_btn, 0, Qt.AlignHCenter)

        layout.addSpacing(4)

        self._left_rail_buttons: list[tuple[QPushButton, str]] = []
        rail_actions = [
            ("grid", "Command Palette (Ctrl+K)", self.open_palette),
            ("clock", "Command History", self.show_history),
            ("explorer", "Command Explorer", self.show_command_explorer),
            ("settings", "Workspace Settings (Ctrl+,)", self.open_settings),
            ("updates", "Check for Updates", lambda: self.update_controller.check(silent=False)),
            ("cube", "Manage Extensions", self.show_plugins),
        ]
        for icon_kind, tooltip, callback in rail_actions:
            btn = QPushButton()
            btn.setObjectName("railIconBtn")
            btn.setFixedSize(40, 40)
            btn.setIconSize(QSize(22, 22))
            btn.setToolTip(tooltip)
            btn.setCursor(Qt.PointingHandCursor)
            btn.clicked.connect(callback)
            layout.addWidget(btn, 0, Qt.AlignHCenter)
            self._left_rail_buttons.append((btn, icon_kind))

        layout.addStretch(1)

        self.expand_left_btn = QPushButton("»")
        self.expand_left_btn.setObjectName("railToggleBtn")
        self.expand_left_btn.setFixedSize(44, 40)
        self.expand_left_btn.setToolTip("Expand Sidebar")
        self.expand_left_btn.setCursor(Qt.PointingHandCursor)
        self.expand_left_btn.clicked.connect(lambda: self.set_left_collapsed(False))
        layout.addWidget(self.expand_left_btn, 0, Qt.AlignHCenter)

        wrap_layout.addWidget(rail)
        return wrapper

    def _build_right_rail(self) -> QWidget:
        wrapper = QWidget()
        wrapper.setFixedWidth(84)
        wrap_layout = QVBoxLayout(wrapper)
        wrap_layout.setContentsMargins(6, 8, 12, 10)
        wrap_layout.setSpacing(0)

        rail = QFrame()
        rail.setObjectName("rightRail")
        layout = QVBoxLayout(rail)
        layout.setContentsMargins(6, 14, 6, 14)
        layout.setSpacing(12)

        self.rail_orbit_btn = QToolButton()
        self.rail_orbit_btn.setObjectName("railCardBtn")
        self.rail_orbit_btn.setToolButtonStyle(Qt.ToolButtonTextUnderIcon)
        self.rail_orbit_btn.setText("Orbit")
        self.rail_orbit_btn.setIconSize(QSize(25, 25))
        self.rail_orbit_btn.setFixedSize(54, 60)
        self.rail_orbit_btn.setToolTip("Open Orbit AI Copilot (@orbit)")
        self.rail_orbit_btn.setCursor(Qt.PointingHandCursor)
        self.rail_orbit_btn.clicked.connect(self._open_orbit_from_rail)
        layout.addWidget(self.rail_orbit_btn, 0, Qt.AlignHCenter)

        self.rail_files_btn = QToolButton()
        self.rail_files_btn.setObjectName("railCardBtn")
        self.rail_files_btn.setToolButtonStyle(Qt.ToolButtonTextUnderIcon)
        self.rail_files_btn.setText("Files")
        self.rail_files_btn.setIconSize(QSize(23, 23))
        self.rail_files_btn.setFixedSize(54, 60)
        self.rail_files_btn.setToolTip("Toggle Project Files & Changes (Ctrl+B)")
        self.rail_files_btn.setCursor(Qt.PointingHandCursor)
        self.rail_files_btn.clicked.connect(self.toggle_file_explorer)
        layout.addWidget(self.rail_files_btn, 0, Qt.AlignHCenter)

        self.rail_modes_btn = QToolButton()
        self.rail_modes_btn.setObjectName("railCardBtn")
        self.rail_modes_btn.setToolButtonStyle(Qt.ToolButtonTextUnderIcon)
        self.rail_modes_btn.setText("Modes")
        self.rail_modes_btn.setIconSize(QSize(23, 23))
        self.rail_modes_btn.setFixedSize(54, 60)
        self.rail_modes_btn.setToolTip("Configure Orbit Execution Modes")
        self.rail_modes_btn.setCursor(Qt.PointingHandCursor)
        self.rail_modes_btn.clicked.connect(lambda: self.orbit._edit_modes())
        layout.addWidget(self.rail_modes_btn, 0, Qt.AlignHCenter)

        layout.addStretch(1)

        self.expand_right_btn = QPushButton("«")
        self.expand_right_btn.setObjectName("railToggleBtn")
        self.expand_right_btn.setFixedSize(44, 40)
        self.expand_right_btn.setToolTip("Expand Orbit Panel")
        self.expand_right_btn.setCursor(Qt.PointingHandCursor)
        self.expand_right_btn.clicked.connect(lambda: self.set_right_collapsed(False))
        layout.addWidget(self.expand_right_btn, 0, Qt.AlignHCenter)

        wrap_layout.addWidget(rail)
        return wrapper

    def _refresh_rail_icons(self):
        muted = self.theme.text if self.theme else "#F4F0FA"
        accent = self.theme.accent_alt if self.theme else "#C084FC"
        if hasattr(self, "rail_new_btn"):
            self.rail_new_btn.setIcon(_make_vector_icon("terminal", muted, accent, 24))
        for btn, kind in getattr(self, "_left_rail_buttons", []):
            btn.setIcon(_make_vector_icon(kind, muted, accent, 22))
        if hasattr(self, "rail_orbit_btn"):
            self.rail_orbit_btn.setIcon(_make_vector_icon("orbit", muted, accent, 25))
        if hasattr(self, "rail_files_btn"):
            self.rail_files_btn.setIcon(_make_vector_icon("files", muted, accent, 23))
        if hasattr(self, "rail_modes_btn"):
            self.rail_modes_btn.setIcon(_make_vector_icon("modes", muted, accent, 23))

    def _open_orbit_from_rail(self):
        self.set_right_collapsed(False)
        if session := self.current_session():
            if not session.input.text().strip():
                session.input.setText("@orbit ")
                session.input.setCursorPosition(len(session.input.text()))
            session.input.setFocus()

    def set_left_collapsed(self, collapsed: bool):
        self._left_collapsed = bool(collapsed)
        if self._left_collapsed:
            self.left_panel_stack.setVisible(False)
            self.left_panel_stack.setFixedWidth(0)
        else:
            self.left_panel_stack.setCurrentWidget(self.sidebar_expanded)
            self.left_panel_stack.setMinimumWidth(255)
            self.left_panel_stack.setMaximumWidth(320)
            self.left_panel_stack.setVisible(True)
        self._sync_splitter_sizes()

    def set_right_collapsed(self, collapsed: bool):
        self._right_collapsed = bool(collapsed)
        if self._right_collapsed:
            self.right_panel_stack.setVisible(False)
            self.right_panel_stack.setFixedWidth(0)
        else:
            self.right_panel_stack.setCurrentWidget(self.orbit_wrapper)
            self.right_panel_stack.setMinimumWidth(345)
            self.right_panel_stack.setMaximumWidth(490)
            self.right_panel_stack.setVisible(True)
        self._sync_splitter_sizes()

    def set_explorer_collapsed(self, collapsed: bool):
        self._explorer_collapsed = bool(collapsed)
        if hasattr(self, "file_explorer"):
            self.file_explorer.setVisible(not self._explorer_collapsed)
        self._sync_splitter_sizes()

    def toggle_file_explorer(self):
        self.set_explorer_collapsed(not self._explorer_collapsed)

    def recent_projects(self) -> list[str]:
        import json

        candidates: list[str] = []
        if self._recent_projects_cache is not None:
            candidates.extend(self._recent_projects_cache)

        raw_json = self.settings.value("workspace/recent_projects_json", "", type=str)
        raw: object = []
        if raw_json:
            try:
                raw = json.loads(raw_json)
            except ValueError:
                raw = []
        if not raw:
            legacy = self.settings.value("workspace/recent_projects", [])
            raw = [legacy] if isinstance(legacy, str) else (legacy if isinstance(legacy, list) else [])
        if isinstance(raw, list):
            for item in raw:
                if isinstance(item, str):
                    candidates.append(item)

        cleaned: list[str] = []
        seen: set[str] = set()
        for item in candidates:
            if not isinstance(item, str) or not item.strip():
                continue
            p = Path(item).expanduser().resolve(strict=False)
            key = str(p).lower()
            if p.is_dir() and key not in seen:
                seen.add(key)
                cleaned.append(str(p))
        self._recent_projects_cache = cleaned[:10]
        return list(self._recent_projects_cache)

    def record_recent_project(self, folder: Path | str) -> None:
        import json

        resolved = Path(folder).expanduser().resolve(strict=False)
        if not resolved.is_dir():
            return
        target_str = str(resolved)
        existing = [p for p in self.recent_projects() if p.lower() != target_str.lower()]
        updated = [target_str, *existing][:10]
        self._recent_projects_cache = list(updated)
        self.settings.setValue("workspace/recent_projects_json", json.dumps(updated))
        self.settings.sync()

    def switch_active_project(self, folder: Path | str) -> bool:
        resolved = Path(folder).expanduser().resolve(strict=False)
        if not resolved.is_dir():
            return False
        self.record_recent_project(resolved)
        session = self.current_session()
        if session is not None and hasattr(session, "switch_directory"):
            session.switch_directory(resolved)
        else:
            self.new_session(start_dir=resolved, title=resolved.name or str(resolved))
        if hasattr(self, "file_explorer"):
            if self._explorer_collapsed:
                self.set_explorer_collapsed(False)
            self.file_explorer.set_root(resolved, force=True)
        self._refresh_workspace()
        return True

    def open_project_folder_dialog(self, *, in_new_tab: bool = False) -> bool:
        session = self.current_session()
        start_dir = str(session.shell.ctx.cwd) if session else str(Path.home())
        chosen = QFileDialog.getExistingDirectory(self, "Open Project Folder", start_dir)
        if not chosen:
            return False
        target = Path(chosen).resolve(strict=False)
        self.record_recent_project(target)
        if in_new_tab or session is None:
            self.new_session(start_dir=target, title=target.name or str(target))
            return True
        return self.switch_active_project(target)

    def show_project_switcher_menu(self, global_pos: QPoint) -> None:
        menu = QMenu(self)
        open_act = menu.addAction("📁  Open Project Folder…\tCtrl+O")
        new_tab_act = menu.addAction("+   Open Folder in New Terminal Tab…")
        recents = self.recent_projects()
        current_cwd = ""
        if session := self.current_session():
            current_cwd = str(Path(session.shell.ctx.cwd).resolve(strict=False)).lower()
        recent_actions = {}
        if recents:
            menu.addSeparator()
            header_act = menu.addAction("Recent Projects")
            header_act.setEnabled(False)
            for proj in recents:
                name = Path(proj).name or proj
                mark = "✓  " if proj.lower() == current_cwd else "    "
                act = menu.addAction(f"{mark}{name}   —   {proj}")
                recent_actions[act] = Path(proj)
        chosen = menu.exec(global_pos)
        if chosen is None:
            return
        if chosen is open_act:
            self.open_project_folder_dialog(in_new_tab=False)
        elif chosen is new_tab_act:
            self.open_project_folder_dialog(in_new_tab=True)
        elif chosen in recent_actions:
            self.switch_active_project(recent_actions[chosen])

    def show_hamburger_menu(self) -> None:
        menu = QMenu(self)
        act_new = menu.addAction("+   New Terminal Session\tCtrl+Shift+T")
        act_open = menu.addAction("📁  Open Project Folder…\tCtrl+O")

        recents = self.recent_projects()
        recent_actions = {}
        if recents:
            recent_sub = menu.addMenu("Recent Projects")
            for proj in recents:
                name = Path(proj).name or proj
                act = recent_sub.addAction(f"{name}   ({proj})")
                recent_actions[act] = Path(proj)

        menu.addSeparator()
        files_label = "Hide Files Explorer\tCtrl+B" if not self._explorer_collapsed else "Show Files Explorer\tCtrl+B"
        orbit_label = "Show Orbit AI Panel" if self._right_collapsed else "Hide Orbit AI Panel"
        tools_label = "Show Tools Sidebar" if self._left_collapsed else "Hide Tools Sidebar"
        act_files = menu.addAction(files_label)
        act_orbit = menu.addAction(orbit_label)
        act_modes = menu.addAction("Orbit Execution Modes…")
        act_tools = menu.addAction(tools_label)

        menu.addSeparator()
        act_palette = menu.addAction("Command Palette…\tCtrl+K")
        act_history = menu.addAction("Command History…")
        act_explorer = menu.addAction("Command Explorer…")
        act_plugins = menu.addAction("Manage Extensions…")
        act_updates = menu.addAction("Check for Updates")
        menu.addSeparator()
        act_settings = menu.addAction("Workspace Settings…\tCtrl+,")

        pos = self.title_bar.menu_btn.mapToGlobal(QPoint(0, self.title_bar.menu_btn.height() + 4))
        chosen = menu.exec(pos)
        if chosen is None:
            return
        if chosen is act_new:
            self.new_session()
        elif chosen is act_open:
            self.open_project_folder_dialog()
        elif chosen in recent_actions:
            self.switch_active_project(recent_actions[chosen])
        elif chosen is act_files:
            self.toggle_file_explorer()
        elif chosen is act_orbit:
            self.toggle_orbit()
        elif chosen is act_modes:
            self.orbit._edit_modes()
        elif chosen is act_tools:
            self.set_left_collapsed(not self._left_collapsed)
        elif chosen is act_palette:
            self.open_palette()
        elif chosen is act_history:
            self.show_history()
        elif chosen is act_explorer:
            self.show_command_explorer()
        elif chosen is act_plugins:
            self.show_plugins()
        elif chosen is act_updates:
            self.update_controller.check(silent=False)
        elif chosen is act_settings:
            self.open_settings()

    def _on_explorer_file_activated(self, rel_path: str, _abs_path: str):
        session = self.current_session()
        if session is None:
            return
        current = session.input.text()
        if not current.strip():
            session.input.setText(f"@orbit {rel_path} ")
        elif current.endswith(" "):
            session.input.setText(f"{current}{rel_path} ")
        else:
            session.input.setText(f"{current} {rel_path} ")
        session.input.setCursorPosition(len(session.input.text()))
        session.input.setFocus()

    def _sync_splitter_sizes(self):
        if not hasattr(self, "root_splitter"):
            return
        total = max(1080, self.width())
        left_w = 0 if self._left_collapsed else 260
        explorer_w = 0 if getattr(self, "_explorer_collapsed", False) else 255
        right_w = 0 if self._right_collapsed else 360
        center_w = max(480, total - left_w - explorer_w - right_w)
        if hasattr(self, "file_explorer"):
            self.root_splitter.setSizes([left_w, center_w, explorer_w, right_w])
        else:
            self.root_splitter.setSizes([left_w, center_w, right_w])

    def _build_sidebar(self) -> QWidget:
        wrapper = QWidget()
        wrap_layout = QVBoxLayout(wrapper)
        wrap_layout.setContentsMargins(12, 8, 4, 10)
        wrap_layout.setSpacing(0)

        panel = HUDFrame()
        panel.setObjectName("sidebar")
        panel.setMinimumWidth(240)
        panel.setMaximumWidth(310)
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(16, 16, 16, 14)
        layout.setSpacing(6)

        brand_row = QHBoxLayout()
        brand = QLabel("RiftShell")
        brand.setObjectName("brand")
        brand_row.addWidget(brand)
        brand_row.addStretch()
        collapse_top_btn = QPushButton("«")
        collapse_top_btn.setObjectName("railToggleBtn")
        collapse_top_btn.setFixedSize(40, 34)
        collapse_top_btn.setToolTip("Collapse Sidebar")
        collapse_top_btn.setCursor(Qt.PointingHandCursor)
        collapse_top_btn.clicked.connect(lambda: self.set_left_collapsed(True))
        brand_row.addWidget(collapse_top_btn)
        layout.addLayout(brand_row)

        subtitle = QLabel("AI-NATIVE WINDOWS SHELL")
        subtitle.setObjectName("eyebrow")
        sf = subtitle.font()
        sf.setLetterSpacing(QFont.PercentageSpacing, 108)
        subtitle.setFont(sf)
        layout.addWidget(subtitle)
        layout.addSpacing(10)

        self.new_button = QPushButton("+   New Terminal Session")
        self.new_button.setObjectName("primaryButton")
        self.new_button.clicked.connect(self.new_session)
        layout.addWidget(self.new_button)
        layout.addSpacing(6)

        tools_title = QLabel("WORKSPACE TOOLS")
        tools_title.setObjectName("sectionTitle")
        layout.addWidget(tools_title)

        for label, callback in [
            ("⌘   Command Palette", self.open_palette),
            ("◷   Command History", self.show_history),
            ("⊞   Command Explorer", self.show_command_explorer),
            ("⚙   Workspace Settings", self.open_settings),
            ("↻   Check for Updates", lambda: self.update_controller.check(silent=False)),
        ]:
            button = QPushButton(label)
            button.setObjectName("navButton")
            button.clicked.connect(callback)
            layout.addWidget(button)

        layout.addSpacing(10)
        sessions_title = QLabel("ACTIVE SESSIONS")
        sessions_title.setObjectName("sectionTitle")
        stf = sessions_title.font()
        stf.setLetterSpacing(QFont.PercentageSpacing, 108)
        sessions_title.setFont(stf)
        layout.addWidget(sessions_title)

        self.session_list = QListWidget()
        self.session_list.setWordWrap(True)
        self.session_list.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.session_list.setMaximumHeight(165)
        self.session_list.itemClicked.connect(self._activate_session_item)
        self.session_list.itemDoubleClicked.connect(self._rename_session_item)
        layout.addWidget(self.session_list)

        layout.addSpacing(8)
        plugins_title = QLabel("EXTENSIONS")
        plugins_title.setObjectName("sectionTitle")
        ptf = plugins_title.font()
        ptf.setLetterSpacing(QFont.PercentageSpacing, 108)
        plugins_title.setFont(ptf)
        layout.addWidget(plugins_title)

        ext_card = QFrame()
        ext_card.setObjectName("extensionCard")
        ext_layout = QVBoxLayout(ext_card)
        ext_layout.setContentsMargins(10, 8, 10, 8)
        ext_layout.setSpacing(6)
        self.plugin_summary = QLabel()
        self.plugin_summary.setWordWrap(True)
        ext_layout.addWidget(self.plugin_summary)
        plugins_button = QPushButton("Manage Extensions…")
        plugins_button.setObjectName("navButton")
        plugins_button.clicked.connect(self.show_plugins)
        ext_layout.addWidget(plugins_button)
        layout.addWidget(ext_card)

        layout.addStretch()

        bottom_row = QHBoxLayout()
        hint = QLabel("Ctrl+K  Palette  ·  @orbit  Ask AI")
        hint.setWordWrap(True)
        hint.setObjectName("sessionPath")
        self.collapse_left_btn = QPushButton("«")
        self.collapse_left_btn.setObjectName("railToggleBtn")
        self.collapse_left_btn.setFixedSize(44, 38)
        self.collapse_left_btn.setToolTip("Collapse Sidebar")
        self.collapse_left_btn.setCursor(Qt.PointingHandCursor)
        self.collapse_left_btn.clicked.connect(lambda: self.set_left_collapsed(True))
        bottom_row.addWidget(hint, 1)
        bottom_row.addWidget(self.collapse_left_btn)
        layout.addLayout(bottom_row)

        wrap_layout.addWidget(panel)
        return wrapper

    def _install_shortcuts(self):
        QShortcut(QKeySequence("Ctrl+K"), self, activated=self.open_palette)
        QShortcut(QKeySequence("Ctrl+O"), self, activated=self.open_project_folder_dialog)
        QShortcut(QKeySequence("Ctrl+B"), self, activated=self.toggle_file_explorer)
        QShortcut(QKeySequence("Ctrl+Shift+T"), self, activated=self.new_session)
        QShortcut(QKeySequence("Ctrl+,"), self, activated=self.open_settings)
        QShortcut(QKeySequence("Ctrl+L"), self, activated=lambda: self.current_session() and self.current_session().clear_console())
        QShortcut(QKeySequence("Ctrl+Shift+C"), self, activated=lambda: self.current_session() and self.current_session().copy_output())

    def new_session(self, start_dir: Path | None = None, title: str | None = None):
        default_dir = Path.cwd()
        if getattr(sys, "frozen", False):
            chosen = Path(self.preferences["workspace_root"])
            default_dir = chosen if chosen.is_dir() else Path.home()
        shell = Shell(start_dir=start_dir or default_dir)
        shell.ctx.current_theme = self.preferences["theme"]
        shell.ctx.history = self.history[-300:]
        session = TerminalSession(shell, title or f"Terminal {self.tabs.count() + 1}", self.preferences, self.tabs)
        session.history_added.connect(self.record_history)
        session.session_changed.connect(self._refresh_workspace)
        session.close_requested.connect(self.close_session)
        session.command_completed.connect(
            lambda command, result, source=session: self._on_terminal_command_complete(source, command, result)
        )
        session.orbit_requested.connect(
            lambda prompt, source=session: self._on_session_orbit_prompt(source, prompt)
        )
        session.orbit_focus_requested.connect(self._on_session_orbit_focus)
        session.orbit_decision_requested.connect(self._on_session_orbit_decision)
        session.approval_bar.approved.connect(self.orbit.approve)
        session.approval_bar.rejected.connect(self.orbit.reject_pending)
        self.tabs.setCurrentIndex(self.tabs.addTab(session, session.title))
        self._refresh_workspace()
        session.input.setFocus()

    def _on_session_orbit_prompt(self, session: TerminalSession, prompt: str):
        self.orbit.submit_prompt(prompt, session=session)

    def _on_session_orbit_focus(self):
        if session := self.current_session():
            if hasattr(session, "_settle_to_bottom"):
                session._settle_to_bottom()
            session.append_system("Type your question or task after @orbit and press Enter.")
            session.input.setFocus()

    def _on_session_orbit_decision(self, decision: str):
        if decision == "approve":
            self.orbit.approve()
        elif decision == "reject":
            self.orbit.reject_pending()

    def _on_orbit_approval_state_changed(self, active: bool, headline: str, detail: str):
        self._pending_approval_state = (active, headline, detail)
        self._sync_session_approval_bars()

    def _sync_session_approval_bars(self):
        active, headline, detail = self._pending_approval_state
        current = self.current_session()
        target = self.orbit.task_session or current
        for index in range(self.tabs.count()):
            tab = self.tabs.widget(index)
            if not isinstance(tab, TerminalSession):
                continue
            if active and (tab is current or tab is target):
                tab.show_orbit_approval(headline, detail)
            else:
                tab.clear_orbit_approval()

    def current_session(self) -> TerminalSession | None:
        widget = self.tabs.currentWidget()
        return widget if isinstance(widget, TerminalSession) else None

    def close_session_at(self, index: int):
        session = self.tabs.widget(index)
        if isinstance(session, TerminalSession):
            self.close_session(session)

    def close_session(self, session: TerminalSession):
        if session is self.orbit.task_session:
            if self.orbit.executing or not self.orbit.can_accept_input:
                QMessageBox.warning(
                    self,
                    "Orbit task in progress",
                    "Stop Orbit and wait for the current step before closing this session.",
                )
                return
            self.orbit.stop_task()
        if not session.can_close():
            return
        if not session.shutdown():
            QTimer.singleShot(100, lambda: self.close_session(session))
            return
        index = self.tabs.indexOf(session)
        if index < 0:
            return
        self.tabs.removeTab(index)
        session.deleteLater()
        if self.tabs.count() == 0:
            self.new_session()
        self._refresh_workspace()

    def _refresh_workspace(self, *_):
        session = self.current_session()
        self.session_list.blockSignals(True)
        self.session_list.clear()
        for index in range(self.tabs.count()):
            tab = self.tabs.widget(index)
            if not isinstance(tab, TerminalSession):
                continue
            status_dot = "●" if tab.is_busy else "○"
            item = QListWidgetItem(f"{status_dot}   {tab.title}")
            item.setData(Qt.UserRole, index)
            item.setToolTip(str(tab.shell.ctx.cwd))
            self.session_list.addItem(item)
            if tab is session:
                self.session_list.setCurrentItem(item)
            self.tabs.setTabText(index, tab.title)
        self.session_list.blockSignals(False)
        if session:
            self.record_recent_project(session.shell.ctx.cwd)
            if hasattr(self, "title_bar"):
                current_cwd = str(session.shell.ctx.cwd)
                folder_name = Path(current_cwd).name or current_cwd
                self.title_bar.set_workspace_text(f"📁  {folder_name}  ▾")
            if hasattr(session, "refresh_workspace_context"):
                session.refresh_workspace_context()
            if hasattr(self, "file_explorer"):
                self.file_explorer.apply_theme(self.theme)
                self.file_explorer.set_root(session.shell.ctx.cwd)
            plugins = session.shell.ctx.plugins
            loaded = len(plugins.loaded) if plugins else 0
            failed = len(plugins.failed) if plugins else 0
            self.plugin_summary.setText(f"{loaded} active  ·  {failed} attention")
            status_str = "● READY" if not session.is_busy else "● RUNNING"
            shell_tag = "PowerShell ConPTY" if session.native else "Fallback Shell"
            self.status_label.setText(
                f"{status_str}    │    {session.shell.ctx.cwd}    │    {shell_tag} · /slash · @orbit"
            )
        if hasattr(self, "safety_label"):
            self.safety_label.setText("⛨  SAFE MODE" if self.preferences.get("confirm_risky", True) else "⚡  FAST MODE")
        if hasattr(self, "_pending_approval_state"):
            self._sync_session_approval_bars()

    def _activate_session_item(self, item):
        self.tabs.setCurrentIndex(item.data(Qt.UserRole))

    def _rename_session_item(self, item):
        session = self.tabs.widget(item.data(Qt.UserRole))
        if not isinstance(session, TerminalSession):
            return
        value, accepted = QInputDialog.getText(self, "Rename session", "Session name", text=session.title)
        if accepted and value.strip():
            session.set_title(value.strip())

    def record_history(self, command: str):
        if command and (not self.history or self.history[-1] != command):
            self.history.append(command)
        self.history = self.history[-500:]
        self.settings.setValue("workspace/history", self.history)

    def _exec_dialog_flip(self, dialog: QDialog) -> int:
        animate_dialog_flip_open(dialog, self)
        return dialog.exec()

    def open_palette(self):
        session = self.current_session()
        if not session:
            return
        palette = CommandPalette(session.shell, self)
        palette.command_chosen.connect(lambda command: self._insert_command(command))
        palette.action_chosen.connect(self._handle_palette_action)
        self._exec_dialog_flip(palette)

    def _insert_command(self, command: str):
        session = self.current_session()
        if session:
            if session.is_busy and not command.startswith(("@", "/")):
                return
            if command.startswith("@") and self._right_collapsed:
                self.set_right_collapsed(False)
            suffix = " " if command.startswith("@") or " " in command else ""
            session.input.setText(command + suffix)
            session.input.setCursorPosition(len(session.input.text()))
            session.input.setFocus()

    def _handle_palette_action(self, action: str):
        callbacks = {
            "New terminal session": self.new_session,
            "Open settings": self.open_settings,
            "Toggle Orbit": self.toggle_orbit,
            "Show plugins": self.show_plugins,
            "Check for updates": lambda: self.update_controller.check(silent=False),
        }
        if callback := callbacks.get(action):
            callback()

    def show_history(self):
        session = self.current_session()
        dialog = HistoryDialog(self.history, self)

        def on_entry(entry: str):
            if session:
                session.input.setText(entry)
                session.input.setCursorPosition(len(entry))
                session.input.setFocus()

        dialog.entry_chosen.connect(on_entry)
        self._exec_dialog_flip(dialog)

    def show_command_explorer(self):
        session = self.current_session()
        if not session:
            return
        dialog = CommandExplorerDialog(session.shell, self)
        dialog.command_chosen.connect(self._insert_command)
        self._exec_dialog_flip(dialog)

    def open_settings(self):
        dialog = PreferencesDialog(self.preferences, self)
        dialog.preferences_saved.connect(self.save_preferences)
        self._exec_dialog_flip(dialog)

    def save_preferences(self, preferences: dict):
        self.preferences = preferences
        for key, value in preferences.items():
            if key in {
                "ai_provider", "nvidia_model", "nvidia_base_url", "nvidia_thinking", "openai_model", "openai_base_url",
                "groq_model", "ollama_source", "ollama_base_url",
                "ollama_colab_url", "ollama_local_url", "ollama_model",
                "workspace_root", "allow_outside_workspace",
            }:
                setting = "provider" if key == "ai_provider" else key
                self.settings.setValue(f"ai/{setting}", value)
            elif key in {"telegram_enabled", "telegram_allowed_user_ids", "telegram_allow_unlisted_users"}:
                self.settings.setValue(f"controls/{key}", value)
            else:
                group = (
                    "appearance" if key in {"theme", "font_family", "font_size"}
                    else "safety" if key == "confirm_risky"
                    else "workspace"
                )
                self.settings.setValue(f"{group}/{key}", value)
        self.settings.sync()
        if self.orbit.can_accept_input:
            self.orbit.planner = None
        self.preferences["telegram_token_saved"] = self._telegram_token_saved()
        self._configure_telegram()
        self.apply_theme(preferences["theme"])
        self.setFont(QFont("Segoe UI Variable Text", 10))
        for index in range(self.tabs.count()):
            if session := self.tabs.widget(index):
                session.apply_preferences(preferences)

    def _configure_telegram(self, notify: bool = True):
        if not self.preferences.get("telegram_enabled"):
            self.telegram_service.stop()
            return
        try:
            self.telegram_service.start(
                load_desktop_config(),
                on_error=self._telegram_error,
                on_command_completed=self._telegram_command_completed,
            )
            self.status_label.setText("Telegram control enabled")
            if notify:
                QMessageBox.information(self, "Telegram connected", "Telegram connected")
        except Exception as exc:
            self.preferences["telegram_enabled"] = False
            self.settings.setValue("controls/telegram_enabled", False)
            self.status_label.setText("Telegram control is disabled")
            QMessageBox.warning(self, "Telegram connection failed", str(exc))

    def _telegram_error(self, error: Exception):
        QTimer.singleShot(0, lambda: self.status_label.setText(f"Telegram stopped: {error}"))

    def _telegram_command_completed(self, command: str, result):
        self.telegram_command_received.emit(command, result)

    def _display_telegram_command(self, command: str, result):
        session = self.current_session()
        if session is not None:
            session.append_external_command(command, result)

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == QEvent.WindowStateChange:
            if hasattr(self, "title_bar"):
                self.title_bar.update_max_icon(self.isMaximized())

    def paintEvent(self, event):
        super().paintEvent(event)
        theme = getattr(self, "theme", None)
        if not theme:
            return
        w, h = float(self.width()), float(self.height())
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)

        if theme.key == "ember-grove":
            base = QLinearGradient(0, 0, 0, h)
            base.setColorAt(0.0, QColor("#0A080B"))
            base.setColorAt(0.6, QColor("#080D0D"))
            base.setColorAt(1.0, QColor("#050A09"))
            painter.fillRect(self.rect(), base)

            top_left = QRadialGradient(QPointF(0, 0), 900.0)
            top_left.setColorAt(0.0, QColor(80, 35, 45, 115))
            top_left.setColorAt(0.6, QColor(80, 35, 45, 52))
            top_left.setColorAt(1.0, QColor(80, 35, 45, 0))
            painter.fillRect(self.rect(), top_left)

            bottom_right = QRadialGradient(QPointF(w, h), 900.0)
            bottom_right.setColorAt(0.0, QColor(20, 110, 85, 77))
            bottom_right.setColorAt(0.6, QColor(20, 110, 85, 31))
            bottom_right.setColorAt(1.0, QColor(20, 110, 85, 0))
            painter.fillRect(self.rect(), bottom_right)
        elif theme.key == "midnight-aurora":
            base = QLinearGradient(0, h, w, 0)
            base.setColorAt(0.0, QColor("#04060D"))
            base.setColorAt(0.5, QColor("#07111F"))
            base.setColorAt(1.0, QColor("#03070A"))
            painter.fillRect(self.rect(), base)

            top_left = QRadialGradient(QPointF(w * 0.15, h * 0.10), 900.0)
            top_left.setColorAt(0.0, QColor(20, 90, 140, 115))
            top_left.setColorAt(0.6, QColor(20, 90, 140, 52))
            top_left.setColorAt(1.0, QColor(20, 90, 140, 0))
            painter.fillRect(self.rect(), top_left)

            bottom_right = QRadialGradient(QPointF(w * 0.90, h * 0.90), 800.0)
            bottom_right.setColorAt(0.0, QColor(0, 150, 140, 77))
            bottom_right.setColorAt(0.6, QColor(0, 150, 140, 31))
            bottom_right.setColorAt(1.0, QColor(0, 150, 140, 0))
            painter.fillRect(self.rect(), bottom_right)
        elif theme.key == "vscode-dark-plus":
            base = QLinearGradient(0, h, w, 0)
            base.setColorAt(0.0, QColor("#1E0B26"))
            base.setColorAt(0.42, QColor("#0A0711"))
            base.setColorAt(0.75, QColor("#0B101D"))
            base.setColorAt(1.0, QColor("#152435"))
            painter.fillRect(self.rect(), base)

            g_top_right = QRadialGradient(QPointF(w * 0.85, h * 0.14), max(w, h) * 0.52)
            g_top_right.setColorAt(0.0, QColor(48, 108, 142, 72))
            g_top_right.setColorAt(0.45, QColor(30, 64, 96, 32))
            g_top_right.setColorAt(1.0, QColor(10, 7, 17, 0))
            painter.fillRect(self.rect(), g_top_right)

            g_bot_left = QRadialGradient(QPointF(w * 0.14, h * 0.88), max(w, h) * 0.56)
            g_bot_left.setColorAt(0.0, QColor(156, 39, 128, 78))
            g_bot_left.setColorAt(0.45, QColor(98, 24, 92, 36))
            g_bot_left.setColorAt(1.0, QColor(10, 7, 17, 0))
            painter.fillRect(self.rect(), g_bot_left)

            g_bot_right = QRadialGradient(QPointF(w * 0.90, h * 0.86), max(w, h) * 0.44)
            g_bot_right.setColorAt(0.0, QColor(126, 34, 140, 56))
            g_bot_right.setColorAt(1.0, QColor(10, 7, 17, 0))
            painter.fillRect(self.rect(), g_bot_right)
        painter.end()

    def apply_theme(self, theme_key: str):
        try:
            self.theme = get_theme(theme_key)
        except KeyError:
            return
        self.preferences["theme"] = self.theme.key
        self.settings.setValue("appearance/theme", self.theme.key)
        stylesheet = build_stylesheet(self.theme)
        self.setStyleSheet(stylesheet)
        if app := QApplication.instance():
            app.setStyleSheet(stylesheet)
        self._refresh_rail_icons()
        if sys.platform == "win32":
            try:
                hwnd = int(self.winId())
                dark_val = ctypes.c_int(1)
                ctypes.windll.dwmapi.DwmSetWindowAttribute(
                    ctypes.c_void_p(hwnd),
                    ctypes.c_uint32(20),
                    ctypes.byref(dark_val),
                    ctypes.sizeof(dark_val),
                )
                corner_pref = ctypes.c_int(2)
                ctypes.windll.dwmapi.DwmSetWindowAttribute(
                    ctypes.c_void_p(hwnd),
                    ctypes.c_uint32(33),
                    ctypes.byref(corner_pref),
                    ctypes.sizeof(corner_pref),
                )
                h = self.theme.bg.lstrip("#")
                if len(h) == 6:
                    r, g, b = int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
                    color = ctypes.c_uint32((b << 16) | (g << 8) | r)
                    ctypes.windll.dwmapi.DwmSetWindowAttribute(
                        ctypes.c_void_p(hwnd),
                        ctypes.c_uint32(35),
                        ctypes.byref(color),
                        ctypes.sizeof(color),
                    )
            except Exception:
                pass
        for index in range(self.tabs.count()):
            if session := self.tabs.widget(index):
                session.shell.ctx.current_theme = self.theme.key
                session.apply_preferences(self.preferences)
                if hasattr(session, "hero_logo"):
                    session.hero_logo.update()
        self._refresh_workspace()
        self.update()

    def show_plugins(self):
        session = self.current_session()
        if not session:
            return
        dialog = PluginsDialog(session.shell.ctx.plugins, self)
        self._exec_dialog_flip(dialog)

    def toggle_orbit(self):
        self.set_right_collapsed(not self._right_collapsed)

    def _on_temp_monitor_update(self, event_type: str, payload: object):
        """Push live structured Orbit telemetry directly to the main-screen drawer (not OrbitPanel)."""
        if event_type == "reset":
            return
        try:
            import temp_monitor

            rid = payload.get("run_id") if isinstance(payload, dict) else None
            snapshot = temp_monitor.get_monitor().get_run_snapshot(rid)
        except Exception:
            return
        if not snapshot:
            return
        session = getattr(self.orbit, "task_session", None) or self.current_session()
        if session is None or self.tabs.indexOf(session) < 0:
            return
        drawer = getattr(session, "orbit_drawer", None)
        if drawer is None:
            return
        if hasattr(session, "_settle_to_bottom"):
            session._settle_to_bottom()
        if hasattr(session, "console_stack") and hasattr(session, "console") and not session.is_busy:
            session.console_stack.setCurrentWidget(session.console)
        drawer.sync_telemetry(snapshot)

    def _show_orbit_stream_status(self, text: str):
        if not text:
            return
        self.status_label.setText(text)
        session = getattr(self.orbit, "task_session", None) or self.current_session()
        if (
            session is not None
            and self.tabs.indexOf(session) >= 0
            and hasattr(session, "orbit_drawer")
            and not session.orbit_drawer.isHidden()
        ):
            session.orbit_drawer.set_stream_status(text)

    def _show_orbit_activity(self, session, kind: str, text: str):
        """Route live Orbit instructions and +/- code diffs into the main-screen collapsible drawer."""
        if kind in {"write", "diff", "done_run"} and hasattr(self, "file_explorer"):
            if session is self.current_session():
                self.file_explorer.set_root(session.shell.ctx.cwd, force=True)
        if self.tabs.indexOf(session) < 0:
            return
        if hasattr(session, "_settle_to_bottom"):
            session._settle_to_bottom()
        if hasattr(session, "console_stack") and hasattr(session, "console") and not session.is_busy:
            session.console_stack.setCurrentWidget(session.console)
        drawer = getattr(session, "orbit_drawer", None)
        if drawer is not None:
            if kind == "start":
                drawer.reset_run(text)
            elif kind == "plan_ready":
                drawer.finish_run("ROADMAP", text)
                drawer.set_expanded(False)
            elif kind == "done_run":
                drawer.finish_run("DONE", text)
            elif kind == "fail_run":
                drawer.finish_run("STOPPED", text)
            else:
                drawer.add_event(kind, text)
            return
        theme = session._theme()
        color = {
            "phase": theme.accent,
            "step": theme.accent,
            "ok": theme.success,
            "write": theme.success,
            "patch": theme.accent_alt,
            "plan": theme.accent,
            "warn": theme.error,
            "error": theme.error,
        }.get(kind, theme.muted)
        session.append_html(text.replace("`", ""), color, "◈")

    def _show_orbit_output(self, session, text):
        """Render Orbit responses, roadmaps, and completion reports on the main terminal screen."""
        if self.tabs.indexOf(session) >= 0:
            if hasattr(session, "_settle_to_bottom"):
                session._settle_to_bottom()
            if hasattr(session, "console_stack") and hasattr(session, "console") and not session.is_busy:
                session.console_stack.setCurrentWidget(session.console)
            if hasattr(session, "orbit_drawer") and session.orbit_drawer is not None:
                session.orbit_drawer.set_final_answer(text)
            session.append_html(text, session._theme().text, "◈ Orbit")

    def _run_orbit_action(self, action, approval_granted: bool = False, expected_snapshots=None):
        if session := self.orbit.task_session:
            if session.is_busy:
                self.orbit.executing = False
                self.orbit.stop_task()
                self.orbit._append(
                    "Orbit",
                    "The active terminal is busy. Wait for the current command to finish, then try again.",
                )
                self.orbit.status.setText("Waiting for the active terminal to become available.")
                return
            if session.native and not session.native.context_available:
                self.orbit.executing = False
                self.orbit.stop_task()
                self.orbit._append(
                    "Orbit",
                    "The terminal is in a non-filesystem PowerShell location. Return to a filesystem folder before I perform workspace actions.",
                )
                return
            if action.action == "code_write":
                if not approval_granted:
                    self.orbit.executing = False
                    self.orbit.stop_task()
                    self.orbit._append("Orbit", "File changes require review and approval before they can be applied.")
                    return
                if self._orbit_write_worker and self._orbit_write_worker.isRunning():
                    self.orbit.executing = False
                    self.orbit.stop_task()
                    self.orbit._append("Orbit", "Another file update is already in progress.")
                    return
                task = self.orbit.task
                config = task.planner.config if task and task.planner else load_desktop_config()
                active_ws = resolve_active_workspace_root(config.workspace_root, session.shell.ctx.cwd)
                self._orbit_write_worker = FileWriteWorker(
                    action.files,
                    active_ws,
                    config.allow_outside_workspace,
                    session.shell.ctx.cwd,
                    expected_snapshots,
                    self,
                    run_id=getattr(task, "run_id", "") if task else "",
                )
                self._orbit_write_worker.result_ready.connect(self.orbit.show_write_result)
                self._orbit_write_worker.finished.connect(self._clear_orbit_write_worker)
                self._orbit_write_worker.start()
                return
            if action.action in {"tool", "browser", "screenshot"}:
                from ai.orbit_bridge import OrbitBridge
                bridge = OrbitBridge(session.shell)
                worker = ToolWorker(bridge, action, self)

                def _on_tool_done(res, act=action, w=worker):
                    w.deleteLater()
                    from ai.audit import audit_action
                    from ai.risk import classify_risk
                    task_taint = getattr(self.orbit.task, "taint", None) if self.orbit.task else None
                    is_tainted = bool(task_taint and task_taint.is_tainted)
                    arg_desc = act.command or f"{act.tool} {act.tool_args}".strip()
                    tier = classify_risk(act.action, arg_desc, "local", taint=task_taint).tier
                    audit_action(
                        "local",
                        None,
                        f"{act.action}:{getattr(act, 'tool', '')}",
                        tier,
                        "success" if res.success else "failed",
                        success=bool(res.success),
                        args=arg_desc,
                        tainted=is_tainted,
                    )
                    self.orbit.show_execution_result(act.command or getattr(act, "tool", act.action), res)

                def _on_tool_fail(err, act=action, w=worker):
                    w.deleteLater()
                    from core.base import CommandResult
                    res = CommandResult(output=f"Tool execution error: {err}", success=False)
                    self.orbit.show_execution_result(act.command or getattr(act, "tool", act.action), res)

                worker.result_ready.connect(_on_tool_done)
                worker.failed.connect(_on_tool_fail)
                worker.start()
                return
            if action.action != "shell":
                self.orbit.executing = False
                self.orbit.stop_task()
                return
            command = action.command
            self._orbit_execution = (session, command)
            session.input.setText(command)
            if not session.run_command(approval_granted=approval_granted, from_orbit=True):
                self._orbit_execution = None
                self.orbit.executing = False
                self.orbit.stop_task()
            elif command.lower().strip() in {"clear", "cls"} and not session._active_native:
                self._orbit_execution = None
                self.orbit.show_execution_result(command, WriteResult("Terminal cleared.", True))

    def _clear_orbit_write_worker(self):
        worker = self._orbit_write_worker
        self._orbit_write_worker = None
        if worker:
            worker.deleteLater()

    def _on_terminal_command_complete(self, session: TerminalSession, command: str, result):
        if self._orbit_execution != (session, command):
            return
        self._orbit_execution = None
        from ai.audit import audit_action
        from ai.risk import classify_risk

        task_taint = getattr(self.orbit.task, "taint", None) if self.orbit.task else None
        is_tainted = bool(task_taint and task_taint.is_tainted)
        tier = classify_risk("shell", command, "local", taint=task_taint).tier
        audit_action(
            "local",
            None,
            "shell",
            tier,
            "success" if getattr(result, "success", False) else "failed",
            success=bool(getattr(result, "success", False)),
            args=command,
            tainted=is_tainted,
        )
        self.orbit.show_execution_result(command, result)

    @staticmethod
    def _animations_enabled() -> bool:
        app = QApplication.instance()
        if app is None:
            return False
        return app.platformName().lower() not in {"offscreen", "minimal"}

    def showEvent(self, event):
        super().showEvent(event)
        if not self._shown_once:
            self._shown_once = True
            if self._animations_enabled():
                self.setWindowOpacity(0.0)
                anim = QPropertyAnimation(self, b"windowOpacity", self)
                anim.setDuration(185)
                anim.setStartValue(0.0)
                anim.setEndValue(1.0)
                anim.setEasingCurve(QEasingCurve.OutCubic)
                self._open_anim = anim
                anim.start()
        elif self.windowOpacity() < 0.99 and not getattr(self, "_close_fade_running", False):
            self.setWindowOpacity(1.0)

    def animate_minimize(self) -> None:
        if not self._animations_enabled() or not self.isVisible():
            self.showMinimized()
            return
        anim = QPropertyAnimation(self, b"windowOpacity", self)
        anim.setDuration(120)
        anim.setStartValue(self.windowOpacity())
        anim.setEndValue(0.0)
        anim.setEasingCurve(QEasingCurve.InCubic)

        def _finish_min():
            self.showMinimized()
            self.setWindowOpacity(1.0)

        anim.finished.connect(_finish_min)
        self._min_anim = anim
        anim.start()

    def closeEvent(self, event):
        if self._close_fade_done:
            event.accept()
            return
        if getattr(self, "_close_fade_running", False):
            event.ignore()
            return
        active_orbit_worker = (
            self.orbit.worker is not None
            and self.orbit.worker.isRunning()
            and self.orbit.task is not None
            and not self.orbit.task.stopped
        )
        active_agent_worker = (
            self.orbit._agent_worker is not None
            and self.orbit._agent_worker.isRunning()
            and not self.orbit._agent_worker.stopped
        )
        if active_orbit_worker or active_agent_worker:
            QMessageBox.warning(
                self,
                "Orbit is thinking",
                "Stop the task and wait for the current model request to return before closing.",
            )
            event.ignore()
            return
        self.orbit.stop_task()
        for lingering in self.orbit.findChildren(QThread):
            if lingering.isRunning():
                lingering.wait(150)
                if lingering.isRunning():
                    lingering.setParent(None)
        if self._orbit_write_worker and self._orbit_write_worker.isRunning():
            QMessageBox.warning(
                self,
                "File changes in progress",
                "Wait for Orbit to finish applying the approved file changes.",
            )
            event.ignore()
            return
        for index in range(self.tabs.count()):
            if session := self.tabs.widget(index):
                if session.is_busy:
                    if not session.can_close():
                        event.ignore()
                        return
        stopped = True
        for index in range(self.tabs.count()):
            session = self.tabs.widget(index)
            if session and not session.shutdown():
                stopped = False
        if not stopped:
            event.ignore()
            QTimer.singleShot(100, self.close)
            return
        self.telegram_service.stop()
        if callable(self._unsubscribe_temp_monitor):
            try:
                self._unsubscribe_temp_monitor()
            except Exception:
                pass
            self._unsubscribe_temp_monitor = None
        self.settings.sync()
        if self._animations_enabled() and self.isVisible():
            event.ignore()
            self._close_fade_running = True
            anim = QPropertyAnimation(self, b"windowOpacity", self)
            anim.setDuration(155)
            anim.setStartValue(max(0.15, self.windowOpacity()))
            anim.setEndValue(0.0)
            anim.setEasingCurve(QEasingCurve.InCubic)

            def _complete_close():
                self._close_fade_running = False
                self._close_fade_done = True
                self.close()

            anim.finished.connect(_complete_close)
            self._close_anim = anim
            anim.start()
            return
        event.accept()


__all__ = [
    "CommandExplorerDialog",
    "CommandInput",
    "CommandPalette",
    "CommandWorker",
    "CustomTitleBar",
    "FileWriteWorker",
    "HUDFrame",
    "HeroLogoWidget",
    "HistoryDialog",
    "InputRoute",
    "MainWindow",
    "ORBIT_ALIASES",
    "OrbitApprovalBar",
    "OrbitPanel",
    "OrbitWorker",
    "PluginsDialog",
    "PreferencesDialog",
    "PreviewWorker",
    "SLASH_PREFIX",
    "TerminalSession",
    "ToolWorker",
    "_make_vector_icon",
    "_paint_hud_brackets",
    "animate_dialog_flip_open",
    "fuzzy_score",
    "is_orbit_prefix",
    "is_slash_prefix",
    "pending_action_reply",
    "route_input",
]
