"""ui/widgets.py - Shared HUD surfaces, vector icons, animations, and window chrome."""
from __future__ import annotations

import math
import sys
from pathlib import Path

from PySide6.QtCore import (
    QEasingCurve, QParallelAnimationGroup, QPoint, QPointF, QPropertyAnimation,
    QRect, QRectF, Qt,
)
from PySide6.QtGui import (
    QBrush, QColor, QIcon, QLinearGradient, QPainter, QPainterPath,
    QPen, QPixmap, QPolygonF, QRadialGradient,
)
from PySide6.QtWidgets import (
    QApplication, QDialog, QFrame, QHBoxLayout, QLabel, QPushButton, QWidget,
)

from version import __version__


def _mw_attr(name: str, fallback):
    """Resolve attributes through `ui.main_window` when loaded so test patches intercept."""
    mw = sys.modules.get("ui.main_window")
    return getattr(mw, name, fallback) if mw is not None else fallback


def _make_vector_icon(kind: str, color_hex: str = "#9A8FB2", accent_hex: str = "#C084FC", size: int = 24) -> QIcon:
    """Render crisp geometric vector icons for the collapsible rails."""
    pix = QPixmap(size * 2, size * 2)
    pix.fill(Qt.transparent)
    p = QPainter(pix)
    p.setRenderHint(QPainter.Antialiasing, True)
    p.scale(2.0, 2.0)

    c = QColor(color_hex)
    ac = QColor(accent_hex)
    pen = QPen(c, 1.75, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)
    p.setPen(pen)
    p.setBrush(Qt.NoBrush)

    if kind == "terminal":
        pen_ac = QPen(ac, 2.2, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)
        p.setPen(pen_ac)
        path = QPainterPath()
        path.moveTo(6.0, 7.0)
        path.lineTo(11.5, 12.0)
        path.lineTo(6.0, 17.0)
        p.drawPath(path)
        p.drawLine(QPointF(13.0, 17.0), QPointF(18.5, 17.0))
    elif kind == "grid":
        r = 1.6
        p.drawRoundedRect(QRectF(4.5, 4.5, 6.2, 6.2), r, r)
        p.drawRoundedRect(QRectF(13.3, 4.5, 6.2, 6.2), r, r)
        p.drawRoundedRect(QRectF(4.5, 13.3, 6.2, 6.2), r, r)
        p.drawRoundedRect(QRectF(13.3, 13.3, 6.2, 6.2), r, r)
    elif kind == "clock":
        p.drawEllipse(QRectF(4.2, 4.2, 15.6, 15.6))
        p.drawLine(QPointF(12.0, 7.5), QPointF(12.0, 12.2))
        p.drawLine(QPointF(12.0, 12.2), QPointF(15.2, 14.2))
    elif kind == "explorer":
        poly = QPolygonF([
            QPointF(19.5, 4.5),
            QPointF(4.2, 11.2),
            QPointF(10.8, 13.2),
            QPointF(12.8, 19.8),
        ])
        p.drawPolygon(poly)
        p.drawLine(QPointF(19.5, 4.5), QPointF(10.8, 13.2))
    elif kind == "settings":
        p.drawEllipse(QRectF(8.8, 8.8, 6.4, 6.4))
        for i in range(8):
            angle = i * (math.pi / 4.0)
            x1 = 12.0 + math.cos(angle) * 5.2
            y1 = 12.0 + math.sin(angle) * 5.2
            x2 = 12.0 + math.cos(angle) * 8.2
            y2 = 12.0 + math.sin(angle) * 8.2
            p.drawLine(QPointF(x1, y1), QPointF(x2, y2))
        p.drawEllipse(QRectF(6.2, 6.2, 11.6, 11.6))
    elif kind == "updates":
        p.drawEllipse(QRectF(5.2, 5.2, 13.6, 13.6))
        p.drawLine(QPointF(12.0, 3.2), QPointF(12.0, 6.2))
        p.drawLine(QPointF(12.0, 17.8), QPointF(12.0, 20.8))
        p.drawLine(QPointF(3.2, 12.0), QPointF(6.2, 12.0))
        p.drawLine(QPointF(17.8, 12.0), QPointF(20.8, 12.0))
    elif kind == "cube":
        top = QPolygonF([QPointF(12, 4.2), QPointF(19.2, 8.2), QPointF(12, 12.2), QPointF(4.8, 8.2)])
        p.drawPolygon(top)
        path = QPainterPath()
        path.moveTo(4.8, 8.2)
        path.lineTo(4.8, 16.0)
        path.lineTo(12.0, 20.0)
        path.lineTo(19.2, 16.0)
        path.lineTo(19.2, 8.2)
        p.drawPath(path)
        p.drawLine(QPointF(12.0, 12.2), QPointF(12.0, 20.0))
    elif kind == "orbit":
        pen_ac = QPen(ac, 1.85, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)
        p.setPen(pen_ac)
        p.drawEllipse(QRectF(7.0, 7.0, 10.0, 10.0))
        p.save()
        p.translate(12.0, 12.0)
        p.rotate(-26.0)
        p.drawEllipse(QRectF(-9.8, -3.6, 19.6, 7.2))
        p.restore()
    elif kind == "modes":
        for dy in (-3.8, 0.0, 3.8):
            poly = QPolygonF([
                QPointF(12.0, 6.5 + dy),
                QPointF(19.0, 10.0 + dy),
                QPointF(12.0, 13.5 + dy),
                QPointF(5.0, 10.0 + dy),
            ])
            p.drawPolygon(poly)
    elif kind == "files":
        p.drawRoundedRect(QRectF(4.0, 6.5, 16.0, 12.0), 2.0, 2.0)
        path = QPainterPath()
        path.moveTo(4.5, 6.5)
        path.lineTo(4.5, 5.0)
        path.lineTo(9.8, 5.0)
        path.lineTo(11.4, 6.5)
        p.drawPath(path)
    elif kind == "menu":
        pen_m = QPen(c, 1.9, Qt.SolidLine, Qt.RoundCap)
        p.setPen(pen_m)
        for y in (7.0, 12.0, 17.0):
            p.drawLine(QPointF(4.5, y), QPointF(19.5, y))

    p.end()
    return QIcon(pix)


