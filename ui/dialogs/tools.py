"""ui/dialogs/tools.py - History, Command Explorer, and Plugin Manager dialogs."""
from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QDialog, QFrame, QLabel, QLineEdit, QListWidget, QListWidgetItem,
    QPushButton, QTextEdit, QVBoxLayout,
)

from core.shell import Shell
from ui.input_router import fuzzy_score


class HistoryDialog(QDialog):
    entry_chosen = Signal(str)

    def __init__(self, history: list[str], parent=None):
        super().__init__(parent)
        self._history = history
        self.setWindowTitle("Command History")
        self.resize(660, 490)
        eyebrow = QLabel("◷  RECENT COMMAND HISTORY")
        eyebrow.setObjectName("eyebrow")
        self.search = QLineEdit()
        self.search.setPlaceholderText("Filter command history…")
        self.listing = QListWidget()
        self.listing.setWordWrap(True)
        self.listing.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        use = QPushButton("Insert Selected Command")
        use.setObjectName("primaryButton")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 20, 20, 20)
        layout.setSpacing(12)
        layout.addWidget(eyebrow)
        layout.addWidget(self.search)
        layout.addWidget(self.listing, 1)
        layout.addWidget(use)

        self.search.textChanged.connect(self._refresh)
        self.listing.itemDoubleClicked.connect(lambda _: self._choose())
        use.clicked.connect(self._choose)
        self._refresh()

    def _refresh(self, query: str = ""):
        self.listing.clear()
        for entry in reversed(self._history):
            if fuzzy_score(query, entry) is not None:
                self.listing.addItem(entry)

    def _choose(self):
        if item := self.listing.currentItem():
            self.entry_chosen.emit(item.text())
            self.accept()


class CommandExplorerDialog(QDialog):
    command_chosen = Signal(str)

    def __init__(self, shell: Shell, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Command Explorer")
        self.resize(840, 580)
        eyebrow = QLabel("⊞  BUILT-IN & EXTENSION COMMAND EXPLORER")
        eyebrow.setObjectName("eyebrow")
        self.search = QLineEdit()
        self.search.setPlaceholderText("Search commands, aliases, descriptions…")
        self.listing = QListWidget()
        self.listing.setWordWrap(True)
        self.listing.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        details_card = QFrame()
        details_card.setObjectName("infoCard")
        details_layout = QVBoxLayout(details_card)
        details_layout.setContentsMargins(12, 10, 12, 10)
        self.details = QLabel("Select a command to inspect its usage and source.")
        self.details.setWordWrap(True)
        details_layout.addWidget(self.details)
        use = QPushButton("Use Selected Command")
        use.setObjectName("primaryButton")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 20, 20, 20)
        layout.setSpacing(12)
        layout.addWidget(eyebrow)
        layout.addWidget(self.search)
        layout.addWidget(self.listing, 1)
        layout.addWidget(details_card)
        layout.addWidget(use)

        self._metas = shell.registry.list_metadata()
        self.search.textChanged.connect(self._refresh)
        self.listing.currentItemChanged.connect(lambda current, _: self._describe(current))
        self.listing.itemDoubleClicked.connect(lambda _: self._use_command())
        use.clicked.connect(self._use_command)
        self._refresh()

    def _refresh(self, query: str = ""):
        self.listing.clear()
        ranked = []
        for meta in self._metas:
            score = fuzzy_score(query, f"{meta.name} {' '.join(meta.aliases)} {meta.description}")
            if score is not None:
                ranked.append((score, meta))
        for _, meta in sorted(ranked, key=lambda result: result[0]):
            item = QListWidgetItem(f"❯  {meta.name}   —   {meta.description}")
            item.setData(Qt.UserRole, meta)
            self.listing.addItem(item)

    def _describe(self, item):
        if item:
            meta = item.data(Qt.UserRole)
            self.details.setText(
                f"{meta.description}\n\n"
                f"Usage: {meta.usage}\n"
                f"Aliases: {', '.join(meta.aliases) or 'None'}\n"
                f"Source: {'Plugin: ' + meta.plugin if meta.plugin else 'Built-in command'}"
            )

    def _use_command(self):
        if item := self.listing.currentItem():
            self.command_chosen.emit(item.data(Qt.UserRole).name)
            self.accept()


class PluginsDialog(QDialog):
    def __init__(self, report, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Plugin Manager")
        self.resize(660, 440)
        title = QLabel("◈  PLUGINS & EXTENSIONS")
        title.setObjectName("eyebrow")
        text = QTextEdit()
        text.setReadOnly(True)
        lines = ["Loaded plugins"]
        if report and report.loaded:
            lines.extend(f"• {item.name}  v{item.version}\n  {item.description}" for item in report.loaded)
        else:
            lines.append("No plugins loaded.")
        lines.append("\nFailed plugins")
        if report and report.failed:
            lines.extend(f"• {item.name}\n  {item.error}" for item in report.failed)
        else:
            lines.append("None — all discovered plugins loaded correctly.")
        lines.append("\nPlugin enable/disable is determined at launch. Restart RiftShell after changing plugin files.")
        text.setPlainText("\n".join(lines))
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 20, 20, 20)
        layout.setSpacing(12)
        layout.addWidget(title)
        layout.addWidget(text, 1)
