"""ui/terminal/approval_bar.py - Flashing HUD approval bar above the unified input bar."""
from __future__ import annotations

import math

from PySide6.QtCore import QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QKeySequence, QPainter, QPen, QShortcut
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QPushButton, QVBoxLayout

from ui.widgets import _paint_hud_brackets


class OrbitApprovalBar(QFrame):
    """Animated Yes / No approval prompt displayed directly above the message bar."""

    approved = Signal()
    rejected = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("orbitApprovalBar")
        self._active = False
        self._phase = 0.0
        self._burst_ticks = 0

        self._pulse_timer = QTimer(self)
        self._pulse_timer.setInterval(45)
        self._pulse_timer.timeout.connect(self._advance_pulse)

        self.badge_label = QLabel("◈  ORBIT APPROVAL")
        self.badge_label.setObjectName("approvalBadge")

        self.title_label = QLabel("Action requires confirmation")
        self.title_label.setObjectName("approvalTitle")
        self.title_label.setWordWrap(True)

        self.detail_label = QLabel("Review the proposed action in the Orbit panel.")
        self.detail_label.setObjectName("approvalDetail")
        self.detail_label.setWordWrap(True)

        top_info = QHBoxLayout()
        top_info.setContentsMargins(0, 0, 0, 0)
        top_info.setSpacing(8)
        top_info.addWidget(self.badge_label, 0, Qt.AlignVCenter)
        top_info.addWidget(self.title_label, 1, Qt.AlignVCenter)

        text_col = QVBoxLayout()
        text_col.setContentsMargins(0, 0, 0, 0)
        text_col.setSpacing(3)
        text_col.addLayout(top_info)
        text_col.addWidget(self.detail_label)

        self.yes_button = QPushButton("✓  Yes  (Alt+Y)")
        self.yes_button.setObjectName("approveButton")
        self.yes_button.setCursor(Qt.PointingHandCursor)
        self.yes_button.setToolTip("Approve and execute Orbit's proposed action (Alt+Y)")

        self.no_button = QPushButton("✕  No  (Alt+N)")
        self.no_button.setObjectName("dismissButton")
        self.no_button.setCursor(Qt.PointingHandCursor)
        self.no_button.setToolTip("Dismiss Orbit's proposed action without making changes (Alt+N)")

        row = QHBoxLayout(self)
        row.setContentsMargins(16, 11, 14, 11)
        row.setSpacing(12)
        row.addLayout(text_col, 1)
        row.addWidget(self.yes_button, 0, Qt.AlignVCenter)
        row.addWidget(self.no_button, 0, Qt.AlignVCenter)

        self.yes_shortcut = QShortcut(QKeySequence("Alt+Y"), self)
        self.yes_shortcut.setEnabled(False)
        self.yes_shortcut.activated.connect(self._on_yes)

        self.no_shortcut = QShortcut(QKeySequence("Alt+N"), self)
        self.no_shortcut.setEnabled(False)
        self.no_shortcut.activated.connect(self._on_no)

        self.yes_button.clicked.connect(self._on_yes)
        self.no_button.clicked.connect(self._on_no)
        self.setVisible(False)

    @property
    def is_active(self) -> bool:
        return self._active

    @property
    def pulse_active(self) -> bool:
        return self._pulse_timer.isActive()

    def show_request(self, headline: str, detail: str = "") -> None:
        self._active = True
        self._phase = 0.0
        self._burst_ticks = 26  # ~1.2s attention flash burst, then smooth steady pulse
        self.title_label.setText(headline or "Action requires confirmation")
        self.detail_label.setText(detail or "Review the proposed step in the Orbit panel.")
        self.detail_label.setVisible(bool(detail))
        self.yes_shortcut.setEnabled(True)
        self.no_shortcut.setEnabled(True)
        self.setVisible(True)
        if not self._pulse_timer.isActive():
            self._pulse_timer.start()
        self.update()

    def clear_request(self) -> None:
        self._active = False
        self._burst_ticks = 0
        self._pulse_timer.stop()
        self.yes_shortcut.setEnabled(False)
        self.no_shortcut.setEnabled(False)
        self.setVisible(False)

    def _on_yes(self) -> None:
        if not self._active:
            return
        self.clear_request()
        self.approved.emit()

    def _on_no(self) -> None:
        if not self._active:
            return
        self.clear_request()
        self.rejected.emit()

    def _advance_pulse(self) -> None:
        speed = 0.34 if self._burst_ticks > 0 else 0.14
        if self._burst_ticks > 0:
            self._burst_ticks -= 1
        self._phase = (self._phase + speed) % (math.tau)
        self.update()

    def hideEvent(self, event):
        self._pulse_timer.stop()
        super().hideEvent(event)

    def closeEvent(self, event):
        self._pulse_timer.stop()
        super().closeEvent(event)

    def paintEvent(self, event):
        window = self.window()
        theme = getattr(window, "theme", None)
        accent = QColor(theme.accent if theme else "#14B88A")
        success = QColor(theme.success if theme else "#34D399")
        danger = QColor(theme.danger if theme else "#F87171")
        panel_bg = QColor(theme.inputBg if theme and theme.inputBg != "transparent" else "#121822")
        panel_bg.setAlpha(232)

        wave = 0.5 + 0.5 * math.sin(self._phase)
        burst_boost = 0.25 if self._burst_ticks > 0 else 0.0
        intensity = min(1.0, wave + burst_boost)

        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)

        rect = QRectF(self.rect()).adjusted(1.5, 1.5, -1.5, -1.5)
        border_color = QColor(accent)
        border_color.setAlpha(int(85 + 155 * intensity))

        painter.setBrush(panel_bg)
        painter.setPen(QPen(border_color, 1.5))
        painter.drawRoundedRect(rect, 15.0, 15.0)

        # Left vertical pulse accent stripe
        stripe_color = QColor(success)
        stripe_color.setAlpha(int(120 + 135 * intensity))
        painter.setPen(Qt.NoPen)
        painter.setBrush(stripe_color)
        painter.drawRoundedRect(
            QRectF(rect.left() + 5.0, rect.top() + 8.0, 3.2, max(12.0, rect.height() - 16.0)),
            1.6,
            1.6,
        )

        # Flashing glow halos around Yes and No buttons
        if self.yes_button.isVisible():
            yes_rect = QRectF(self.yes_button.geometry()).adjusted(-2.5, -2.5, 2.5, 2.5)
            yes_glow = QColor(success)
            yes_glow.setAlpha(int(40 + 155 * intensity))
            yes_fill = QColor(success)
            yes_fill.setAlpha(int(12 + 42 * intensity))
            painter.setBrush(yes_fill)
            painter.setPen(QPen(yes_glow, 1.8))
            painter.drawRoundedRect(yes_rect, 12.0, 12.0)

        if self.no_button.isVisible():
            no_rect = QRectF(self.no_button.geometry()).adjusted(-2.0, -2.0, 2.0, 2.0)
            no_glow = QColor(danger)
            no_glow.setAlpha(int(22 + 95 * intensity))
            painter.setBrush(Qt.NoBrush)
            painter.setPen(QPen(no_glow, 1.3))
            painter.drawRoundedRect(no_rect, 11.5, 11.5)

        painter.end()
        super().paintEvent(event)
        _paint_hud_brackets(self)
