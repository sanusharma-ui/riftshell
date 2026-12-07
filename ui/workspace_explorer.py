"""ui/workspace_explorer.py - Calm Copilot-style automatic Project Files & Changes explorer."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

from PySide6.QtCore import QPoint, QPointF, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QBrush, QColor, QFont, QIcon, QPainter, QPen, QPixmap
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QStackedWidget,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

DIMMED_NAMES: frozenset[str] = frozenset(
    {
        "__pycache__",
        ".ai_backups",
        ".git",
        ".mypy_cache",
        ".next",
        ".nuxt",
        ".pytest_cache",
        ".pytest_temp",
        ".riftshell",
        ".riftshell_notes",
        ".riftshell_state",
        ".ruff_cache",
        ".tox",
        ".venv",
        ".venv-build",
        "build",
        "coverage",
        "dist",
        "logs",
        "node_modules",
        "out",
        "target",
        "venv",
        ".riftshell_ai_memory.json",
        ".sanushell_ai_memory.json",
    }
)

_DUMMY_ROLE = Qt.UserRole + 1
_PATH_ROLE = Qt.UserRole + 2
_IS_DIR_ROLE = Qt.UserRole + 3
_ICON_CACHE: dict[tuple[str, bool], QIcon] = {}


def _file_badge_spec(name: str, is_dir: bool) -> tuple[str, str]:
    """Return ``(kind_tag, hex_color)`` for crisp VS-Code-style miniature file icons."""
    if is_dir:
        return ("DIR", "#8B949E")
    low = name.lower()
    ext = Path(low).suffix
    if ext in {".py", ".pyw"}:
        return ("PY", "#4F8CFF")
    if ext in {".js", ".mjs", ".cjs", ".jsx"}:
        return ("JS", "#E3B341")
    if ext in {".ts", ".tsx"}:
        return ("TS", "#388BFD")
    if ext in {".html", ".htm"}:
        return ("<>", "#F0883E")
    if ext in {".css", ".scss"}:
        return ("#", "#58A6FF")
    if ext == ".json":
        return ("{}", "#D29922")
    if ext in {".md", ".rst", ".txt"}:
        return ("MD", "#8B949E")
    if low.startswith(".env") or ext in {".toml", ".yaml", ".yml", ".ini", ".cfg"}:
        return ("CFG", "#7D8590")
    return ("FILE", "#7D8590")


def _make_explorer_icon(name: str, *, is_dir: bool, dimmed: bool = False) -> QIcon:
    tag, color_hex = _file_badge_spec(name, is_dir)
    if dimmed:
        color_hex = "#59606A"
    cache_key = (f"{tag}:{color_hex}", is_dir)
    if cached := _ICON_CACHE.get(cache_key):
        return cached

    pix = QPixmap(32, 32)
    pix.fill(Qt.transparent)
    p = QPainter(pix)
    p.setRenderHint(QPainter.Antialiasing, True)
    p.scale(2.0, 2.0)
    col = QColor(color_hex)

    if is_dir:
        pen = QPen(col, 1.35, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)
        p.setPen(pen)
        p.setBrush(Qt.NoBrush)
        p.drawRoundedRect(QRectF(2.0, 4.5, 12.0, 8.8), 1.8, 1.8)
        p.drawLine(QPointF(2.5, 4.5), QPointF(6.5, 4.5))
    elif tag == "FILE":
        pen = QPen(col, 1.25)
        p.setPen(pen)
        p.drawRoundedRect(QRectF(3.2, 2.2, 9.6, 11.6), 1.5, 1.5)
    else:
        bg = QColor(col)
        bg.setAlpha(32 if not dimmed else 18)
        p.setPen(Qt.NoPen)
        p.setBrush(QBrush(bg))
        p.drawRoundedRect(QRectF(1.0, 2.2, 14.0, 11.6), 2.6, 2.6)
        p.setPen(QPen(col))
        f = QFont("Segoe UI", 5 if len(tag) >= 3 else 6, QFont.Bold)
        p.setFont(f)
        p.drawText(QRectF(1.0, 2.0, 14.0, 12.0), Qt.AlignCenter, tag)

    p.end()
    icon = QIcon(pix)
    _ICON_CACHE[cache_key] = icon
    return icon


class WorkspaceExplorer(QFrame):
    """Calm Copilot-style right sidebar displaying live `Files` and `Changes` for the active project."""

    file_activated = Signal(str, str)  # (rel_path, abs_path)
    collapse_requested = Signal()
    project_menu_requested = Signal(QPoint)  # global position for project switcher popup
    open_folder_requested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("workspaceExplorer")
        self._root: Path | None = None
        self._active_tab = "files"
        self._theme = None

        # Top Copilot-style tab strip: [ Changes ] [ 📁 Files ]  ... [ ↻ ] [ ✕ ]
        self.changes_tab_btn = QPushButton("Changes")
        self.changes_tab_btn.setObjectName("explorerTabBtn")
        self.changes_tab_btn.setCheckable(True)
        self.changes_tab_btn.setCursor(Qt.PointingHandCursor)

        self.files_tab_btn = QPushButton("📁 Files")
        self.files_tab_btn.setObjectName("explorerTabBtn")
        self.files_tab_btn.setCheckable(True)
        self.files_tab_btn.setChecked(True)
        self.files_tab_btn.setCursor(Qt.PointingHandCursor)

        self.add_project_btn = QPushButton("+")
        self.add_project_btn.setObjectName("explorerIconBtn")
        self.add_project_btn.setFixedSize(26, 26)
        self.add_project_btn.setToolTip("Open or switch project folder (Ctrl+O)")
        self.add_project_btn.setCursor(Qt.PointingHandCursor)

        self.refresh_btn = QPushButton("↻")
        self.refresh_btn.setObjectName("explorerIconBtn")
        self.refresh_btn.setFixedSize(26, 26)
        self.refresh_btn.setToolTip("Refresh project files and changes")
        self.refresh_btn.setCursor(Qt.PointingHandCursor)

        self.close_btn = QPushButton("✕")
        self.close_btn.setObjectName("explorerIconBtn")
        self.close_btn.setFixedSize(26, 26)
        self.close_btn.setToolTip("Hide Files panel (Ctrl+B)")
        self.close_btn.setCursor(Qt.PointingHandCursor)

        tab_bar = QFrame()
        tab_bar.setObjectName("explorerHeaderBar")
        tab_row = QHBoxLayout(tab_bar)
        tab_row.setContentsMargins(10, 7, 8, 7)
        tab_row.setSpacing(4)
        tab_row.addWidget(self.changes_tab_btn)
        tab_row.addWidget(self.files_tab_btn)
        tab_row.addWidget(self.add_project_btn)
        tab_row.addStretch(1)
        tab_row.addWidget(self.refresh_btn)
        tab_row.addWidget(self.close_btn)

        # Clickable workspace root header ("▾ riftshell ▾" -> switch / open recent projects)
        self.project_header = QPushButton("▾  workspace  ▾")
        self.project_header.setObjectName("explorerProjectBtn")
        self.project_header.setCursor(Qt.PointingHandCursor)
        self.project_header.setToolTip("Click to open another folder or switch recent projects")
        self.project_header.clicked.connect(self._emit_project_menu)

        # Files tree
        self.tree = QTreeWidget()
        self.tree.setObjectName("workspaceFileTree")
        self.tree.setHeaderHidden(True)
        self.tree.setIndentation(16)
        self.tree.setIconSize(QSize(16, 16))
        self.tree.setAnimated(True)
        self.tree.setUniformRowHeights(True)
        self.tree.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.tree.itemExpanded.connect(self._on_item_expanded)
        self.tree.itemClicked.connect(self._on_item_clicked)
        self.tree.itemDoubleClicked.connect(self._on_item_double_clicked)

        files_page = QWidget()
        files_layout = QVBoxLayout(files_page)
        files_layout.setContentsMargins(0, 0, 0, 0)
        files_layout.setSpacing(0)
        files_layout.addWidget(self.project_header)
        files_layout.addWidget(self.tree, 1)

        # Changes list
        self.changes_summary = QLabel("Working tree clean")
        self.changes_summary.setObjectName("sessionPath")
        self.changes_summary.setContentsMargins(12, 8, 12, 4)
        self.changes_summary.setWordWrap(True)

        self.changes_list = QListWidget()
        self.changes_list.setObjectName("workspaceChangesList")
        self.changes_list.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.changes_list.itemDoubleClicked.connect(self._on_change_double_clicked)

        changes_page = QWidget()
        changes_layout = QVBoxLayout(changes_page)
        changes_layout.setContentsMargins(0, 0, 0, 0)
        changes_layout.setSpacing(2)
        changes_layout.addWidget(self.changes_summary)
        changes_layout.addWidget(self.changes_list, 1)

        self.stack = QStackedWidget()
        self.stack.addWidget(files_page)
        self.stack.addWidget(changes_page)

        root_layout = QVBoxLayout(self)
        root_layout.setContentsMargins(0, 0, 0, 0)
        root_layout.setSpacing(0)
        root_layout.addWidget(tab_bar)
        root_layout.addWidget(self.stack, 1)

        self.files_tab_btn.clicked.connect(lambda: self.select_tab("files"))
        self.changes_tab_btn.clicked.connect(lambda: self.select_tab("changes"))
        self.add_project_btn.clicked.connect(self.open_folder_requested.emit)
        self.refresh_btn.clicked.connect(self.refresh)
        self.close_btn.clicked.connect(self.collapse_requested.emit)

    def _emit_project_menu(self) -> None:
        pos = self.project_header.mapToGlobal(QPoint(8, self.project_header.height() + 2))
        self.project_menu_requested.emit(pos)

    @property
    def root_path(self) -> Path | None:
        return self._root

    def apply_theme(self, theme) -> None:
        self._theme = theme

    def select_tab(self, tab: str) -> None:
        self._active_tab = "changes" if tab == "changes" else "files"
        is_changes = self._active_tab == "changes"
        self.stack.setCurrentIndex(1 if is_changes else 0)
        self.files_tab_btn.setChecked(not is_changes)
        self.changes_tab_btn.setChecked(is_changes)
        if is_changes:
            self._refresh_changes()

    def set_root(self, root: Path | str | None, *, force: bool = False) -> None:
        """Bind the explorer to ``root`` and populate its folders & files automatically."""
        if root is None:
            return
        resolved = Path(root).expanduser().resolve(strict=False)
        if not resolved.is_dir():
            return
        if not force and self._root is not None and os.path.normcase(str(self._root)) == os.path.normcase(str(resolved)):
            self._refresh_changes_badge_only()
            return
        self._root = resolved
        folder_name = resolved.name or str(resolved)
        self.project_header.setText(f"▾  {folder_name}   ·   Switch ▾")
        self.project_header.setToolTip(f"{resolved}\nClick to open or switch project folder")
        self._populate_tree()
        self._refresh_changes()

    def refresh(self) -> None:
        if self._root is not None:
            self.set_root(self._root, force=True)

    def _is_dimmed(self, name: str) -> bool:
        low = name.lower()
        return low in DIMMED_NAMES or (low.startswith(".") and low not in {".env.example", ".github"})

    def _populate_tree(self) -> None:
        self.tree.clear()
        if self._root is None or not self._root.is_dir():
            return
        self._add_directory_children(None, self._root)

    def _add_directory_children(self, parent_item: QTreeWidgetItem | None, directory: Path, limit: int = 260) -> None:
        try:
            entries = list(os.scandir(directory))
        except OSError:
            return
        dirs = sorted((e for e in entries if e.is_dir(follow_symlinks=False)), key=lambda e: e.name.lower())
        files = sorted((e for e in entries if not e.is_dir(follow_symlinks=False)), key=lambda e: e.name.lower())
        ordered = [*dirs, *files][:limit]

        muted_fg = QColor("#6E7681")
        normal_fg = QColor(self._theme.text if self._theme else "#E6EDF3")
        dir_fg = QColor("#C9D1D9")

        for entry in ordered:
            is_dir = entry.is_dir(follow_symlinks=False)
            dimmed = self._is_dimmed(entry.name)
            item = QTreeWidgetItem([entry.name])
            item.setData(0, _PATH_ROLE, entry.path)
            item.setData(0, _IS_DIR_ROLE, is_dir)
            item.setIcon(0, _make_explorer_icon(entry.name, is_dir=is_dir, dimmed=dimmed))
            item.setForeground(0, QBrush(muted_fg if dimmed else (dir_fg if is_dir else normal_fg)))
            if is_dir:
                # Add lazy placeholder child so expandable arrow renders without scanning deep trees upfront
                dummy = QTreeWidgetItem([""])
                dummy.setData(0, _DUMMY_ROLE, True)
                item.addChild(dummy)
            if parent_item is None:
                self.tree.addTopLevelItem(item)
            else:
                parent_item.addChild(item)

        if len(dirs) + len(files) > limit:
            extra = QTreeWidgetItem([f"… (+{len(dirs) + len(files) - limit} more)"])
            extra.setForeground(0, QBrush(muted_fg))
            if parent_item is None:
                self.tree.addTopLevelItem(extra)
            else:
                parent_item.addChild(extra)

    def _on_item_expanded(self, item: QTreeWidgetItem) -> None:
        if item.childCount() == 1 and item.child(0).data(0, _DUMMY_ROLE):
            item.takeChildren()
            raw_path = item.data(0, _PATH_ROLE)
            if raw_path:
                self._add_directory_children(item, Path(raw_path))

    def _on_item_clicked(self, item: QTreeWidgetItem, _column: int) -> None:
        if item.data(0, _IS_DIR_ROLE):
            item.setExpanded(not item.isExpanded())

    def _on_item_double_clicked(self, item: QTreeWidgetItem, _column: int) -> None:
        if item.data(0, _IS_DIR_ROLE) or self._root is None:
            return
        raw_path = item.data(0, _PATH_ROLE)
        if not raw_path:
            return
        abs_path = Path(raw_path).resolve(strict=False)
        try:
            rel = abs_path.relative_to(self._root).as_posix()
        except ValueError:
            rel = str(abs_path)
        self.file_activated.emit(rel, str(abs_path))

    def _on_change_double_clicked(self, item: QListWidgetItem) -> None:
        if self._root is None:
            return
        rel = item.data(_PATH_ROLE)
        if not rel:
            return
        abs_path = (self._root / rel).resolve(strict=False)
        self.file_activated.emit(str(rel), str(abs_path))

    def _collect_changes(self) -> list[tuple[str, str]]:
        if self._root is None or not self._root.is_dir():
            return []
        items: list[tuple[str, str]] = []
        seen: set[str] = set()

        if (self._root / ".git").exists():
            git_bin = shutil.which("git")
            if git_bin:
                try:
                    proc = subprocess.run(
                        [git_bin, "status", "--short"],
                        cwd=str(self._root),
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        timeout=2,
                        shell=False,
                    )
                    if proc.returncode == 0:
                        for raw_line in proc.stdout.splitlines()[:80]:
                            if len(raw_line) < 4:
                                continue
                            status = raw_line[:2].strip() or "M"
                            rel = raw_line[3:].strip().strip('"')
                            if " -> " in rel:
                                rel = rel.split(" -> ", 1)[1].strip()
                            if rel and rel not in seen:
                                seen.add(rel)
                                items.append((status[:2], rel))
                except (subprocess.TimeoutExpired, OSError):
                    pass

        recent_json = self._root / ".riftshell" / "recent_context.json"
        if recent_json.is_file():
            try:
                data = json.loads(recent_json.read_text(encoding="utf-8"))
                for rel in (data.get("files_changed") or [])[:20]:
                    if isinstance(rel, str) and rel and rel not in seen:
                        seen.add(rel)
                        items.append(("AI", rel))
            except Exception:
                pass
        return items

    def _refresh_changes_badge_only(self) -> None:
        changes = self._collect_changes()
        self.changes_tab_btn.setText(f"Changes ({len(changes)})" if changes else "Changes")
        if self._active_tab == "changes":
            self._render_changes(changes)

    def _refresh_changes(self) -> None:
        changes = self._collect_changes()
        self.changes_tab_btn.setText(f"Changes ({len(changes)})" if changes else "Changes")
        self._render_changes(changes)

    def _render_changes(self, changes: list[tuple[str, str]]) -> None:
        self.changes_list.clear()
        if not changes:
            self.changes_summary.setText("No uncommitted or recent AI file changes.")
            return
        self.changes_summary.setText(f"{len(changes)} changed file(s) in `{self._root.name if self._root else ''}`")
        for badge, rel in changes:
            item = QListWidgetItem(f"[{badge}]  {rel}")
            item.setData(_PATH_ROLE, rel)
            color = (
                "#3FB950" if badge in {"A", "??", "AI"}
                else "#F85149" if "D" in badge
                else "#58A6FF"
            )
            item.setForeground(QBrush(QColor(color)))
            self.changes_list.addItem(item)
