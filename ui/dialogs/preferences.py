"""ui/dialogs/preferences.py - Workspace & AI Engine Settings Dialog."""
from __future__ import annotations

from pathlib import Path
from urllib.parse import urlparse

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFileDialog,
    QFormLayout, QFrame, QHBoxLayout, QLabel, QLineEdit, QMessageBox,
    QPushButton, QScrollArea, QSpinBox, QTabWidget, QVBoxLayout, QWidget,
)

from ai.config import AIConfig
from ai.desktop_settings import (
    remove_api_key, remove_telegram_token, save_api_key,
    save_telegram_token, saved_key_exists,
)
from ui.themes import list_themes
from ui.widgets import _mw_attr


class PreferencesDialog(QDialog):
    preferences_saved = Signal(dict)

    def __init__(self, preferences: dict, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Workspace Settings")
        self.setMinimumWidth(520)
        title = QLabel("⚙  WORKSPACE & AI ENGINE SETTINGS")
        title.setObjectName("eyebrow")
        self.theme = QComboBox()
        for item in list_themes():
            self.theme.addItem(item.display_name, item.key)
        self.theme.setCurrentIndex(max(0, self.theme.findData(preferences["theme"])))
        self.font = QComboBox()
        self.font.addItems(["JetBrains Mono", "Cascadia Code", "Consolas", "Fira Code"])
        self.font.setCurrentText(preferences["font_family"])
        self.font_size = QSpinBox()
        self.font_size.setRange(9, 20)
        self.font_size.setValue(preferences["font_size"])
        self.confirm = QCheckBox("Confirm commands that can change files or run native tools")
        self.confirm.setChecked(preferences["confirm_risky"])
        self.restore = QCheckBox("Restore recent command history on launch")
        self.restore.setChecked(preferences["restore_history"])
        self.provider = QComboBox()
        for label, value in (
            ("Auto (configured order)", "auto"),
            ("NVIDIA NIM", "nvidia"),
            ("OpenAI", "openai"),
            ("Groq", "groq"),
            ("Gemini", "gemini"),
            ("Ollama (Local / Colab)", "ollama"),
        ):
            self.provider.addItem(label, value)
        self.provider.setCurrentIndex(max(0, self.provider.findData(preferences.get("ai_provider", "auto"))))

        initial_ollama_url = preferences.get("ollama_base_url", "http://127.0.0.1:11434")
        saved_source = preferences.get("ollama_source", "")
        if not saved_source:
            saved_source = "colab" if "ngrok" in initial_ollama_url.lower() else "local"

        from ai.providers.nvidia_adapter import DEFAULT_NVIDIA_BASE_URL
        self.nvidia_key = QLineEdit()
        self.nvidia_key.setEchoMode(QLineEdit.Password)
        self.nvidia_key.setPlaceholderText("Leave blank to keep saved key")
        self.nvidia_remove = QCheckBox("Remove saved NVIDIA key")
        self.nvidia_model = QLineEdit(preferences.get("nvidia_model", ""))
        self.nvidia_model.setPlaceholderText("Enter model ID from NVIDIA's current catalog")
        self.nvidia_base_url = QLineEdit(preferences.get("nvidia_base_url", DEFAULT_NVIDIA_BASE_URL))
        self.nvidia_thinking = QComboBox()
        for label, value in (("Auto (simple commands off)", "auto"), ("On", "on"), ("Off", "off"), ("Endpoint default", "default")):
            self.nvidia_thinking.addItem(label, value)
        self.nvidia_thinking.setCurrentIndex(max(0, self.nvidia_thinking.findData(preferences.get("nvidia_thinking", "auto"))))
        self.openai_key = QLineEdit()
        self.openai_key.setEchoMode(QLineEdit.Password)
        self.openai_key.setPlaceholderText("Leave blank to keep saved key")
        self.openai_remove = QCheckBox("Remove saved OpenAI key")
        self.openai_model = QLineEdit(preferences.get("openai_model", "gpt-4.1"))
        self.openai_model.setPlaceholderText("e.g. gpt-4.1, gpt-4o, o4-mini")
        self.openai_base_url = QLineEdit(preferences.get("openai_base_url", ""))
        self.openai_base_url.setPlaceholderText("Optional custom base URL (leave blank for api.openai.com)")
        self.groq_key = QLineEdit()
        self.groq_key.setEchoMode(QLineEdit.Password)
        self.groq_key.setPlaceholderText("Leave blank to keep saved key")
        self.groq_remove = QCheckBox("Remove saved Groq key")
        self.gemini_key = QLineEdit()
        self.gemini_key.setEchoMode(QLineEdit.Password)
        self.gemini_key.setPlaceholderText("Leave blank to keep saved key")
        self.gemini_remove = QCheckBox("Remove saved Gemini key")
        self.groq_model = QLineEdit(preferences["groq_model"])

        saved_colab_url = preferences.get("ollama_colab_url", initial_ollama_url if saved_source == "colab" else "")

        self.ollama_source = QComboBox()
        self.ollama_source.addItem("Local (localhost)", "local")
        self.ollama_source.addItem("Google Colab (ngrok tunnel)", "colab")
        self.ollama_source.setCurrentIndex(max(0, self.ollama_source.findData(saved_source)))

        self.colab_link_label = QLabel("Colab ngrok link")
        self.colab_url = QLineEdit(saved_colab_url)
        self.colab_url.setPlaceholderText("Paste your Google Colab ngrok link (e.g. https://xxxx.ngrok-free.app)")
        self._dummy_local_url = QLineEdit("http://127.0.0.1:11434")

        is_colab = saved_source == "colab"
        self.colab_link_label.setVisible(is_colab)
        self.colab_url.setVisible(is_colab)

        self.ollama_source.currentIndexChanged.connect(self._on_ollama_source_changed)

        self.ollama_model = QLineEdit(preferences["ollama_model"])
        self.ollama_model.setPlaceholderText("Model installed in Ollama (e.g. deepseek-r1:8b)")
        self.workspace_root = QLineEdit(preferences["workspace_root"])
        browse_workspace = QPushButton("Browse…")
        browse_workspace.clicked.connect(self._browse_workspace)
        workspace_row = QHBoxLayout()
        workspace_row.setSpacing(8)
        workspace_row.addWidget(self.workspace_root, 1)
        workspace_row.addWidget(browse_workspace)
        self.allow_outside_workspace = QCheckBox("Allow Orbit file inspection and writes outside this folder")
        self.allow_outside_workspace.setChecked(preferences["allow_outside_workspace"])
        self.telegram_enabled = QCheckBox("Enable Telegram control when RiftShell starts")
        self.telegram_enabled.setChecked(preferences.get("telegram_enabled", False))
        self.telegram_token = QLineEdit()
        self.telegram_token_saved = bool(preferences.get("telegram_token_saved", False))
        self.telegram_token.setEchoMode(QLineEdit.Password)
        self.telegram_token.setPlaceholderText(
            "Leave blank to keep the saved bot token"
            if self.telegram_token_saved
            else "Paste the token from @BotFather"
        )
        self.telegram_remove = QCheckBox("Remove saved Telegram bot token")
        self.telegram_ids = QLineEdit(preferences.get("telegram_allowed_user_ids", ""))
        self.telegram_ids.setPlaceholderText("Your Telegram user ID(s), comma-separated")
        self.telegram_unlisted = QCheckBox("Allow any Telegram user (not recommended)")
        self.telegram_unlisted.setChecked(preferences.get("telegram_allow_unlisted_users", False))

        form = QFormLayout()
        form.setContentsMargins(8, 8, 8, 8)
        form.setSpacing(10)
        form.addRow("Color theme", self.theme)
        form.addRow("Terminal font", self.font)
        form.addRow("Font size", self.font_size)
        form.addRow("Safety policy", self.confirm)
        form.addRow("Session history", self.restore)
        form.addRow("AI provider", self.provider)
        form.addRow("NVIDIA API key", self.nvidia_key)
        form.addRow("", self.nvidia_remove)
        form.addRow("NVIDIA model", self.nvidia_model)
        form.addRow("NVIDIA base URL", self.nvidia_base_url)
        form.addRow("NVIDIA thinking", self.nvidia_thinking)
        form.addRow("OpenAI API key", self.openai_key)
        form.addRow("", self.openai_remove)
        form.addRow("OpenAI model", self.openai_model)
        form.addRow("OpenAI base URL", self.openai_base_url)
        form.addRow("Groq API key", self.groq_key)
        form.addRow("", self.groq_remove)
        form.addRow("Groq model", self.groq_model)
        form.addRow("Gemini API key", self.gemini_key)
        form.addRow("", self.gemini_remove)
        form.addRow("Ollama runtime", self.ollama_source)
        form.addRow(self.colab_link_label, self.colab_url)
        form.addRow("Ollama model", self.ollama_model)
        form.addRow("Orbit workspace", workspace_row)
        form.addRow("File boundary", self.allow_outside_workspace)

        controls = QWidget()
        controls_form = QFormLayout(controls)
        controls_form.setContentsMargins(8, 8, 8, 8)
        controls_form.setSpacing(10)
        guide_card = QFrame()
        guide_card.setObjectName("infoCard")
        guide_layout = QVBoxLayout(guide_card)
        guide_layout.setContentsMargins(12, 10, 12, 10)
        guide = QLabel(
            "1. Open Telegram and message @BotFather.\n"
            "2. Use /newbot and paste the bot token below.\n"
            "3. Send /start to your bot, then find your numeric user ID.\n"
            "4. Save settings. Only approved IDs can control this PC."
        )
        guide.setWordWrap(True)
        guide_layout.addWidget(guide)
        controls_form.addRow("Setup guide", guide_card)
        controls_form.addRow("Status", self.telegram_enabled)
        controls_form.addRow("Bot token", self.telegram_token)
        controls_form.addRow("Allowed user IDs", self.telegram_ids)
        controls_form.addRow("", self.telegram_unlisted)
        controls_form.addRow("", self.telegram_remove)

        general_scroll_content = QWidget()
        general_scroll_content.setLayout(form)
        general_scroll = QScrollArea()
        general_scroll.setWidgetResizable(True)
        general_scroll.setFrameShape(QFrame.NoFrame)
        general_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        general_scroll.setWidget(general_scroll_content)

        controls_scroll = QScrollArea()
        controls_scroll.setWidgetResizable(True)
        controls_scroll.setFrameShape(QFrame.NoFrame)
        controls_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        controls_scroll.setWidget(controls)
        tabs = QTabWidget()
        tabs.addTab(general_scroll, "General & AI Engine")
        tabs.addTab(controls_scroll, "Telegram Remote Control")

        buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        if save_btn := buttons.button(QDialogButtonBox.Save):
            save_btn.setObjectName("primaryButton")
            save_btn.setText("Save Changes")
        buttons.accepted.connect(self._save)
        buttons.rejected.connect(self.reject)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 20, 20, 20)
        layout.setSpacing(12)
        layout.addWidget(title)
        layout.addWidget(tabs, 1)
        layout.addWidget(buttons)

        screen = QApplication.primaryScreen()
        screen_h = screen.availableGeometry().height() if screen else 760
        self.resize(540, min(580, int(screen_h * 0.82)))

    @property
    def ollama_url(self):
        if self.ollama_source.currentData() == "colab":
            return self.colab_url
        return self._dummy_local_url

    def _browse_workspace(self):
        selected = QFileDialog.getExistingDirectory(self, "Choose Orbit workspace", self.workspace_root.text())
        if selected:
            self.workspace_root.setText(selected)

    def _on_ollama_source_changed(self):
        is_colab = self.ollama_source.currentData() == "colab"
        self.colab_link_label.setVisible(is_colab)
        self.colab_url.setVisible(is_colab)
        if is_colab:
            self.colab_url.setFocus()

    def _save(self):
        msg_box = _mw_attr("QMessageBox", QMessageBox)
        workspace_text = self.workspace_root.text().strip()
        workspace = Path(workspace_text).expanduser() if workspace_text else None
        if workspace is None or not workspace.is_dir():
            msg_box.warning(self, "Orbit workspace", "Choose an existing folder for Orbit's workspace.")
            return
        workspace = workspace.resolve(strict=True)

        provider = self.provider.currentData()
        ollama_source = self.ollama_source.currentData()
        telegram_token = self.telegram_token.text().strip()
        telegram_ids = self.telegram_ids.text().strip()
        parsed_ids = []
        for raw_id in telegram_ids.replace(";", ",").split(","):
            if raw_id.strip():
                try:
                    parsed_ids.append(str(int(raw_id.strip())))
                except ValueError:
                    msg_box.warning(self, "Telegram user IDs", "Use numeric Telegram user IDs separated by commas.")
                    self.telegram_ids.setFocus()
                    return
        if self.telegram_enabled.isChecked() and not (telegram_token or self.telegram_token_saved):
            msg_box.warning(self, "Telegram token required", "Enter a Telegram bot token before enabling Telegram control.")
            self.telegram_token.setFocus()
            return
        if self.telegram_enabled.isChecked() and not parsed_ids and not self.telegram_unlisted.isChecked():
            msg_box.warning(self, "Telegram user ID required", "Add at least one allowed Telegram user ID, or explicitly enable unlisted users.")
            self.telegram_ids.setFocus()
            return

        if ollama_source == "colab":
            url = self.colab_url.text().strip().rstrip("/")
            if url and not (url.startswith("http://") or url.startswith("https://")):
                url = f"https://{url}"
            if url.startswith("http://") and "ngrok" in url.lower():
                url = "https://" + url[len("http://"):]
            if url.endswith("/api/generate"):
                url = url[:-len("/api/generate")].rstrip("/")
            self.colab_url.setText(url)
        else:
            url = "http://127.0.0.1:11434"

        if provider == "ollama":
            if ollama_source == "colab":
                if not url:
                    msg_box.warning(self, "Google Colab", "Enter your Google Colab ngrok URL (e.g. https://xxxx.ngrok-free.app).")
                    self.colab_url.setFocus()
                    return
                parsed = urlparse(url)
                if parsed.scheme not in {"http", "https"} or not parsed.hostname:
                    msg_box.warning(self, "Google Colab", "Use a valid HTTP or HTTPS address such as https://xxxx.ngrok-free.app.")
                    self.colab_url.setFocus()
                    return
            if not self.ollama_model.text().strip():
                msg_box.warning(self, "Local model", "Enter the model name installed in Ollama.")
                self.ollama_model.setFocus()
                return

        from ai.providers.nvidia_adapter import DEFAULT_NVIDIA_BASE_URL
        nvidia_url = self.nvidia_base_url.text().strip().rstrip("/") or DEFAULT_NVIDIA_BASE_URL
        if not nvidia_url.startswith(("http://", "https://")):
            nvidia_url = f"https://{nvidia_url}"
        parsed_nvidia = urlparse(nvidia_url)
        if parsed_nvidia.scheme not in {"http", "https"} or not parsed_nvidia.hostname or parsed_nvidia.username or parsed_nvidia.password or parsed_nvidia.query or parsed_nvidia.fragment:
            msg_box.warning(self, "NVIDIA base URL", "Enter an HTTP or HTTPS API base URL without credentials, query, or fragment.")
            self.nvidia_base_url.setFocus()
            return
        if provider == "nvidia" and not self.nvidia_model.text().strip():
            msg_box.warning(self, "NVIDIA model", "Enter a currently available model ID from your NVIDIA endpoint.")
            self.nvidia_model.setFocus()
            return
        openai_base_url = self.openai_base_url.text().strip().rstrip("/")
        if openai_base_url and not (openai_base_url.startswith("http://") or openai_base_url.startswith("https://")):
            openai_base_url = f"https://{openai_base_url}"
            self.openai_base_url.setText(openai_base_url)
        if openai_base_url:
            parsed_oai = urlparse(openai_base_url)
            if parsed_oai.scheme not in {"http", "https"} or not parsed_oai.hostname:
                msg_box.warning(self, "OpenAI base URL", "Use a valid HTTP or HTTPS base URL, or leave it blank.")
                self.openai_base_url.setFocus()
                return

        try:
            for name, field, remove in (
                ("nvidia", self.nvidia_key, self.nvidia_remove),
                ("openai", self.openai_key, self.openai_remove),
                ("groq", self.groq_key, self.groq_remove),
                ("gemini", self.gemini_key, self.gemini_remove),
            ):
                if remove.isChecked():
                    remove_api_key(name)
                elif field.text().strip():
                    save_api_key(name, field.text().strip())
            if self.telegram_remove.isChecked():
                remove_telegram_token()
            elif telegram_token:
                save_telegram_token(telegram_token)
            env_config = AIConfig.from_env()
            env_key = {
                "nvidia": env_config.nvidia_api_key,
                "openai": env_config.openai_api_key,
                "groq": env_config.groq_api_key,
                "gemini": env_config.gemini_api_key,
            }.get(provider, "")
            if provider in {"nvidia", "openai", "groq", "gemini"} and not (saved_key_exists(provider) or env_key):
                label = "OpenAI" if provider == "openai" else provider.title()
                msg_box.warning(self, "API key required", f"Enter a {label} API key.")
                return
        except Exception as exc:
            msg_box.warning(self, "Credential storage", f"Could not save the API key: {exc}")
            return

        self.preferences_saved.emit({
            "theme": self.theme.currentData(), "font_family": self.font.currentText(),
            "font_size": self.font_size.value(), "confirm_risky": self.confirm.isChecked(),
            "restore_history": self.restore.isChecked(),
            "ai_provider": provider,
            "nvidia_model": self.nvidia_model.text().strip(),
            "nvidia_base_url": nvidia_url,
            "nvidia_thinking": self.nvidia_thinking.currentData(),
            "openai_model": self.openai_model.text().strip() or "gpt-4.1",
            "openai_base_url": openai_base_url,
            "groq_model": self.groq_model.text().strip(),
            "ollama_source": ollama_source,
            "ollama_base_url": url,
            "ollama_colab_url": self.colab_url.text().strip(),
            "ollama_model": self.ollama_model.text().strip(),
            "workspace_root": str(workspace),
            "allow_outside_workspace": self.allow_outside_workspace.isChecked(),
            "telegram_enabled": self.telegram_enabled.isChecked(),
            "telegram_allowed_user_ids": ",".join(parsed_ids),
            "telegram_allow_unlisted_users": self.telegram_unlisted.isChecked(),
        })
        self.accept()
