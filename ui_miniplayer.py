"""Floating mini-player pill: cover with progress ring, title, transport, pin."""
from __future__ import annotations

import os

from PySide6.QtCore import QPoint, QPointF, QRect, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QGuiApplication, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import QApplication, QHBoxLayout, QVBoxLayout, QWidget

import styles
from brand import APP_NAME
from shortcuts import manager
from ui_widgets import ElidedLabel, IconButton, PlayButton, rounded_pixmap

WIDTH, HEIGHT, MARGIN = 392, 76, 6


def on_screen(pos: QPoint) -> QPoint:
    """Nearest position that shows the whole pill on one connected screen."""
    center = QRect(pos.x(), pos.y(), WIDTH, HEIGHT).center()

    def distance(area: QRect) -> int:
        dx = max(area.left() - center.x(), 0, center.x() - area.right())
        dy = max(area.top() - center.y(), 0, center.y() - area.bottom())
        return dx * dx + dy * dy

    areas = [s.availableGeometry() for s in QGuiApplication.screens()]
    if not areas:
        return pos
    area = min(areas, key=distance)
    return QPoint(max(area.left(), min(pos.x(), area.right() + 1 - WIDTH)),
                  max(area.top(), min(pos.y(), area.bottom() + 1 - HEIGHT)))


class RingCover(QWidget):
    """Round cover thumbnail inside a circular progress ring."""
    SIZE = 58

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedSize(self.SIZE, self.SIZE)
        self.setAttribute(Qt.WA_TransparentForMouseEvents)
        self._pm: QPixmap | None = None
        self._cache: QPixmap | None = None
        self._frac = 0.0
        styles.accents().changed.connect(self.update)
        styles.accents().themeChanged.connect(self._invalidate)

    def _invalidate(self) -> None:
        self._cache = None
        self.update()

    def set_image(self, pm: QPixmap | None) -> None:
        self._pm = pm if pm is not None and not pm.isNull() else None
        self._invalidate()

    def set_fraction(self, frac: float) -> None:
        frac = max(0.0, min(1.0, frac))
        if int(frac * 720) != int(self._frac * 720):
            self._frac = frac
            self.update()

    def paintEvent(self, event) -> None:
        c = styles.current()
        dpr = self.devicePixelRatioF()
        inner = self.SIZE - 12
        if self._cache is None or self._cache.devicePixelRatio() != dpr:
            self._cache = rounded_pixmap(self._pm or styles.placeholder_cover(inner * 3), inner, inner / 2, dpr)
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.drawPixmap(6, 6, self._cache)
        ring = QRectF(2, 2, self.SIZE - 4, self.SIZE - 4)
        p.setBrush(Qt.NoBrush)
        p.setPen(QPen(QColor(c["border"]), 3))
        p.drawEllipse(ring)
        if self._frac > 0:
            p.setPen(QPen(QColor(c["accent"]), 3, Qt.SolidLine, Qt.RoundCap))
            p.drawArc(ring, 90 * 16, -int(self._frac * 360 * 16))