def _paint_hud_brackets(widget: QWidget):
    """Calm Agentic UI: omit harsh sci-fi corner crosshairs in favor of clean hairline borders."""
    return


class HUDFrame(QFrame):
    def paintEvent(self, event):
        super().paintEvent(event)
        _paint_hud_brackets(self)


class HeroLogoWidget(QWidget):
    """Paints the circular dark glass orb with the glowing `>_` emblem on the Hero screen."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedSize(116, 116)
        self.setAttribute(Qt.WA_TransparentForMouseEvents)

    def paintEvent(self, event):
        window = self.window()
        theme = getattr(window, "theme", None)
        accent = QColor(theme.accent if theme else "#8B5CF6")
        secondary = QColor(theme.accent_alt if theme else "#C084FC")

        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        cx, cy = self.width() * 0.5, self.height() * 0.5

        outer_glow = QRadialGradient(QPointF(cx, cy), 56.0)
        c0 = QColor(accent)
        c0.setAlpha(48)
        c1 = QColor(accent)
        c1.setAlpha(0)
        outer_glow.setColorAt(0.0, c0)
        outer_glow.setColorAt(1.0, c1)
        p.setPen(Qt.NoPen)
        p.setBrush(QBrush(outer_glow))
        p.drawEllipse(QPointF(cx, cy), 55.0, 55.0)

        orb_grad = QRadialGradient(QPointF(cx - 10, cy - 12), 48.0)
        orb_grad.setColorAt(0.0, QColor(34, 20, 56, 230))
        orb_grad.setColorAt(0.75, QColor(15, 10, 26, 240))
        orb_grad.setColorAt(1.0, QColor(24, 14, 42, 245))
        ring_pen = QPen(QColor(192, 132, 252, 65), 1.4)
        p.setPen(ring_pen)
        p.setBrush(QBrush(orb_grad))
        p.drawEllipse(QPointF(cx, cy), 44.0, 44.0)

        inner_pen = QPen(QColor(255, 255, 255, 18), 1.0)
        p.setPen(inner_pen)
        p.setBrush(Qt.NoBrush)
        p.drawEllipse(QPointF(cx, cy), 39.0, 39.0)

        sym_grad = QLinearGradient(QPointF(cx - 20, cy - 16), QPointF(cx + 22, cy + 16))
        sym_grad.setColorAt(0.0, secondary)
        sym_grad.setColorAt(1.0, accent)

        pen = QPen(QBrush(sym_grad), 5.2, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)
        p.setPen(pen)

        chevron = QPainterPath()
        chevron.moveTo(cx - 18.0, cy - 13.0)
        chevron.lineTo(cx - 3.0, cy + 1.0)
        chevron.lineTo(cx - 18.0, cy + 15.0)
        p.drawPath(chevron)

        p.drawLine(QPointF(cx + 3.0, cy + 15.0), QPointF(cx + 20.0, cy + 15.0))
        p.end()


def animate_dialog_flip_open(dialog: QDialog, parent: QWidget | None = None, duration_ms: int = 200) -> None:
    """Animate a dialog opening with a smooth modern Windows 11 scale & fade transition."""
    dialog.ensurePolished()
    if layout := dialog.layout():
        layout.activate()

    hint = dialog.sizeHint()
    min_hint = dialog.minimumSizeHint()
    min_w = max(dialog.minimumWidth(), min_hint.width(), 120)
    min_h = max(dialog.minimumHeight(), min_hint.height(), 90)
    target_w = max(dialog.width(), hint.width(), min_w)
    target_h = max(dialog.height(), hint.height(), min_h)

    screen = (
        parent.screen()
        if parent is not None and hasattr(parent, "screen") and parent.screen() is not None
        else QApplication.primaryScreen()
    )
    avail = screen.availableGeometry() if screen is not None else QRect(0, 0, 1920, 1080)
    if avail.width() >= min_w:
        target_w = min(target_w, max(min_w, avail.width() - 40))
    if avail.height() >= min_h:
        target_h = min(target_h, max(min_h, avail.height() - 40))

    if parent and parent.isVisible():
        center = parent.mapToGlobal(parent.rect().center())
    else:
        center = avail.center()

    max_x = max(avail.left(), avail.right() - target_w + 1)
    max_y = max(avail.top(), avail.bottom() - target_h + 1)
    target_x = max(avail.left(), min(max_x, center.x() - target_w // 2))
    target_y = max(avail.top(), min(max_y, center.y() - target_h // 2))
    target_rect = QRect(target_x, target_y, target_w, target_h)

    start_w = max(min_w, int(target_w * 0.94))
    start_h = max(min_h, int(target_h * 0.94))
    start_x = max(avail.left(), min(max_x, center.x() - start_w // 2))
    start_y = max(avail.top(), min(max_y, target_y + 10))
    start_rect = QRect(start_x, start_y, start_w, start_h)

    dialog.resize(start_w, start_h)
    dialog.move(start_x, start_y)
    dialog.setWindowOpacity(0.0)

    group = QParallelAnimationGroup(dialog)
    if (start_w, start_h) == (target_w, target_h):
        move_anim = QPropertyAnimation(dialog, b"pos", group)
        move_anim.setDuration(duration_ms)
        move_anim.setStartValue(QPoint(start_x, start_y))
        move_anim.setEndValue(QPoint(target_x, target_y))
        move_anim.setEasingCurve(QEasingCurve.OutCubic)
        group.addAnimation(move_anim)
    else:
        geo_anim = QPropertyAnimation(dialog, b"geometry", group)
        geo_anim.setDuration(duration_ms)
        geo_anim.setStartValue(start_rect)
        geo_anim.setEndValue(target_rect)
        geo_anim.setEasingCurve(QEasingCurve.OutCubic)
        group.addAnimation(geo_anim)

    op_anim = QPropertyAnimation(dialog, b"windowOpacity", group)
    op_anim.setDuration(max(90, int(duration_ms * 0.85)))
    op_anim.setStartValue(0.0)
    op_anim.setEndValue(1.0)
    op_anim.setEasingCurve(QEasingCurve.OutCubic)
    group.addAnimation(op_anim)

    def _on_flip_finished():
        dialog.setWindowOpacity(1.0)

    group.finished.connect(_on_flip_finished)
    dialog._flip_anim = group
    dialog.show()
    group.start()


class CustomTitleBar(QWidget):
    def __init__(self, parent: QWidget):
        super().__init__(parent)
        self.parent_window = parent
        self.setObjectName("customTitleBar")
        self.setFixedHeight(46)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(10, 3, 8, 0)
        layout.setSpacing(6)

        self.menu_btn = QPushButton()
        self.menu_btn.setObjectName("titleActionBtn")
        self.menu_btn.setFixedSize(34, 32)
        self.menu_btn.setIcon(_make_vector_icon("menu", "#C9D1D9", "#4F8CFF", 18))
        self.menu_btn.setToolTip("Menu — Projects, Sessions & Tools")
        self.menu_btn.setCursor(Qt.PointingHandCursor)
        layout.addWidget(self.menu_btn)

        self.icon_label = QLabel()
        self.icon_label.setObjectName("titleIcon")
        self.icon_label.setFixedSize(16, 16)
        self.icon_label.setScaledContents(True)
        icon_path = Path(__file__).resolve().parent.parent / "assets" / "icon.png"
        if icon_path.exists():
            self.icon_label.setPixmap(QPixmap(str(icon_path)))
        layout.addWidget(self.icon_label)

        self.brand_label = QLabel("RiftShell")
        self.brand_label.setObjectName("titleBrand")
        layout.addWidget(self.brand_label)

        self.version_badge = QLabel(f"v{__version__}")
        self.version_badge.setObjectName("titleBadge")
        layout.addWidget(self.version_badge)

        layout.addStretch(1)

        self.center_pill = QPushButton("📁  WORKSPACE  ·  riftshell  ▾", self)
        self.center_pill.setObjectName("titleCenterPill")
        self.center_pill.setToolTip("Switch or open a project folder")
        self.center_pill.setCursor(Qt.PointingHandCursor)
        self.center_pill.show()

        self.files_toggle_btn = QPushButton("Files")
        self.files_toggle_btn.setObjectName("titleActionBtn")
        self.files_toggle_btn.setToolTip("Toggle Project Files & Changes (Ctrl+B)")
        self.files_toggle_btn.setCursor(Qt.PointingHandCursor)
        self.files_toggle_btn.setFixedHeight(28)

        self.orbit_toggle_btn = QPushButton("Orbit")
        self.orbit_toggle_btn.setObjectName("titleActionBtn")
        self.orbit_toggle_btn.setToolTip("Toggle Orbit AI Panel")
        self.orbit_toggle_btn.setCursor(Qt.PointingHandCursor)
        self.orbit_toggle_btn.setFixedHeight(28)

        layout.addWidget(self.files_toggle_btn)
        layout.addWidget(self.orbit_toggle_btn)

        self.setCursor(Qt.ArrowCursor)
        self.min_btn = QPushButton("—")
        self.min_btn.setObjectName("titleMinBtn")
        self.min_btn.setToolTip("Minimize")
        self.min_btn.setFixedSize(44, 34)
        self.min_btn.setCursor(Qt.ArrowCursor)

        self.max_btn = QPushButton("□")
        self.max_btn.setObjectName("titleMaxBtn")
        self.max_btn.setToolTip("Maximize / Restore")
        self.max_btn.setFixedSize(44, 34)
        self.max_btn.setCursor(Qt.ArrowCursor)

        self.close_btn = QPushButton("✕")
        self.close_btn.setObjectName("titleCloseBtn")
        self.close_btn.setToolTip("Close")
        self.close_btn.setFixedSize(44, 34)
        self.close_btn.setCursor(Qt.ArrowCursor)

        layout.addWidget(self.min_btn)
        layout.addWidget(self.max_btn)
        layout.addWidget(self.close_btn)

        self.min_btn.clicked.connect(self._on_minimize_clicked)
        self.max_btn.clicked.connect(self._toggle_maximize)
        self.close_btn.clicked.connect(self.parent_window.close)

    def _on_minimize_clicked(self):
        if hasattr(self.parent_window, "animate_minimize"):
            self.parent_window.animate_minimize()
        else:
            self.parent_window.showMinimized()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._position_center_pill()

    def _position_center_pill(self):
        self.center_pill.adjustSize()
        label_width = min(max(240, self.center_pill.sizeHint().width() + 36), max(240, self.width() - 360))
        label_height = 28
        self.center_pill.setGeometry(
            max(0, (self.width() - label_width) // 2),
            (self.height() - label_height) // 2 + 2,
            label_width,
            label_height,
        )

    def _toggle_maximize(self):
        if self.parent_window.isMaximized():
            self.parent_window.showNormal()
            self.max_btn.setText("□")
        else:
            self.parent_window.showMaximized()
            self.max_btn.setText("⧉")

    def update_max_icon(self, is_maximized: bool):
        self.max_btn.setText("⧉" if is_maximized else "□")

    def set_workspace_text(self, text: str):
        self.center_pill.setText(text)
        self._position_center_pill()

    def mouseDoubleClickEvent(self, event):
        if event.button() == Qt.LeftButton:
            self._toggle_maximize()
            event.accept()

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            wh = self.parent_window.windowHandle()
            if wh and hasattr(wh, "startSystemMove"):
                wh.startSystemMove()
                event.accept()
                return
        super().mousePressEvent(event)
