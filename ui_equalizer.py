"""Studio Pro: 12-fader parametric equalizer and DSP panel of the main window.

    ResponseCurve   what the filters really do (computed from their coefficients, not a
                    line through the nodes), with one draggable node per band
    Fader           vertical slider with its dB value above and its frequency below
    Knob            rotary control
    PowerSwitch     ENABLE DSP: compare the processed with the untouched sound

Faders, nodes, knobs and presets all go through StudioPanel.set_sound(): one
DspSettings object holds the state, and the widgets only show it.  The panel is part of
the window, not a dialog: music, playlists and shortcuts stay usable while it is open.

The marks use the theme's own accent (electric cyan on the dark themes), not the colour
of the album cover: a measuring instrument should not change colour with the track.
"""
from __future__ import annotations

import math
from dataclasses import replace
from typing import TYPE_CHECKING

from PySide6.QtCore import QPointF, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import (QColor, QFontMetricsF, QLinearGradient, QPainter, QPainterPath, QPen, QPixmap,
                           QPolygonF, QRadialGradient)
from PySide6.QtWidgets import (QAbstractButton, QAbstractSlider, QComboBox, QFrame, QGridLayout, QHBoxLayout,
                               QInputDialog, QLabel, QMessageBox, QPushButton, QSizePolicy, QVBoxLayout, QWidget)

import dsp
import styles
from database import Database
from dsp import CLASSIC_PRESETS, EQ_BANDS, EQ_PRESETS, MAX_DB, N, PRO_PRESETS, DspSettings
from lazyload import lazy
from shortcuts import manager
from ui_widgets import IconButton

if TYPE_CHECKING:
    import numpy as np
else:
    np = lazy("numpy")

CUSTOM = "Custom"


def band_label(freq: int) -> str:
    return f"{freq / 1000:g}k" if freq >= 1000 else str(freq)


def db_text(value: float) -> str:
    return "0.0" if abs(value) < 0.05 else f"{value:+.1f}"


def _accent() -> QColor:
    return QColor(styles.current()["theme_accent"])


def _faded(color: QColor, alpha: float) -> QColor:
    out = QColor(color)
    out.setAlphaF(alpha)
    return out


# ------------------------------------------------------------------- controls
class _Value(QAbstractSlider):
    """What faders and knobs share: wheel, keys and a double click for the default."""

    def __init__(self, name: str, lo: int, hi: int, default: int, step: int, tip: str, parent=None):
        super().__init__(parent)
        self.name, self.default = name, default
        self.setRange(lo, hi)
        self.setValue(default)
        self.setSingleStep(step)
        self.setPageStep(step * 4)
        self.setFocusPolicy(Qt.TabFocus)        # a click leaves the keyboard to the playlist
        self.setCursor(Qt.PointingHandCursor)
        self.setAccessibleName(name)
        self.setToolTip(tip)
        self._turned = 0.0
        self.valueChanged.connect(lambda _v: self.update())

    def mouseDoubleClickEvent(self, event) -> None:
        if event.button() == Qt.LeftButton:
            self.setSliderDown(False)
            self.setValue(self.default)

    def wheelEvent(self, event) -> None:
        self._turned += event.angleDelta().y() / 120.0      # touchpads send small parts of a notch
        notches = int(self._turned)
        if notches:
            self._turned -= notches
            self.setValue(self.value() + notches * self.singleStep())
        event.accept()

    def enterEvent(self, event) -> None:
        super().enterEvent(event)
        self.update()

    def leaveEvent(self, event) -> None:
        super().leaveEvent(event)
        self.update()

    def mouseReleaseEvent(self, event) -> None:
        self.setSliderDown(False)
        self.update()