class MiniPlayer(QWidget):
    """Top-level on purpose: Windows hides owned windows with their minimized owner."""
    playPause = Signal()
    nextTrack = Signal()
    prevTrack = Signal()
    expandRequested = Signal()
    pinChanged = Signal(bool)
    moved = Signal(QPoint)

    def __init__(self, pinned: bool = True):
        super().__init__(None, Qt.Tool | Qt.FramelessWindowHint | Qt.NoDropShadowWindowHint)
        self.setWindowTitle(f"{APP_NAME} Mini Player")
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setWindowFlag(Qt.WindowStaysOnTopHint, pinned)
        self.setFixedSize(WIDTH, HEIGHT)
        self.setAttribute(Qt.WA_AlwaysShowToolTips)     # the pill is rarely the active window
        self._press: QPoint | None = None               # global position of the mouse press
        self._drag: QPoint | None = None                # offset while this widget moves itself
        self._settle = QTimer(self)                     # the window has come to rest
        self._settle.setSingleShot(True)
        self._settle.setInterval(350)
        self._settle.timeout.connect(self._settled)
        h = QHBoxLayout(self)
        h.setContentsMargins(MARGIN + 6, MARGIN, MARGIN + 12, MARGIN)
        h.setSpacing(4)
        self.cover = RingCover()
        h.addWidget(self.cover)
        h.addSpacing(6)
        text = QVBoxLayout()
        text.setSpacing(0)
        self.title = ElidedLabel(APP_NAME)
        self.artist = ElidedLabel("Nothing playing")
        self.artist.setObjectName("Dim")
        self.title.setStyleSheet("font-size: 10.5pt; font-weight: 600;")
        for lbl in (self.title, self.artist):
            lbl.setAttribute(Qt.WA_TransparentForMouseEvents)
        text.addStretch(1)
        text.addWidget(self.title)
        text.addWidget(self.artist)
        text.addStretch(1)
        h.addLayout(text, 1)
        self.b_prev = IconButton("prev", "Previous", size=30)
        self.b_play = PlayButton("play", "Play / Pause", size=40)
        self.b_next = IconButton("next", "Next", size=30)
        self.b_pin = IconButton("pin", "Always on top", checkable=True, size=26)
        self.b_pin.setChecked(pinned)
        self.b_expand = IconButton("expand", "Back to the full window", size=26)
        for b in (self.b_prev, self.b_play, self.b_next):
            h.addWidget(b)
        side = QVBoxLayout()
        side.setSpacing(2)
        side.addWidget(self.b_expand)
        side.addWidget(self.b_pin)
        h.addSpacing(4)
        h.addLayout(side)
        self.b_prev.clicked.connect(self.prevTrack)
        self.b_play.clicked.connect(self.playPause)
        self.b_next.clicked.connect(self.nextTrack)
        self.b_expand.clicked.connect(self.expandRequested)
        self.b_pin.toggled.connect(self._pin)
        for action, signal in (("play_pause", self.playPause), ("next_track", self.nextTrack),
                               ("prev_track", self.prevTrack), ("mini", self.expandRequested)):
            manager().bind(self, action, signal.emit)
        styles.accents().changed.connect(self.update)
        app = QGuiApplication.instance()
        app.screenAdded.connect(self._watch_screen)
        app.screenRemoved.connect(self._screens_changed)
        for screen in QGuiApplication.screens():
            self._watch_screen(screen)

    # --- state from the main window
    def set_track(self, track: dict | None) -> None:
        if not track:
            self.title.setText(APP_NAME)
            self.artist.setText("Nothing playing")
            self.cover.set_fraction(0.0)
        else:
            self.title.setText(track.get("title") or os.path.basename(track.get("path", "")))
            self.artist.setText(track.get("artist") or track.get("album") or "Unknown artist")
        self.setToolTip(styles.plain_tip(f"{self.title.text()}\n{self.artist.text()}"))

    def set_cover(self, pm: QPixmap | None) -> None:
        self.cover.set_image(pm)

    def set_state(self, state: str) -> None:
        self.b_play.set_kind("pause" if state == "playing" else "play")

    def set_position(self, pos: float, dur: float) -> None:
        if self.isVisible():
            self.cover.set_fraction(pos / dur if dur > 0 else 0.0)

    # --- window behaviour
    def _pin(self, on: bool) -> None:
        pos, visible = self.pos(), self.isVisible()
        self.setWindowFlag(Qt.WindowStaysOnTopHint, on)   # recreates the native window
        if visible:
            self.move(pos)
            self.show()
        self.pinChanged.emit(on)

    def place(self, saved: list | None) -> None:
        """Restore the saved position, moved onto a connected screen if necessary."""
        if saved and len(saved) == 2:
            self.move(on_screen(QPoint(int(saved[0]), int(saved[1]))))
            return
        area = QGuiApplication.primaryScreen().availableGeometry()
        self.move(area.right() - WIDTH - 20, area.bottom() - HEIGHT - 20)

    def _watch_screen(self, screen) -> None:
        screen.availableGeometryChanged.connect(self._screens_changed)

    def _screens_changed(self, _what=None) -> None:
        """A monitor was unplugged or its resolution changed: stay reachable."""
        if self.isVisible():
            self._settle.start()

    def _settled(self) -> None:
        if not self.isVisible():
            return
        if QApplication.mouseButtons() & Qt.LeftButton:      # still being dragged
            self._settle.start()
            return
        target = on_screen(self.pos())
        if target != self.pos():
            self.move(target)
        self.moved.emit(target)

    def moveEvent(self, event) -> None:
        super().moveEvent(event)
        if self.isVisible():
            self._settle.start()

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.LeftButton:
            self._press = event.globalPosition().toPoint()

    def mouseMoveEvent(self, event) -> None:
        if not event.buttons() & Qt.LeftButton:
            self._press = self._drag = None
            return
        here = event.globalPosition().toPoint()
        if self._drag is not None:
            self.move(here - self._drag)
        elif self._press is not None and \
                (here - self._press).manhattanLength() >= QApplication.startDragDistance():
            # Windows moves the window itself.  Doing it here would work in logical
            # coordinates, which jump between monitors with different scaling.
            offset, self._press = self._press - self.pos(), None
            handle = self.windowHandle()
            if handle is None or not handle.startSystemMove():
                self._drag = offset
                self.move(here - offset)

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == Qt.LeftButton:
            self._press = self._drag = None
            if self._settle.isActive():      # it was moved: no need to wait any longer
                self._settle.stop()
                self._settled()

    def hideEvent(self, event) -> None:
        self._press = self._drag = None
        self._settle.stop()
        super().hideEvent(event)

    def mouseDoubleClickEvent(self, event) -> None:
        if event.button() == Qt.LeftButton:
            self.expandRequested.emit()

    def keyPressEvent(self, event) -> None:
        if event.key() == Qt.Key_Escape:
            self.expandRequested.emit()
        else:
            super().keyPressEvent(event)

    def closeEvent(self, event) -> None:
        """Alt+F4 on the pill returns to the main window instead of losing the app."""
        if event.spontaneous():
            event.ignore()
            self.expandRequested.emit()
            return
        super().closeEvent(event)

    def paintEvent(self, event) -> None:
        c = styles.current()
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        r = QRectF(self.rect()).adjusted(MARGIN, MARGIN, -MARGIN, -MARGIN)
        p.setPen(Qt.NoPen)
        for i in range(MARGIN):
            p.setBrush(QColor(0, 0, 0, 10))
            grow = MARGIN - i - 0.5
            p.drawRoundedRect(r.adjusted(-grow, -grow + 1, grow, grow), 32 + grow, 32 + grow)
        path = QPainterPath()
        path.addRoundedRect(r, 32, 32)
        p.fillPath(path, QColor(c["panel"]))
        p.setClipPath(path)
        p.setBrush(styles.rgba(c["glow1"], 0.75))
        p.setOpacity(0.55)
        p.drawEllipse(QPointF(r.left() + 30, r.center().y()), 95, 60)
        p.setOpacity(1.0)
        p.setClipping(False)
        p.setPen(QPen(QColor(c["spec_hi"]), 1))
        p.setBrush(Qt.NoBrush)
        p.drawRoundedRect(r, 32, 32)
