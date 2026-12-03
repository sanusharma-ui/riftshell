"""ui/dialogs/palette.py - Quick Command & Action Palette (Ctrl+K)."""
from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QVBoxLayout,
)

from core.shell import Shell
from core.slash_commands import slash_palette_entries
from ui.input_router import fuzzy_score


class CommandPalette(QDialog):
    command_chosen = Signal(str)
    action_chosen = Signal(str)

    def __init__(self, shell: Shell, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Command Palette")
        self.setMinimumSize(680, 480)
        header_row = QHBoxLayout()
        heading = QLabel("⌘  COMMAND PALETTE")
        heading.setObjectName("eyebrow")
        hint = QLabel("ENTER to execute  ·  ESC to dismiss")
        hint.setObjectName("sessionPath")
        header_row.addWidget(heading)
        header_row.addStretch()
        header_row.addWidget(hint)

        self.query = QLineEdit()
        self.query.setPlaceholderText("Type /health, /fix, @orbit, workspace action, or plugin keyword…")
        self.list = QListWidget()
        self.list.setWordWrap(True)
        self.list.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 20, 20, 20)
        layout.setSpacing(12)
        layout.addLayout(header_row)
        layout.addWidget(self.query)
        layout.addWidget(self.list, 1)
        self._entries: list[tuple[str, str, str]] = [
            ("command", "@orbit", "@orbit <question> — Send a prompt directly to Orbit AI Copilot (alias: @o)"),
            *slash_palette_entries(),
            ("action", "New terminal session", "Create a workspace session"),
            ("action", "Open settings", "Theme, font and safety preferences"),
            ("action", "Toggle Orbit", "Show or hide the Orbit AI output panel"),
            ("action", "Show plugins", "Inspect loaded plugin status"),
            ("action", "Check for updates", "Check for a newer RiftShell release"),
        ]
        self._entries.extend(
            ("command", f"/plugin {meta.name}", f"{meta.usage} — {meta.description} (plugin: {meta.plugin})")
            for meta in shell.registry.list_metadata()
            if meta.source == "plugin"
        )
        self.query.textChanged.connect(self._refresh)
        self.query.returnPressed.connect(self._choose_current)
        self.list.itemActivated.connect(lambda _: self._choose_current())
        self._refresh("")
        self.query.setFocus()

    def _refresh(self, query: str):
        ranked = []
        for kind, name, detail in self._entries:
            score = fuzzy_score(query, f"{name} {detail}")
            if score is not None:
                ranked.append((score, kind, name, detail))
        self.list.clear()
        for _, kind, name, detail in sorted(ranked, key=lambda item: (item[0], item[2]))[:70]:
            if kind == "action":
                badge = "◈ ACTION"
            elif name.startswith("@"):
                badge = "◈ ORBIT"
            elif name.startswith("/"):
                badge = "/ SYSTEM"
            else:
                badge = "❯ CMD"
            item = QListWidgetItem(f"{badge}   {name}\n        {detail}")
            item.setData(Qt.UserRole, (kind, name))
            self.list.addItem(item)
        if self.list.count():
            self.list.setCurrentRow(0)

    def _choose_current(self):
        item = self.list.currentItem()
        if item is None:
            return
        kind, name = item.data(Qt.UserRole)
        (self.command_chosen if kind == "command" else self.action_chosen).emit(name)
        self.accept()