class Fader(_Value):
    """-12.0 .. +12.0 dB; value() is in tenths of a dB."""
    TOP, BOTTOM = 26, 24            # room for the value above and the name below

    def __init__(self, name: str, label: str, parent=None):
        limit = int(MAX_DB * 10)
        super().__init__(name, -limit, limit, 0, 5, f"{name}: drag, wheel, or double-click for 0 dB", parent)
        self.label = label
        self._grip = 0.0
        self.setOrientation(Qt.Vertical)
        self.setMinimumSize(34, 132)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)

    def sizeHint(self) -> QSize:
        return QSize(44, 176)

    def _y(self, value: int) -> float:
        top, bottom = self.TOP + 8, self.height() - self.BOTTOM - 8
        return bottom - (value - self.minimum()) / (self.maximum() - self.minimum()) * (bottom - top)

    def _value_at(self, y: float) -> int:
        top, bottom = self.TOP + 8, self.height() - self.BOTTOM - 8
        return round(self.minimum() + (bottom - y) / max(1.0, bottom - top) * (self.maximum() - self.minimum()))

    def mousePressEvent(self, event) -> None:
        if event.button() != Qt.LeftButton:
            return
        y = event.position().y()
        at = self._y(self.value())
        self._grip = y - at if abs(y - at) <= 9 else 0.0     # grabbing the cap must not move it
        self.setSliderDown(True)
        if not self._grip:
            self.setValue(self._value_at(y))

    def mouseMoveEvent(self, event) -> None:
        if self.isSliderDown():
            value = self._value_at(event.position().y() - self._grip)
            self.setValue(0 if abs(value) < 3 else value)     # 0 dB is easy to hit

    def paintEvent(self, event) -> None:
        c = styles.current()
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        on = bool(self.parent() is None or getattr(self.parent(), "lit", True))
        accent = _accent() if on else QColor(c["faint"])
        mid = round(self.width() / 2)
        hot = self.underMouse() or self.isSliderDown() or self.hasFocus()
        top, bottom, zero, y = self._y(self.maximum()), self._y(self.minimum()), self._y(0), self._y(self.value())

        p.setFont(styles.ui_font(8, 600))
        p.setPen(QColor(c["text"] if self.value() or hot else c["dim"]))
        p.drawText(QRectF(0, 2, self.width(), 18), Qt.AlignCenter, db_text(self.value() / 10.0))
        p.setFont(styles.ui_font(8))
        p.setPen(QColor(c["text"] if hot else c["dim"]))
        p.drawText(QRectF(0, self.height() - 19, self.width(), 17), Qt.AlignCenter, self.label)

        p.setPen(QPen(QColor(c["spec"]), 1))
        for db in (-12, -6, 0, 6, 12):
            ty = round(self._y(db * 10)) + 0.5
            half = 11 if db == 0 else 8
            p.drawLine(QPointF(mid - half, ty), QPointF(mid - 5, ty))
            p.drawLine(QPointF(mid + 5, ty), QPointF(mid + half, ty))
        p.setPen(QPen(QColor(c["spec"]), 1))
        p.setBrush(QColor(c["base"]))
        p.drawRoundedRect(QRectF(mid - 2.5, top - 3.5, 5, bottom - top + 7), 2.5, 2.5)
        p.setPen(Qt.NoPen)
        p.setBrush(accent)
        if abs(y - zero) > 1:
            p.drawRoundedRect(QRectF(mid - 1.5, min(y, zero), 3, abs(y - zero)), 1.5, 1.5)
        cap = QRectF(mid - 10.5, round(y) - 6.5, 21, 13)
        p.setPen(QPen(accent if hot else QColor(c["spec_hi"]), 1))
        p.setBrush(QColor(c["sel"] if hot else c["hover"]))
        p.drawRoundedRect(cap, 4, 4)
        p.setPen(QPen(accent, 2, Qt.SolidLine, Qt.RoundCap))
        p.drawLine(QPointF(mid - 5, round(y)), QPointF(mid + 5, round(y)))


class Knob(_Value):
    """Rotary control.  Drag up and down (Shift: finely), wheel, double-click: default."""
    SWEEP = 270.0

    def __init__(self, name: str, lo: int, hi: int, default: int, step: int, text, tip: str,
                 centre: int | None = None, parent=None):
        super().__init__(name, lo, hi, default, step, f"{tip}\nDrag up or down, wheel, double-click to reset", parent)
        self._text = text               # value -> what the display shows
        self._centre = lo if centre is None else centre     # where the ring starts to fill
        self._from = (0.0, 0.0)
        self.setFixedSize(78, 92)

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.LeftButton:
            self._from = (event.position().y(), float(self.value()))
            self.setSliderDown(True)

    def mouseMoveEvent(self, event) -> None:
        if not self.isSliderDown():
            return
        y, start = self._from
        span = self.maximum() - self.minimum()
        speed = span / (900.0 if event.modifiers() & Qt.ShiftModifier else 180.0)
        value = max(self.minimum(), min(self.maximum(), start + (y - event.position().y()) * speed))
        self._from = (event.position().y(), value)        # keeps the fraction, turns back at once at the end
        if self._centre not in (self.minimum(), self.maximum()) and abs(value - self._centre) < span * 0.012:
            value = self._centre
        self.setValue(round(value))

    def paintEvent(self, event) -> None:
        c = styles.current()
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        on = bool(self.parent() is None or getattr(self.parent(), "lit", True))
        accent = _accent() if on else QColor(c["faint"])
        hot = self.underMouse() or self.isSliderDown() or self.hasFocus()
        centre, r = QPointF(self.width() / 2, 29), 23.0
        ring = QRectF(centre.x() - r, centre.y() - r, 2 * r, 2 * r)

        def angle(value: float) -> float:
            part = (value - self.minimum()) / (self.maximum() - self.minimum())
            return 90.0 + self.SWEEP / 2 - part * self.SWEEP           # degrees, counter-clockwise from 3 o'clock

        p.setPen(QPen(QColor(c["spec"]), 4, Qt.SolidLine, Qt.RoundCap))
        p.drawArc(ring, int(angle(self.minimum()) * 16), int(-self.SWEEP * 16))
        a0, a1 = angle(self._centre), angle(self.value())
        if abs(a1 - a0) > 0.5:
            p.setPen(QPen(accent, 4, Qt.SolidLine, Qt.RoundCap))
            p.drawArc(ring, int(a0 * 16), int((a1 - a0) * 16))
        body = QLinearGradient(0, centre.y() - 17, 0, centre.y() + 17)
        body.setColorAt(0.0, QColor(c["sel"] if hot else c["hover"]))
        body.setColorAt(1.0, QColor(c["raised"]))
        p.setPen(QPen(accent if self.hasFocus() else QColor(c["spec_hi"]), 1))
        p.setBrush(body)
        p.drawEllipse(centre, 16.5, 16.5)
        rad = math.radians(a1)
        tip = QPointF(math.cos(rad), -math.sin(rad))
        p.setPen(QPen(accent, 2.4, Qt.SolidLine, Qt.RoundCap))
        p.drawLine(centre + tip * 7.0, centre + tip * 13.0)

        p.setFont(styles.ui_font(8.5, 600))
        p.setPen(QColor(c["text"]))
        p.drawText(QRectF(0, 55, self.width(), 17), Qt.AlignCenter, self._text(self.value()))
        p.setFont(styles.ui_font(7.5))
        p.setPen(QColor(c["text"] if hot else c["dim"]))
        p.drawText(QRectF(0, 72, self.width(), 16), Qt.AlignCenter, self.name)


class PowerSwitch(QAbstractButton):
    """Hardware style switch with a lamp."""

    def __init__(self, text: str, parent=None):
        super().__init__(parent)
        self.setText(text)
        self.setAccessibleName(text)
        self.setCheckable(True)
        self.setCursor(Qt.PointingHandCursor)
        self.setFocusPolicy(Qt.TabFocus)
        width = QFontMetricsF(styles.ui_font(8.5, 700)).horizontalAdvance(text)
        self.setFixedSize(math.ceil(width) + 74, 30)

    def enterEvent(self, event) -> None:
        super().enterEvent(event)
        self.update()

    def leaveEvent(self, event) -> None:
        super().leaveEvent(event)
        self.update()

    def paintEvent(self, event) -> None:
        c, accent, on = styles.current(), _accent(), self.isChecked()
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        hot = self.underMouse() or self.hasFocus()
        p.setPen(QPen(QColor(c["spec_hi"] if hot else c["spec"]), 1))
        p.setBrush(QColor(c["raised"]))
        p.drawRoundedRect(QRectF(0.5, 0.5, self.width() - 1, self.height() - 1), 6, 6)
        track = QRectF(8.5, 7.5, 33, 15)
        p.setPen(QPen(accent if on else QColor(c["spec_hi"]), 1))
        p.setBrush(_faded(accent, 0.30) if on else QColor(c["base"]))
        p.drawRoundedRect(track, 4, 4)
        p.setPen(Qt.NoPen)
        p.setBrush(accent if on else QColor(c["dim"]))
        p.drawRoundedRect(QRectF(track.right() - 15 if on else track.left() + 2, track.top() + 2, 13, 11), 3, 3)
        p.setFont(styles.ui_font(8.5, 700))
        p.setPen(QColor(c["text"] if on else c["dim"]))
        p.drawText(QRectF(50, 0, self.width() - 70, self.height()), Qt.AlignLeft | Qt.AlignVCenter, self.text())
        lamp = QPointF(self.width() - 14, self.height() / 2)
        if on:
            glow = QRadialGradient(lamp, 9)
            glow.setColorAt(0.0, _faded(accent, 0.75))
            glow.setColorAt(1.0, _faded(accent, 0.0))
            p.setPen(Qt.NoPen)
            p.setBrush(glow)
            p.drawEllipse(lamp, 9, 9)
        p.setPen(QPen(QColor(c["spec_hi"]), 1))
        p.setBrush(accent if on else QColor(c["base"]))
        p.drawEllipse(lamp, 3.5, 3.5)


# ------------------------------------------------------------------- the curve
class ResponseCurve(QWidget):
    """Frequency response, 20 Hz to 20 kHz.  The nodes are the faders of the bands."""
    bandMoved = Signal(int, float)          # band, dB
    LOW, HIGH, RANGE = 20.0, 20000.0, 14.0
    LEFT, TOP, RIGHT, BOTTOM = 34, 10, 10, 20
    POINTS = 260

    def __init__(self, parent=None):
        super().__init__(parent)
        self._sound = DspSettings()
        self._rate = 48000
        self._hover = self._drag = -1
        self._turned = 0.0
        self._grid: QPixmap | None = None
        self._line: tuple | None = None         # (key, polygon): computed once per change
        self.setMinimumSize(250, 110)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.setMouseTracking(True)
        self.setAccessibleName("Frequency response")
        styles.accents().themeChanged.connect(self._retheme)

    def _retheme(self) -> None:
        self._grid = None
        self.update()

    def show_sound(self, sound: DspSettings, rate: int) -> None:
        self._sound, self._rate = sound, rate
        self.update()

    # --- geometry
    def _area(self) -> QRectF:
        return QRectF(self.LEFT, self.TOP, max(10, self.width() - self.LEFT - self.RIGHT),
                      max(10, self.height() - self.TOP - self.BOTTOM))

    def _x(self, freq: float) -> float:
        a = self._area()
        return a.left() + math.log(freq / self.LOW) / math.log(self.HIGH / self.LOW) * a.width()

    def _y(self, db: float) -> float:
        a = self._area()
        return a.center().y() - db / self.RANGE * a.height() / 2

    def node(self, band: int) -> QPointF:
        return QPointF(self._x(EQ_BANDS[band]), self._y(self._sound.gains[band]))

    def _node_at(self, pos: QPointF) -> int:
        best, distance = -1, 18.0
        for i in range(N):
            d = pos - self.node(i)
            away = math.hypot(d.x(), d.y() * 0.6)         # a little generous above and below
            if away < distance:
                best, distance = i, away
        return best

    # --- mouse
    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.LeftButton:
            self._drag = self._node_at(event.position())
            self._set_hover(self._drag)

    def mouseMoveEvent(self, event) -> None:
        if self._drag >= 0 and event.buttons() & Qt.LeftButton:
            a = self._area()
            db = (a.center().y() - event.position().y()) / (a.height() / 2) * self.RANGE
            db = 0.0 if abs(db) < 0.3 else max(-MAX_DB, min(MAX_DB, db))
            self.bandMoved.emit(self._drag, round(db, 1))
        else:
            self._drag = -1
            self._set_hover(self._node_at(event.position()))

    def mouseReleaseEvent(self, event) -> None:
        self._drag = -1
        self._set_hover(self._node_at(event.position()))

    def mouseDoubleClickEvent(self, event) -> None:
        band = self._node_at(event.position())
        if event.button() == Qt.LeftButton and band >= 0:
            self.bandMoved.emit(band, 0.0)

    def wheelEvent(self, event) -> None:
        band = self._node_at(event.position())
        if band < 0:
            event.ignore()
            return
        self._turned += event.angleDelta().y() / 120.0
        notches = int(self._turned)
        if notches:
            self._turned -= notches
            gain = self._sound.gains[band] + notches * 0.5
            self.bandMoved.emit(band, round(max(-MAX_DB, min(MAX_DB, gain)), 1))
        event.accept()

    def enterEvent(self, event) -> None:
        super().enterEvent(event)
        self._set_hover(self._node_at(event.position()))

    def leaveEvent(self, event) -> None:
        self._set_hover(-1)
        super().leaveEvent(event)

    def _set_hover(self, band: int) -> None:
        if band != self._hover:
            self._hover = band
            self.setCursor(Qt.SizeVerCursor if band >= 0 else Qt.ArrowCursor)
            self.update()

    # --- painting
    def _render_grid(self) -> QPixmap:
        c, dpr = styles.current(), self.devicePixelRatioF()
        pm = QPixmap(math.ceil(self.width() * dpr), math.ceil(self.height() * dpr))
        pm.setDevicePixelRatio(dpr)
        pm.fill(Qt.transparent)
        p = QPainter(pm)
        p.setRenderHint(QPainter.Antialiasing)
        a = self._area()
        p.setPen(QPen(QColor(c["spec"]), 1))
        p.setBrush(QColor(c["base"]))
        p.drawRoundedRect(QRectF(0.5, 0.5, self.width() - 1, self.height() - 1), 6, 6)
        p.setFont(styles.ui_font(7.5))
        for db in (-12, -6, 0, 6, 12):
            y = round(self._y(db)) + 0.5
            p.setPen(QPen(QColor(c["spec_hi"] if db == 0 else c["spec"]), 1))
            p.drawLine(QPointF(a.left(), y), QPointF(a.right(), y))
            p.setPen(QColor(c["dim"]))
            p.drawText(QRectF(0, y - 8, self.LEFT - 6, 16), Qt.AlignRight | Qt.AlignVCenter, f"{db:+d}" if db else "0")
        for freq in (20, 50, 100, 200, 500, 1000, 2000, 5000, 10000, 20000):
            x = round(self._x(freq)) + 0.5
            p.setPen(QPen(QColor(c["spec"]), 1))
            p.drawLine(QPointF(x, a.top()), QPointF(x, a.bottom()))
            p.setPen(QColor(c["dim"]))
            box = QRectF(min(x - 16, self.width() - 36), a.bottom() + 2, 32, 15)
            p.drawText(box, Qt.AlignCenter, band_label(freq))
        p.end()
        return pm

    def _curve(self) -> QPolygonF:
        """The response as a line.  Dense enough that the eye sees a smooth spline."""
        key = (self._sound.gains, self._sound.q, self._rate, self.width(), self.height())
        if self._line is None or self._line[0] != key:
            freqs = np.geomspace(self.LOW, self.HIGH, self.POINTS)
            values = dsp.equalizer_curve(self._sound, freqs, self._rate)
            a = self._area()
            xs = np.linspace(a.left(), a.right(), self.POINTS)
            ys = a.center().y() - np.clip(values, -self.RANGE, self.RANGE) / self.RANGE * a.height() / 2
            self._line = (key, QPolygonF([QPointF(x, y) for x, y in zip(xs.tolist(), ys.tolist())]))
        return self._line[1]

    def paintEvent(self, event) -> None:
        c, on = styles.current(), self._sound.enabled
        accent = _accent() if on else QColor(c["faint"])
        dpr = self.devicePixelRatioF()
        if self._grid is None or self._grid.devicePixelRatio() != dpr \
                or self._grid.width() != math.ceil(self.width() * dpr) \
                or self._grid.height() != math.ceil(self.height() * dpr):
            self._grid = self._render_grid()
        p = QPainter(self)
        p.drawPixmap(0, 0, self._grid)
        p.setRenderHint(QPainter.Antialiasing)
        a, line, zero = self._area(), self._curve(), self._y(0)
        p.setClipRect(a.adjusted(-1, -3, 1, 3))
        under = QPainterPath()
        under.addPolygon(line)
        under.lineTo(a.right(), zero)
        under.lineTo(a.left(), zero)
        under.closeSubpath()
        fill = QLinearGradient(0, a.top(), 0, a.bottom())      # strongest far from the 0 dB line
        for pos, alpha in ((0.0, 0.42), (0.5, 0.06), (1.0, 0.42)):
            fill.setColorAt(pos, _faded(accent, alpha if on else alpha * 0.4))
        p.fillPath(under, fill)
        p.setBrush(Qt.NoBrush)
        if on:
            for width, alpha in ((9, 0.10), (5, 0.20)):         # glow: no graphics effect needed
                p.setPen(QPen(_faded(accent, alpha), width, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
                p.drawPolyline(line)
        p.setPen(QPen(accent, 2, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        p.drawPolyline(line)
        p.setClipping(False)
        for i in range(N):
            at, hot = self.node(i), i == self._hover or i == self._drag
            if hot:
                p.setPen(Qt.NoPen)
                p.setBrush(_faded(accent, 0.28))
                p.drawEllipse(at, 11, 11)
            p.setPen(QPen(accent, 2))
            p.setBrush(accent if hot else QColor(c["panel"]))
            p.drawEllipse(at, 5 if hot else 4, 5 if hot else 4)
        band = self._drag if self._drag >= 0 else self._hover
        if band >= 0:
            text = f"{band_label(EQ_BANDS[band])}Hz  {db_text(self._sound.gains[band])} dB"
            p.setFont(styles.ui_font(8.5, 600))
            at, w = self.node(band), math.ceil(QFontMetricsF(p.font()).horizontalAdvance(text)) + 16
            x = round(max(4, min(self.width() - w - 4, at.x() - w / 2)))
            y = round(at.y() - 34 if at.y() > 44 else at.y() + 14)
            p.setPen(QPen(QColor(c["border"]), 1))
            p.setBrush(QColor(c["raised"]))
            p.drawRoundedRect(QRectF(x + 0.5, y + 0.5, w, 21), 6, 6)
            p.setPen(QColor(c["text"]))
            p.drawText(QRectF(x, y, w, 22), Qt.AlignCenter, text)


# ------------------------------------------------------------------- the panel
class _Group(QWidget):
    """Faders or knobs; "lit" is off while the DSP is bypassed, and they look it."""
    lit = True


class StudioPanel(QFrame):
    closed = Signal()
    enabledChanged = Signal(bool)
    WIDE = 1090             # from here on everything fits side by side
    LISTS = 286             # height that the rest of the window needs to be of use
    LOW, NORMAL, TALL = 206, 258, 352       # heights of the panel

    def __init__(self, engine, db: Database, parent=None):
        super().__init__(parent)
        self.setObjectName("Studio")
        self.engine, self.db = engine, db
        self.sound = DspSettings()
        self._loading = False
        self._mode = ""
        self._save_timer = QTimer(self)      # a drag must not write on every step
        self._save_timer.setSingleShot(True)
        self._save_timer.setInterval(400)
        self._save_timer.timeout.connect(self.store)

        self.power = PowerSwitch("ENABLE DSP")
        self.power.setToolTip("Compare: processed sound / untouched sound")
        self.preset = QComboBox()
        self.preset.setMinimumWidth(120)
        self.preset.setMaximumWidth(240)
        self.preset.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.preset.setAccessibleName("Preset")
        self.b_save = QPushButton("Save Preset…")
        self.b_delete = QPushButton("Delete")
        self.b_delete.setToolTip("Delete the selected preset of your own")
        self.b_reset = QPushButton("Reset")
        self.b_reset.setToolTip("Everything flat, effects off")
        self.title = QLabel("STUDIO PRO")
        self.title.setFont(styles.ui_font(9, 700))
        self.title.setObjectName("Dim")
        self.b_close = IconButton("close", "Close", size=28)
        manager().describe(self.b_close, "Close", "equalizer")
        strip = QHBoxLayout()
        strip.setSpacing(8)
        strip.addWidget(self.power)
        strip.addSpacing(4)
        strip.addWidget(self.preset, 3)
        for b in (self.b_save, self.b_delete, self.b_reset):
            strip.addWidget(b)
        strip.addStretch(2)
        strip.addWidget(self.title)
        strip.addWidget(self.b_close)

        # parents first: _arrange() shows the curve, which would otherwise be a window for a moment
        self.curve = ResponseCurve(self)
        self.fader_box, self.knob_box = _Group(self), _Group(self)
        row = QHBoxLayout(self.fader_box)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(0)
        self.preamp = Fader("Preamp", "Preamp", self.fader_box)
        self.faders = [Fader(f"{band_label(f)}Hz", f"{band_label(f)}Hz", self.fader_box) for f in EQ_BANDS]
        row.addWidget(self.preamp)
        row.addSpacing(8)
        for fader in self.faders:
            row.addWidget(fader)

        def percent(v: int) -> str:
            return f"{v} %" if v else "Off"

        self.k_q = Knob("Q-Factor", int(dsp.Q_MIN * 100), int(dsp.Q_MAX * 100), int(dsp.Q_DEFAULT * 100), 10,
                        lambda v: f"{v / 100:.2f}", "Width of the bands: low = broad, high = narrow",
                        parent=self.knob_box)
        self.k_sub = Knob("Sub-Bass", 0, 100, 0, 5, percent, "Sub-bass enhancer: adds low end and its harmonics",
                          parent=self.knob_box)
        self.k_width = Knob("Stereo Width", 0, 200, 100, 5, lambda v: "Mono" if v == 0 else f"{v} %",
                            "Stereo widener: 0 % mono, 100 % unchanged, 200 % widest", centre=100,
                            parent=self.knob_box)
        self.k_feed = Knob("Crossfeed", 0, 100, 0, 5, percent,
                           "Crossfeed for headphones: each ear also hears a little of the other side",
                           parent=self.knob_box)
        self.k_trim = Knob("RG Trim", -120, 120, 0, 5, lambda v: db_text(v / 10) + " dB",
                           "ReplayGain trim: level in front of the equalizer, kept when the preset changes", centre=0,
                           parent=self.knob_box)
        self.knobs = [self.k_q, self.k_sub, self.k_width, self.k_feed, self.k_trim]
        self.knob_grid = QGridLayout(self.knob_box)
        self.knob_grid.setContentsMargins(0, 0, 0, 0)
        self.knob_grid.setSpacing(2)

        root = QVBoxLayout(self)
        root.setContentsMargins(14, 10, 12, 10)
        root.setSpacing(8)
        root.addLayout(strip)
        self.grid = QGridLayout()
        self.grid.setHorizontalSpacing(14)
        self.grid.setVerticalSpacing(8)
        root.addLayout(self.grid, 1)

        self.power.toggled.connect(self._power_toggled)
        self.preset.activated.connect(self._preset_chosen)
        self.b_save.clicked.connect(self._save_preset)
        self.b_delete.clicked.connect(self._delete_preset)
        self.b_reset.clicked.connect(lambda: self.choose(dsp.FLAT))
        self.b_close.clicked.connect(self.closed)
        self.curve.bandMoved.connect(lambda band, db: self.faders[band].setValue(round(db * 10)))
        for w in (self.preamp, *self.faders, *self.knobs):
            w.valueChanged.connect(self._moved)
        for w in (self.preset, self.b_save, self.b_delete, self.b_reset, self.b_close):
            w.setFocusPolicy(Qt.TabFocus)
        self._arrange("wide")
        self.load()

    # --------------------------------------------------------------- layout
    def fit(self, width: int, free: int) -> bool:
        """Lay out for *width* and *free* pixels of height, which the panel shares with the
        lists below.  False: there is no room for both, it takes the place of the lists."""
        both = free - self.LISTS >= self.LOW
        room = free - self.LISTS if both else free
        mode = "wide" if width >= self.WIDE else "tall" if room >= self.TALL - 36 else "low"
        self.title.setVisible(width >= 900)
        self._arrange(mode)
        self.setFixedHeight(max(self.LOW, min(room, self.TALL if mode == "tall" else self.NORMAL)))
        return both

    def _arrange(self, mode: str) -> None:
        if mode == self._mode:
            return
        self._mode = mode
        columns = 5 if mode == "tall" else 3
        for i, knob in enumerate(self.knobs):
            self.knob_grid.addWidget(knob, i // columns, i % columns)
        for w in (self.curve, self.fader_box, self.knob_box):
            self.grid.removeWidget(w)
        for col in range(3):
            self.grid.setColumnStretch(col, 0)
        self.curve.setVisible(mode != "low")
        self.fader_box.setMinimumWidth(0 if mode != "wide" else 12 * 42)
        if mode == "wide":
            for col, (w, stretch) in enumerate(((self.curve, 5), (self.fader_box, 4), (self.knob_box, 0))):
                self.grid.addWidget(w, 0, col, Qt.AlignVCenter if w is self.knob_box else Qt.Alignment())
                self.grid.setColumnStretch(col, stretch)
        elif mode == "tall":
            self.grid.addWidget(self.curve, 0, 0)
            self.grid.addWidget(self.knob_box, 0, 1, Qt.AlignVCenter)
            self.grid.addWidget(self.fader_box, 1, 0, 1, 2)
            self.grid.setColumnStretch(0, 1)
        else:
            self.grid.addWidget(self.fader_box, 0, 0)
            self.grid.addWidget(self.knob_box, 0, 1, Qt.AlignVCenter)
            self.grid.setColumnStretch(0, 1)

    # --------------------------------------------------------------- state
    def load(self) -> None:
        """Take over what is stored (the command palette changes it as well)."""
        self._fill_presets()
        self.set_sound(dsp.load_settings(self.db), self.db.get("eq_preset"), save=False)

    def set_sound(self, sound: DspSettings, name: str | None = None, save: bool = True) -> None:
        """Show and play *sound*.  *name*: its preset; None keeps the one that is shown."""
        self.sound = sound
        self._loading = True
        self.power.setChecked(sound.enabled)
        self.preamp.setValue(round(sound.preamp * 10))
        for fader, gain in zip(self.faders, sound.gains):
            fader.setValue(round(gain * 10))
        self.k_q.setValue(round(sound.q * 100))
        self.k_sub.setValue(round(sound.sub_bass))
        self.k_width.setValue(round(sound.width))
        self.k_feed.setValue(round(sound.crossfeed))
        self.k_trim.setValue(round(sound.trim * 10))
        if name is not None:
            at = self.preset.findText(dsp.RENAMED_PRESETS.get(name, name))
            self.preset.setCurrentIndex(at if at >= 0 else self.preset.findText(CUSTOM))
        self._loading = False
        self._show(save)

    def _show(self, save: bool) -> None:
        sound = self.sound
        if self.fader_box.lit != sound.enabled:
            for box in (self.fader_box, self.knob_box):
                box.lit = sound.enabled
                for child in box.findChildren(_Value):
                    child.update()
        presets = self.presets()
        name = self.preset.currentText()
        if name in presets and not sound.same_sound(presets[name]):
            self.preset.setCurrentIndex(self.preset.findText(CUSTOM))
            name = CUSTOM
        self.b_delete.setEnabled(name not in EQ_PRESETS and name != CUSTOM)
        self.curve.show_sound(sound, self.engine.rate)
        self.engine.configure_dsp(sound)
        if save:
            self._save_timer.start()

    def _moved(self, _value: int) -> None:
        """A fader, a knob or (through its fader) a node was moved."""
        if self._loading:
            return
        self.sound = DspSettings(
            enabled=self.power.isChecked(), preamp=self.preamp.value() / 10.0,
            gains=tuple(f.value() / 10.0 for f in self.faders), q=self.k_q.value() / 100.0,
            sub_bass=float(self.k_sub.value()), width=float(self.k_width.value()),
            crossfeed=float(self.k_feed.value()), trim=self.k_trim.value() / 10.0)
        self._show(True)

    def _power_toggled(self, on: bool) -> None:
        if not self._loading:
            self.sound = replace(self.sound, enabled=on)
            self._show(True)
        self.enabledChanged.emit(on)

    def store(self) -> None:
        self._save_timer.stop()
        dsp.store_settings(self.db, self.sound, self.preset.currentText())

    def flush(self) -> None:
        if self._save_timer.isActive():
            self.store()

    # --------------------------------------------------------------- presets
    def presets(self) -> dict[str, DspSettings]:
        return {**EQ_PRESETS, **self._own}

    def _fill_presets(self) -> None:
        self._own = {k: v for k, v in dsp.saved_presets(self.db).items() if k not in EQ_PRESETS}
        shown = self.preset.currentText()
        self.preset.clear()
        for group in (PRO_PRESETS, CLASSIC_PRESETS, sorted(self._own, key=str.lower)):
            if group:
                if self.preset.count():
                    self.preset.insertSeparator(self.preset.count())
                self.preset.addItems(list(group))
        self.preset.insertSeparator(self.preset.count())
        self.preset.addItem(CUSTOM)
        self.preset.setCurrentIndex(max(0, self.preset.findText(shown or CUSTOM)))

    def choose(self, name: str) -> None:
        """A preset switches the DSP on: choosing one and hearing nothing would be odd."""
        preset = self.presets().get(name)
        if preset is not None:
            self.set_sound(replace(self.sound.with_sound_of(preset), enabled=True), name)

    def _preset_chosen(self, index: int) -> None:
        self.choose(self.preset.itemText(index))

    def _save_preset(self) -> None:
        name, ok = QInputDialog.getText(self, "Save Custom Preset", "Preset name:")
        name = styles.one_line(name)
        if ok and name:
            self.save_preset(name)

    def save_preset(self, name: str) -> None:
        if name in EQ_PRESETS or name in (CUSTOM, *dsp.RENAMED_PRESETS):
            QMessageBox.warning(self, "Save Preset", "Built-in preset names cannot be overwritten.")
            return
        dsp.save_preset(self.db, name, self.sound)
        self._fill_presets()
        self.set_sound(self.sound, name)

    def _delete_preset(self) -> None:
        name = self.preset.currentText()
        if name in EQ_PRESETS or name == CUSTOM:
            return
        if QMessageBox.question(self, "Delete Preset", f"Delete the preset “{name}”?") != QMessageBox.Yes:
            return
        self.db.delete_eq_preset(name)
        self._fill_presets()
        self.set_sound(self.sound, CUSTOM)
