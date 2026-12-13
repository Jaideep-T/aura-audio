"""Custom-painted building blocks shared by the main window, stage and mini-player.

Every widget reads its colours from a token dict at paint time, so the adaptive
accent only needs a repaint.  Widgets take a ``tokens`` callable: styles.current
for themed windows, styles.stage_tokens for the always-dark stage.
"""
from __future__ import annotations

import ctypes
import logging
import math
import os
import sys
import time
from typing import TYPE_CHECKING

from PySide6.QtCore import (QEasingCurve, QEvent, QMimeData, QObject, QPointF, QRect, QRectF, QSize, Qt, QTimer,
                            QVariantAnimation, Signal)
from PySide6.QtGui import (QColor, QFontMetrics, QFontMetricsF, QGuiApplication, QKeySequence,
                           QLinearGradient, QPainter, QPainterPath, QPen, QPixmap, QPolygonF, QRadialGradient,
                           QTextLayout, QTextOption)
from PySide6.QtWidgets import (QAbstractButton, QAbstractItemView, QApplication, QFrame, QHBoxLayout,
                               QLabel, QMenu, QProgressBar, QScrollArea, QSizePolicy, QSlider, QStyle,
                               QToolButton, QToolTip, QVBoxLayout, QWidget)

import styles
from lazyload import lazy
from playlist_io import PLAYLIST_EXTS, is_url
from tagging import is_audio_file

if TYPE_CHECKING:
    import numpy as np
else:       # needed once music plays, not to show the window
    np = lazy("numpy")

log = logging.getLogger(__name__)


# ------------------------------------------------------------------- helpers
def rounded_pixmap(pm: QPixmap, side: int, radius: float, dpr: float = 1.0) -> QPixmap:
    """Centre-cropped square with rounded corners, sharp on high-DPI screens."""
    px = max(1, int(round(side * dpr)))
    out = QPixmap(px, px)
    out.fill(Qt.transparent)
    if not pm.isNull():
        scaled = pm.scaled(px, px, Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation)
        p = QPainter(out)
        p.setRenderHint(QPainter.Antialiasing)
        path = QPainterPath()
        path.addRoundedRect(QRectF(0, 0, px, px), radius * dpr, radius * dpr)
        p.setClipPath(path)
        p.drawPixmap(int((px - scaled.width()) / 2), int((px - scaled.height()) / 2), scaled)
        p.end()
    out.setDevicePixelRatio(dpr)
    return out



class WheelGlide(QObject):
    """Turns the notches of a mouse wheel into a short glide.

    A wheel sends a handful of notches per second and Qt jumps three lines on each,
    so a list looks like 20 frames per second however fast it paints.  Touchpads and
    free-spinning wheels send small steps already and are left alone."""
    DURATION = 0.16

    def __init__(self, view: QAbstractItemView):
        super().__init__(view)
        self._view = view
        self._bar = view.verticalScrollBar()
        self._from = self._to = self._last = 0
        self._start = 0.0
        self._timer = QTimer(self)
        self._timer.setTimerType(Qt.PreciseTimer)
        self._timer.timeout.connect(self._step)
        self._bar.valueChanged.connect(self._moved)
        view.viewport().installEventFilter(self)

    def eventFilter(self, _viewport, event) -> bool:
        if event.type() == QEvent.Wheel:
            turn = event.angleDelta()
            if turn.y() and turn.y() % 120 == 0 and not turn.x() and event.pixelDelta().isNull() \
                    and not event.modifiers() and self._bar.maximum() > self._bar.minimum():
                self._glide(-turn.y() // 120)
                event.accept()
                return True
            self._timer.stop()
        return False

    def _glide(self, notches: int) -> None:
        lines = QApplication.wheelScrollLines()
        step = lines * self._bar.singleStep() if 0 < lines < 100 else self._bar.pageStep()
        start = self._to if self._timer.isActive() else self._bar.value()
        self._to = max(self._bar.minimum(),
                       min(self._bar.maximum(), start + notches * min(step, self._bar.pageStep())))
        self._from = self._last = self._bar.value()
        self._start = time.perf_counter()
        if not self._timer.isActive():
            screen = self._view.screen()
            self._timer.start(max(8, min(16, int(1000 / max(1.0, screen.refreshRate() if screen else 60.0)))))
            self._step()

    def _step(self) -> None:
        t = min(1.0, (time.perf_counter() - self._start) / self.DURATION + 0.06)
        self._last = round(self._from + (self._to - self._from) * (1.0 - (1.0 - t) ** 3))
        self._bar.setValue(self._last)
        if t >= 1.0:
            self._timer.stop()

    def _moved(self, value: int) -> None:
        if value != self._last:         # the keyboard, the scroll bar or the program took over
            self._timer.stop()


def scroll_smoothly(view: QAbstractItemView) -> QAbstractItemView:
    view.setVerticalScrollMode(QAbstractItemView.ScrollPerPixel)
    view.setHorizontalScrollMode(QAbstractItemView.ScrollPerPixel)
    WheelGlide(view)
    return view


def show_tip(event, widget: QWidget, text: str | None, rect: QRect) -> bool:
    """Answer a ToolTip event of a view: *text* while the mouse stays inside *rect*.  No
    text hides the tip that is showing.  Without that, the one of the previous row stays."""
    if text:
        QToolTip.showText(event.globalPos(), styles.plain_tip(text), widget, rect)
    else:
        hide_tip()
        event.ignore()
    return True


def hide_tip() -> None:
    """The text below the mouse has moved away or changed.  hideText() alone leaves the
    old tip on the screen for another 300 ms, over a row that it does not belong to."""
    if QToolTip.isVisible():
        QToolTip.hideText()
        for window in QApplication.topLevelWidgets():
            if window.inherits("QTipLabel"):
                window.hide()


class ViewTips(QObject):
    """Tooltips of a tree or list that show the full text, and only if it is cut off.  The
    models return no ToolTipRole: they cannot know how much room a row has."""

    def __init__(self, view: QAbstractItemView):
        super().__init__(view)
        self._view = view
        view.viewport().installEventFilter(self)
        view.viewport().setCursor(Qt.CursorShape.ArrowCursor)
        view.verticalScrollBar().valueChanged.connect(lambda _v: hide_tip())

    def eventFilter(self, viewport, event) -> bool:
        if event.type() == QEvent.ToolTip:
            view = self._view
            index = view.indexAt(event.pos())
            rect, text = view.visualRect(index) & viewport.rect(), None
            if index.isValid() and view.sizeHintForIndex(index).width() > rect.width():
                text = str(index.data(Qt.DisplayRole) or "")
            return show_tip(event, viewport, text, rect)
        if event.type() == QEvent.Leave:
            hide_tip()
        return False


def volume_db(percent: int) -> str:
    """Level of a volume setting; the engine squares it, which sounds even to the ear."""
    return f"{40 * math.log10(percent / 100):+.1f} dB".replace("+0.0", "0.0").replace("-", "−") if percent > 0 \
        else "−∞ dB"


def fix_time_width(label: QLabel, prefix: str, digits: int) -> None:
    """Width for *prefix* plus a time of *digits* characters in the label's font."""
    label.ensurePolished()
    label.setFixedWidth(label.fontMetrics().horizontalAdvance(prefix + "0" * digits) + 4)


# ------------------------------------------------------------- drag and drop
NOT_AUDIO = (".htm", ".html", ".jpg", ".jpeg", ".png", ".gif", ".webp", ".svg", ".bmp", ".ico",
             ".pdf", ".txt", ".zip", ".rar", ".7z", ".exe", ".msi", ".css", ".js")
# further names that are certainly no folder either, for network items that are judged by name
NOT_A_FOLDER = NOT_AUDIO + (".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".mp4", ".mkv", ".avi",
                            ".mov", ".lnk", ".ini", ".log", ".nfo", ".cue", ".json", ".xml", ".csv", ".iso")


def dropped_paths(mime: QMimeData, streams: bool = True) -> list[str]:
    """What a drag offers: local paths and, with *streams*, http(s) addresses.
    Nothing is looked up on disk here; the worker that adds them sorts them out."""
    out = []
    for url in mime.urls():
        if url.isLocalFile():
            out.append(url.toLocalFile())
        elif streams and url.scheme() in ("http", "https", "rtsp", "mms") \
                and not url.path().lower().endswith(NOT_AUDIO):
            out.append(url.toString())
    return out


def _is_remote(path: str) -> bool:
    """UNC paths and mapped network drives.  Asks Windows, never the server."""
    if path.startswith(("//", "\\\\")):
        return True
    if sys.platform != "win32" or path[1:2] != ":":
        return False
    return ctypes.windll.kernel32.GetDriveTypeW(path[:2] + "\\") == 4        # DRIVE_REMOTE


def is_droppable(mime: QMimeData, streams: bool = True) -> bool:
    """True if the drag contains at least one folder, audio file, playlist or stream.

    Runs while the mouse button is down, so it must not wait: a server that does not
    answer would freeze the cursor for seconds.  Network items are judged by name."""
    checks = 0
    for path in dropped_paths(mime, streams):
        if is_url(path) or is_audio_file(path) or path.lower().endswith(PLAYLIST_EXTS):
            return True
        checks += 1
        if checks > 40:       # a huge selection: do not stat thousands of files during a drag
            return True
        if _is_remote(path):
            if not path.lower().endswith(NOT_A_FOLDER):      # a folder, as far as the name tells
                return True
        elif os.path.isdir(path):
            return True
    return False


def accept_copy(event) -> None:
    """Accept a drag as a copy.  The action proposed by Explorer is Move while Shift
    is held, and Explorer deletes the source files after an accepted Move."""
    event.setDropAction(Qt.CopyAction)
    event.accept()


def paint_drop_frame(p: QPainter, rect: QRectF, radius: float = 10) -> None:
    """Accent outline and tint that mark a widget as the drop target."""
    c = styles.current()
    p.save()
    p.setRenderHint(QPainter.Antialiasing)
    p.setPen(QPen(QColor(c["accent"]), 2))
    p.setBrush(styles.rgba(c["accent"], 0.08))
    p.drawRoundedRect(rect.adjusted(1, 1, -1, -1), radius, radius)      # on whole pixels: 2 px wide
    p.restore()


class Menu(QMenu):
    """QMenu with real rounded corners."""

    def __init__(self, *args):
        super().__init__(*args)
        self.setWindowFlag(Qt.FramelessWindowHint, True)
        self.setWindowFlag(Qt.NoDropShadowWindowHint, True)
        self.setAttribute(Qt.WA_TranslucentBackground)

    def add_submenu(self, title: str) -> "Menu":
        sub = Menu(title, self)
        self.addMenu(sub)
        return sub

    def run(self, global_pos) -> None:
        """Show as a one-off context menu and free it afterwards."""
        self.exec(global_pos)
        self.deleteLater()


class ElidedLabel(QLabel):
    """Single-line label that elides instead of forcing its parent wider."""

    def __init__(self, text: str = "", parent=None):
        super().__init__(text, parent)
        self.setMinimumWidth(60)
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.setTextFormat(Qt.PlainText)

    def minimumSizeHint(self) -> QSize:
        return QSize(60, self.fontMetrics().height())

    def sizeHint(self) -> QSize:
        return QSize(super().sizeHint().width(), self.fontMetrics().height())

    def is_elided(self) -> bool:
        return self.fontMetrics().horizontalAdvance(styles.one_line(self.text())) > self.width()

    def event(self, event) -> bool:
        """The full text as a tooltip, but only when part of it is hidden."""
        if event.type() == QEvent.ToolTip and not self.toolTip():
            if self.is_elided():
                QToolTip.showText(event.globalPos(), styles.plain_tip(self.text()), self)
            else:
                QToolTip.hideText()
                event.ignore()
            return True
        return super().event(event)

    def paintEvent(self, event) -> None:
        p = QPainter(self)
        p.setPen(self.palette().color(self.foregroundRole()))
        text = self.fontMetrics().elidedText(styles.one_line(self.text()), Qt.ElideRight, self.width())
        p.drawText(self.rect(), int(self.alignment() | Qt.AlignVCenter), text)


class WrapLabel(QLabel):
    """Wrapped plain text that never forces its parent wider: it breaks inside long
    words and paths when it has to, and elides after *max_lines*."""

    def __init__(self, text: str = "", max_lines: int = 3, parent=None):
        super().__init__(text, parent)
        self.max_lines = max_lines
        self._memo: tuple | None = None
        self.setTextFormat(Qt.PlainText)
        policy = QSizePolicy(QSizePolicy.Ignored, QSizePolicy.Minimum)
        policy.setHeightForWidth(True)
        self.setSizePolicy(policy)

    def set_max_lines(self, n: int) -> None:
        if n != self.max_lines:
            self.max_lines = n
            self.updateGeometry()
            self.update()

    def lines(self, width: int) -> tuple[list[str], bool]:
        """(lines, elided) for a given width."""
        text, font = styles.one_line(self.text()), self.font()
        key = (text, width, font.key(), self.max_lines)
        if self._memo and self._memo[0] == key:
            return self._memo[1]
        layout = QTextLayout(text, font)
        option = QTextOption()
        option.setWrapMode(QTextOption.WrapAtWordBoundaryOrAnywhere)
        layout.setTextOption(option)
        raw = text.encode("utf-16-le", "surrogatepass")      # Qt counts UTF-16 units

        def part(start: int, end: int | None = None) -> str:
            return raw[2 * start:None if end is None else 2 * end].decode("utf-16-le", "replace").strip()

        out, elided = [], False
        layout.beginLayout()
        while True:
            line = layout.createLine()
            if not line.isValid():
                break
            line.setLineWidth(max(1, width))
            start, end = line.textStart(), line.textStart() + line.textLength()
            if len(out) == self.max_lines - 1 and 2 * end < len(raw):
                out.append(QFontMetrics(font).elidedText(part(start), Qt.ElideRight, width))
                elided = True
                break
            out.append(part(start, end))
        layout.endLayout()
        self._memo = (key, (out, elided))
        return out, elided

    def hasHeightForWidth(self) -> bool:
        return True

    def heightForWidth(self, width: int) -> int:
        return max(1, len(self.lines(width)[0])) * self.fontMetrics().lineSpacing() + 2

    def sizeHint(self) -> QSize:
        width = self.width() if self.width() > 60 else 200
        return QSize(width, self.heightForWidth(width))

    def minimumSizeHint(self) -> QSize:
        return QSize(40, self.fontMetrics().lineSpacing())

    def event(self, event) -> bool:
        if event.type() == QEvent.ToolTip and not self.toolTip():
            if self.lines(self.width())[1]:
                QToolTip.showText(event.globalPos(), styles.plain_tip(self.text()), self)
            else:
                QToolTip.hideText()
                event.ignore()
            return True
        return super().event(event)

    def contextMenuEvent(self, event) -> None:
        if not self.text():
            return
        menu = Menu(self)
        menu.addAction("Copy", lambda: QGuiApplication.clipboard().setText(self.text()))
        menu.run(event.globalPos())

    def paintEvent(self, event) -> None:
        p = QPainter(self)
        p.setPen(self.palette().color(self.foregroundRole()))
        lines, step = self.lines(self.width())[0], self.fontMetrics().lineSpacing()
        free = self.height() - len(lines) * step
        y = free / 2 if self.alignment() & Qt.AlignVCenter else 0
        flags = int((self.alignment() & Qt.AlignHorizontal_Mask) | Qt.AlignVCenter)
        for line in lines:
            p.drawText(QRectF(0, y, self.width(), step), flags, line)
            y += step


def scroll_page(page: QWidget) -> QScrollArea:
    """Frameless scroll area for a dialog page: on low screens the page scrolls and
    the dialog buttons below it stay visible."""
    area = QScrollArea()
    area.setWidgetResizable(True)
    area.setFrameShape(QFrame.NoFrame)
    area.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
    area.setWidget(page)
    page.setAutoFillBackground(False)
    hint = page.minimumSizeHint().width() + area.verticalScrollBar().sizeHint().width() + 4
    area.setMinimumWidth(max(area.minimumWidth(), hint))
    return area


# ------------------------------------------------------------------- buttons
class IconButton(QToolButton):
    """Flat vector-icon button; checked state uses the adaptive accent."""

    def __init__(self, kind: str, tip: str = "", checkable: bool = False, size: int = 34,
                 tokens=styles.current, parent=None):
        super().__init__(parent)
        self._tokens = tokens
        self._tint: str | None = None
        self.setProperty("iconKind", kind)
        self.setToolTip(tip)
        self.setAccessibleName(tip)
        self.setCheckable(checkable)
        self.setFixedSize(size, size)
        self.setCursor(Qt.PointingHandCursor)
        styles.accents().changed.connect(self.update)

    def kind(self) -> str:
        return self.property("iconKind")

    def set_kind(self, kind: str, tint: str | None = None) -> None:
        """tint: token name to force ("accent", "dim"), None for the default."""
        self.setProperty("iconKind", kind)
        self._tint = tint
        self.update()

    def enterEvent(self, event) -> None:
        super().enterEvent(event)
        self.update()

    def leaveEvent(self, event) -> None:
        super().leaveEvent(event)
        self.update()

    def paintEvent(self, event) -> None:
        c = self._tokens()
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        r = QRectF(self.rect()).adjusted(1, 1, -1, -1)
        hot = self.underMouse() and self.isEnabled()
        if self.isDown() or hot or self.isChecked():
            p.setPen(Qt.NoPen)
            fill = QColor(c["sel"] if self.isDown() else c["hover"])
            if self.isChecked() and not hot:
                fill = styles.rgba(c["accent"], 0.16)
            p.setBrush(fill)
            p.drawRoundedRect(r, 6, 6)
        if self.hasFocus():
            p.setPen(QPen(QColor(c["dim"]), 1))
            p.setBrush(Qt.NoBrush)
            p.drawRoundedRect(r.adjusted(0.5, 0.5, -0.5, -0.5), 6, 6)      # a 1 px line sits on half pixels
        color = c[self._tint] if self._tint else c["accent"] if self.isChecked() else c["text"]
        if not self.isEnabled():
            color = c["faint"]
        side = min(self.width(), self.height()) * 0.60
        styles.draw_icon(p, self.kind(), QRectF((self.width() - side) / 2, (self.height() - side) / 2,
                                                side, side), color)


class PlayButton(IconButton):
    """Round accent-filled primary transport button."""

    def paintEvent(self, event) -> None:
        c = self._tokens()
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        r = QRectF(self.rect()).adjusted(2, 2, -2, -2)
        if self.isDown():
            r.adjust(1, 1, -1, -1)
        grad = QLinearGradient(r.topLeft(), r.bottomRight())
        grad.setColorAt(0.0, QColor(c["accent2"] if self.underMouse() else c["accent"]))
        grad.setColorAt(1.0, QColor(c["accent"]))
        p.setPen(QPen(QColor(c["text"]), 1.5) if self.hasFocus() else Qt.NoPen)
        p.setBrush(grad)
        p.drawEllipse(r)
        side = r.width() * 0.52
        styles.draw_icon(p, self.kind(), QRectF(r.center().x() - side / 2, r.center().y() - side / 2,
                                                side, side), c["hl_text"])


class RailButton(QAbstractButton):
    """One entry of the sidebar: a card of 68 x 62 in which nothing moves when it becomes
    the active one; only colours change and the bar at its left edge appears."""
    WIDTH, HEIGHT, LOWEST = 68, 62, 44

    def __init__(self, kind: str, text: str, parent=None):
        super().__init__(parent)
        self._kind = kind
        self.setText(text)
        self.setAccessibleName(text)
        self.setCheckable(True)
        self.setAutoExclusive(True)
        self.setFocusPolicy(Qt.TabFocus)
        self.setFixedSize(self.WIDTH, self.HEIGHT)
        self.setCursor(Qt.PointingHandCursor)
        styles.accents().changed.connect(self.update)

    def enterEvent(self, event) -> None:
        super().enterEvent(event)
        self.update()

    def leaveEvent(self, event) -> None:
        super().leaveEvent(event)
        self.update()

    def paintEvent(self, event) -> None:
        c = styles.current()
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        r = QRectF(self.rect())
        on = self.isChecked()
        if on or self.underMouse():
            p.setPen(Qt.NoPen)
            p.setBrush(styles.rgba(c["accent"], 0.14) if on else QColor(c["hover"]))
            p.drawRoundedRect(r, 10, 10)
        if self.hasFocus():
            p.setPen(QPen(QColor(c["dim"]), 1))
            p.setBrush(Qt.NoBrush)
            p.drawRoundedRect(r.adjusted(0.5, 0.5, -0.5, -0.5), 9.5, 9.5)
        if on:
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(c["accent"]))
            p.drawRoundedRect(QRectF(0, (self.height() - 26) // 2, 3, 26), 1.5, 1.5)
        top = (self.height() - 42) // 2         # icon 24, gap 2, text 16: the same room above and below
        styles.draw_nav_icon(p, self._kind, (self.width() - 24) // 2, top, c["accent"] if on else c["dim"],
                             c["accent"] if on else None)
        p.setFont(styles.ui_font(8, 600))       # the same weight always: the text must not jump either
        p.setPen(QColor(c["text"] if on else c["dim"]))
        p.drawText(QRectF(0, top + 26, self.width(), 16), Qt.AlignCenter, self.text())


class NavRail(QWidget):
    """Vertical navigation.  On a window too low for six cards all of them shrink alike,
    instead of cutting off the last one."""
    selected = Signal(str)
    GAP = 4

    def __init__(self, entries: list[tuple[str, str]], parent=None):
        """entries: (key, label); the key also names the icon"""
        super().__init__(parent)
        self.setFixedWidth(RailButton.WIDTH + 8)
        v = QVBoxLayout(self)
        v.setContentsMargins(2, 2, 6, 2)
        v.setSpacing(self.GAP)
        self.buttons: dict[str, RailButton] = {}
        for key, label in entries:
            b = RailButton(key, label)
            b.clicked.connect(lambda _c=False, k=key: self.selected.emit(k))
            v.addWidget(b)
            self.buttons[key] = b
        v.addStretch(1)
        self.setMinimumHeight(len(entries) * (RailButton.LOWEST + self.GAP) - self.GAP + 4)

    def minimumSizeHint(self) -> QSize:
        return QSize(self.width(), self.minimumHeight())

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        n = len(self.buttons)
        room = (self.height() - 4 - (n - 1) * self.GAP) // n
        for b in self.buttons.values():
            b.setFixedHeight(max(RailButton.LOWEST, min(RailButton.HEIGHT, room)))

    def set_current(self, key: str) -> None:
        if key in self.buttons:
            self.buttons[key].setChecked(True)


class _Segment(QAbstractButton):
    def __init__(self, kind: str, text: str, parent=None):
        super().__init__(parent)
        self._kind = kind
        self.setText(text)
        self.setShortcut(QKeySequence())        # "Warnings & Errors" would otherwise answer to Alt+Space
        self.setAccessibleName(text)
        self.setCheckable(True)
        self.setAutoExclusive(True)
        self.setFocusPolicy(Qt.TabFocus)
        self.setCursor(Qt.PointingHandCursor)
        self.setFixedHeight(30)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        styles.accents().changed.connect(self.update)

    def sizeHint(self) -> QSize:
        return QSize(QFontMetrics(styles.ui_font(9, 600)).horizontalAdvance(self.text()) + 44, 30)

    def enterEvent(self, event) -> None:
        super().enterEvent(event)
        self.update()

    def leaveEvent(self, event) -> None:
        super().leaveEvent(event)
        self.update()

    def paintEvent(self, event) -> None:
        c, on = styles.current(), self.isChecked()
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        if on or self.underMouse() or self.hasFocus():
            p.setPen(QPen(QColor(c["spec_hi"]), 1) if on or self.hasFocus() else Qt.NoPen)
            p.setBrush(QColor(c["sel"] if on else c["hover"]))
            p.drawRoundedRect(QRectF(self.rect()).adjusted(2.5, 2.5, -2.5, -2.5), 4, 4)
        p.setFont(styles.ui_font(9, 600 if on else 400))
        width = p.fontMetrics().horizontalAdvance(self.text())
        x = round((self.width() - width - 22) / 2)
        styles.draw_icon(p, self._kind, QRectF(x, 7, 16, 16), c["accent"] if on else c["dim"])
        p.setPen(QColor(c["text"] if on else c["dim"]))
        p.drawText(QRectF(x + 22, 0, width + 4, self.height()), Qt.AlignLeft | Qt.AlignVCenter, self.text())


class Segmented(QWidget):
    """One choice out of a few, side by side in a frame: [ List | Album Grid ]."""
    changed = Signal(str)

    def __init__(self, entries: list[tuple[str, str, str]], parent=None):
        """entries: (key, icon, label)"""
        super().__init__(parent)
        h = QHBoxLayout(self)
        h.setContentsMargins(0, 0, 0, 0)
        h.setSpacing(1)
        self.buttons: dict[str, _Segment] = {}
        for key, icon, label in entries:
            b = _Segment(icon, label)
            b.toggled.connect(lambda on, k=key: self.changed.emit(k) if on else None)
            h.addWidget(b, 1)
            self.buttons[key] = b

    def current(self) -> str:
        return next((k for k, b in self.buttons.items() if b.isChecked()), next(iter(self.buttons)))

    def set_current(self, key: str) -> None:
        self.buttons.get(key, next(iter(self.buttons.values()))).setChecked(True)

    def paintEvent(self, event) -> None:
        c = styles.current()
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setPen(QPen(QColor(c["spec"]), 1))
        p.setBrush(QColor(c["base"]))
        p.drawRoundedRect(QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5), 6, 6)
        for b in list(self.buttons.values())[:-1]:
            x = b.geometry().right() + 1.5
            p.drawLine(QPointF(x, 8), QPointF(x, self.height() - 8))


class ThemeSwitcher(QWidget):
    """Four swatches in the top bar: one click per theme."""
    themeSelected = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        h = QHBoxLayout(self)
        h.setContentsMargins(4, 0, 4, 0)
        h.setSpacing(3)
        self.buttons: dict[str, _Swatch] = {}
        for key, theme in styles.THEMES.items():
            b = _Swatch(key)
            b.setToolTip(f"Theme: {theme['name']}")
            b.setAccessibleName(f"Theme: {theme['name']}")
            b.clicked.connect(lambda _c=False, k=key: self.themeSelected.emit(k))
            h.addWidget(b)
            self.buttons[key] = b

    def set_current(self, key: str) -> None:
        if key in self.buttons:
            self.buttons[key].setChecked(True)


class _Swatch(QAbstractButton):
    def __init__(self, key: str, parent=None):
        super().__init__(parent)
        self.key = key
        self.setCheckable(True)
        self.setAutoExclusive(True)
        self.setFocusPolicy(Qt.TabFocus)
        self.setFixedSize(24, 24)
        self.setCursor(Qt.PointingHandCursor)
        styles.accents().changed.connect(self.update)

    def paintEvent(self, event) -> None:
        c, t = styles.current(), styles.THEMES[self.key]
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        center = QPointF(12, 12)
        if self.isChecked() or self.hasFocus():
            p.setPen(QPen(QColor(c["accent"] if self.isChecked() else c["dim"]), 1.6))
            p.setBrush(Qt.NoBrush)
            p.drawEllipse(center, 10.6, 10.6)
        p.setPen(QPen(QColor(c["dim"]), 1))
        p.setBrush(QColor(t["window"]))
        p.drawEllipse(center, 7.4, 7.4)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(c["accent"] if self.key == "obsidian" else t["theme_accent"]))
        p.drawPie(QRectF(6.6, 6.6, 10.8, 10.8), -45 * 16, 180 * 16)


# ------------------------------------------------------------------- sliders
class AccentSlider(QSlider):
    """Slim slider with the adaptive accent; a click jumps to the position."""

    def __init__(self, orientation=Qt.Horizontal, tokens=styles.current, parent=None):
        super().__init__(orientation, parent)
        self._tokens = tokens
        self._turned = 0.0
        self.setCursor(Qt.PointingHandCursor)
        self.setFixedHeight(24)
        styles.accents().changed.connect(self.update)

    def _value_at(self, x: float) -> int:
        return QStyle.sliderValueFromPosition(self.minimum(), self.maximum(),
                                              int(x - 7), max(1, self.width() - 14))

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.LeftButton:
            self.setSliderDown(True)
            self.setValue(self._value_at(event.position().x()))
            event.accept()

    def mouseMoveEvent(self, event) -> None:
        if self.isSliderDown():
            self.setValue(self._value_at(event.position().x()))

    def mouseReleaseEvent(self, event) -> None:
        self.setSliderDown(False)

    def wheelEvent(self, event) -> None:
        """Two steps per notch; touchpads send small parts of one and get an even motion."""
        self._turned += event.angleDelta().y() / 60.0
        steps = int(self._turned)
        self._turned -= steps
        if steps:
            self.setValue(self.value() + steps * self.singleStep())
        event.accept()

    def enterEvent(self, event) -> None:
        super().enterEvent(event)
        self.update()

    def leaveEvent(self, event) -> None:
        super().leaveEvent(event)
        self.update()

    def paintEvent(self, event) -> None:
        c = self._tokens()
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        span = max(1, self.maximum() - self.minimum())
        frac = (self.value() - self.minimum()) / span
        y, w = self.height() / 2, self.width() - 14
        p.setPen(Qt.NoPen)
        p.setBrush(styles.rgba(c["dim"], 0.38))
        p.drawRoundedRect(QRectF(7, y - 2, w, 4), 2, 2)
        on = self.isEnabled()
        p.setBrush(QColor(c["accent"] if on else c["faint"]))
        p.drawRoundedRect(QRectF(7, y - 2, w * frac, 4), 2, 2)
        hot = on and (self.underMouse() or self.isSliderDown() or self.hasFocus())
        if self.hasFocus():
            p.setPen(QPen(QColor(c["accent"]), 2))
        p.setBrush(QColor(c["text"] if on else c["faint"]))
        p.drawEllipse(QPointF(7 + w * frac, y), 6.5 if hot else 5, 6.5 if hot else 5)


class AccentProgressBar(QProgressBar):
    """Scan progress in the live accent (an app style sheet cannot follow it)."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedHeight(16)
        styles.accents().changed.connect(self.update)

    def paintEvent(self, event) -> None:
        c = styles.current()
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        r = QRectF(self.rect())
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(c["raised"]))
        p.drawRoundedRect(r, 8, 8)
        span = self.maximum() - self.minimum()
        if span <= 0:
            text = "Scanning…"
        else:
            frac = max(0.0, min(1.0, (self.value() - self.minimum()) / span))
            p.setBrush(QColor(c["accent"]))
            track = QRectF(0, self.height() - 3, r.width() * frac, 3)
            p.drawRoundedRect(track, 1.5, 1.5)
            text = self.text()
        p.setFont(styles.ui_font(8))
        p.setPen(QColor(c["text"]))
        p.drawText(r.adjusted(0, -1, 0, -1), Qt.AlignCenter, text)


# ----------------------------------------------------------------- seek bar
class WaveformSeekBar(QWidget):
    """Segmented waveform scrubber with a hover timestamp.

    Keeps the small part of the QSlider API the transport code relies on
    (setRange / setValue / value / maximum and the three slider signals)."""
    sliderPressed = Signal()
    sliderMoved = Signal(int)
    sliderReleased = Signal()
    sliderCanceled = Signal()         # the drag ended without a position to seek to

    BAR, GAP = 3.0, 2.0

    def __init__(self, tokens=styles.current, parent=None):
        super().__init__(parent)
        self._tokens = tokens
        self._min = self._max = self._value = 0
        self._peaks: np.ndarray | None = None
        self._bars: np.ndarray | None = None
        self._mask: QPixmap | None = None         # the bars in white; see _tinted()
        self._hover: float | None = None
        self._down = False
        self._grow = 1.0
        self._last_px = -1
        self.setMinimumSize(120, 40)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.setFixedHeight(44)
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.TabFocus)
        self.setCursor(Qt.ArrowCursor)        # a pointing hand once there is something to seek in
        self.setAccessibleName("Seek")
        self._anim = QVariantAnimation(self)
        self._anim.setDuration(420)
        self._anim.setStartValue(0.0)
        self._anim.setEndValue(1.0)
        self._anim.setEasingCurve(QEasingCurve.OutCubic)
        self._anim.valueChanged.connect(self._grow_step)
        styles.accents().changed.connect(self.update)

    # --- QSlider-like API
    def setRange(self, lo: int, hi: int) -> None:
        if (lo, hi) != (self._min, self._max):
            self._min, self._max = int(lo), max(int(lo), int(hi))
            self._value = max(self._min, min(self._max, self._value))
            self._last_px = -1
            playable = self._max > self._min
            self.setCursor(Qt.PointingHandCursor if playable else Qt.ArrowCursor)
            if not playable:
                self.cancel_drag()
            self.update()

    def minimum(self) -> int:
        return self._min

    def maximum(self) -> int:
        return self._max

    def value(self) -> int:
        return self._value

    def setValue(self, value: int) -> None:
        self._value = max(self._min, min(self._max, int(value)))
        px = int(self._fraction() * self.width() * self.devicePixelRatioF())
        if px != self._last_px:       # repaint only when the playhead really moves
            self._last_px = px
            self.update()

    def isSliderDown(self) -> bool:
        return self._down

    def cancel_drag(self) -> None:
        """Forget a drag in progress: the track changed or the widget disappeared."""
        if self._down:
            self._down = False
            self.sliderCanceled.emit()
            self.update()

    def _finish_drag(self, x: float, y: float) -> None:
        self._down = False
        self._hover = x if self.rect().contains(int(x), int(y)) else None
        self.sliderReleased.emit()
        self.update()

    # --- waveform
    def setPeaks(self, peaks: bytes | None) -> None:
        self._peaks = np.frombuffer(peaks, dtype=np.uint8).astype(np.float32) / 255.0 if peaks else None
        self._bars = None
        self._anim.stop()
        if self._peaks is not None and self.isVisible():
            self._grow = 0.0
            self._anim.start()
        else:
            self._grow = 1.0
            self.update()

    def _grow_step(self, value) -> None:
        self._grow = float(value)
        self.update()

    def _bar_heights(self) -> np.ndarray:
        n = max(8, int((self.width() + self.GAP) // (self.BAR + self.GAP)))
        if self._bars is None or len(self._bars) != n:
            self._mask = None
            if self._peaks is None or len(self._peaks) == 0:
                self._bars = np.full(n, 0.16, dtype=np.float32)
            else:
                src = np.linspace(0, len(self._peaks), n + 1)
                self._bars = np.array([self._peaks[int(a):max(int(a) + 1, int(b))].max()
                                       for a, b in zip(src[:-1], src[1:])], dtype=np.float32)
        return self._bars

    def _tinted(self, brush) -> QPixmap:
        """The bars filled with *brush*.

        Their shape is drawn once and only coloured here.  Filling some 300 rounded
        rectangles takes 25 ms on a wide window, and the playhead asks for it several
        times per second."""
        bars, dpr = self._bar_heights(), self.devicePixelRatioF()
        w, h = self.width(), self.height()
        if self._mask is None or self._mask.devicePixelRatio() != dpr:
            self._mask = QPixmap(math.ceil(w * dpr), math.ceil(h * dpr))
            self._mask.setDevicePixelRatio(dpr)
            self._mask.fill(Qt.transparent)
            half, pitch = h / 2 - 3, w / len(bars)
            width = min(self.BAR, pitch * 0.7)
            path = QPainterPath()
            for i, v in enumerate(bars):
                bh = max(1.5, float(v) * half)
                path.addRoundedRect(QRectF(i * pitch, h / 2 - bh, width, bh * 2), width / 2, width / 2)
            p = QPainter(self._mask)
            p.setRenderHint(QPainter.Antialiasing)
            p.fillPath(path, Qt.white)
            p.end()
        out = QPixmap(self._mask)
        p = QPainter(out)
        p.setCompositionMode(QPainter.CompositionMode_SourceIn)
        p.fillRect(QRectF(0, 0, w, h), brush)
        p.end()
        return out

    def _fraction(self) -> float:
        span = self._max - self._min
        return (self._value - self._min) / span if span > 0 else 0.0

    def _value_at(self, x: float) -> int:
        return int(self._min + max(0.0, min(1.0, x / max(1, self.width()))) * (self._max - self._min))

    # --- events
    def resizeEvent(self, event) -> None:
        self._bars = None
        super().resizeEvent(event)

    def mousePressEvent(self, event) -> None:
        if event.button() != Qt.LeftButton or self._max <= self._min:
            return
        self._down = True
        self.sliderPressed.emit()
        self._drag_to(event.position().x())

    def mouseMoveEvent(self, event) -> None:
        pos = event.position()
        if self._down and not event.buttons() & Qt.LeftButton:
            # the release went to another window (Alt+Tab, a dialog, the lock screen)
            self._finish_drag(pos.x(), pos.y())
            return
        self._hover = pos.x()
        if self._down:
            self._drag_to(self._hover)
        self.update()

    def mouseReleaseEvent(self, event) -> None:
        if self._down and event.button() == Qt.LeftButton:
            self._finish_drag(event.position().x(), event.position().y())

    def _drag_to(self, x: float) -> None:
        self.setValue(self._value_at(x))
        self.sliderMoved.emit(self._value)

    def leaveEvent(self, event) -> None:
        self._hover = None
        self.update()
        super().leaveEvent(event)

    def hideEvent(self, event) -> None:
        self._hover = None
        self.cancel_drag()
        super().hideEvent(event)

    def keyPressEvent(self, event) -> None:
        step = {Qt.Key_Left: -5000, Qt.Key_Right: 5000}.get(event.key())
        if step is None or self._max <= self._min or event.modifiers() & Qt.ControlModifier:
            super().keyPressEvent(event)
            return
        self.sliderPressed.emit()
        self.setValue(self._value + step)
        self.sliderMoved.emit(self._value)
        self.sliderReleased.emit()

    def paintEvent(self, event) -> None:
        c = self._tokens()
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        w, h = float(self.width()), float(self.height())
        playable = self._max > self._min
        head = self._fraction() * w

        def bars(brush, left: float = 0.0, right: float = w) -> None:
            p.save()
            p.setClipRect(QRectF(left, 0, right - left, h))
            if self._grow < 1.0:               # new waveforms rise from the centre line
                p.setRenderHint(QPainter.SmoothPixmapTransform)
                p.translate(0, h / 2 * (1.0 - self._grow))
                p.scale(1.0, max(0.02, self._grow))
            p.drawPixmap(0, 0, self._tinted(brush))
            p.restore()

        p.setPen(Qt.NoPen)
        bars(styles.rgba(c["dim"], 0.42 if playable else 0.22))
        if playable:
            if self._hover is not None:
                bars(styles.rgba(c["accent"], 0.50), *sorted((head, max(0.0, min(w, self._hover)))))
            grad = QLinearGradient(0, 0, max(1.0, head), 0)
            grad.setColorAt(0.0, QColor(c["accent"]))
            grad.setColorAt(1.0, QColor(c["accent2"]))
            bars(grad, 0.0, head)
            p.setBrush(QColor(c["text"]))
            p.drawRoundedRect(QRectF(max(0.0, min(w - 2, head - 1)), 2, 2, h - 4), 1, 1)
            if self._hover is not None:
                self._paint_bubble(p, c, w, h)
        if self.hasFocus():
            p.setPen(QPen(QColor(c["dim"]), 1))
            p.setBrush(Qt.NoBrush)
            p.drawRoundedRect(QRectF(0.5, 0.5, w - 1, h - 1), 6, 6)

    def _paint_bubble(self, p: QPainter, c: dict, w: float, h: float) -> None:
        x = max(0.0, min(w, self._hover))
        text = styles.fmt_time(self._value_at(x) / 1000.0)
        p.setFont(styles.ui_font(9, 600))
        tw = QFontMetricsF(p.font()).horizontalAdvance(text) + 16
        left = x + 8 if x + 8 + tw <= w else x - 8 - tw
        box = QRectF(round(left) + 0.5, round(h / 2) - 11.5, round(tw), 22)
        p.setPen(QPen(styles.rgba(c["text"], 0.8), 1))
        p.drawLine(QPointF(int(x) + 0.5, 2), QPointF(int(x) + 0.5, h - 2))
        p.setPen(QPen(QColor(c["border"]), 1))
        p.setBrush(QColor(c["raised"]))
        p.drawRoundedRect(box, 6, 6)
        p.setPen(QColor(c["text"]))
        p.drawText(box, Qt.AlignCenter, text)


# --------------------------------------------------------------- visualizer
VIS_MODES = [("bars", "Frequency Bars"), ("scope", "Oscilloscope Wave"),
             ("pulse", "Minimal Pulse"), ("off", "Off")]
VIS_ICONS = {"bars": "bars", "scope": "scope", "pulse": "pulse", "off": "off"}


class Visualizer(QWidget):
    """60 fps analyzer.  The timer only runs while set_active(True) is in force
    (playing and the host window on screen) plus a short decay afterwards."""
    modeRequested = Signal()

    def __init__(self, engine, bands: int = 44, tokens=styles.current, parent=None):
        super().__init__(parent)
        self.engine = engine
        self.bands = bands
        self._tokens = tokens
        self.mode = "bars"
        self._active = False
        self._last = 0.0
        self._clear()
        self.setAccessibleName("Visualizer")
        self.setToolTip("Click to change the visualizer")
        self.timer = QTimer(self)
        self.timer.setTimerType(Qt.PreciseTimer)
        self.timer.setInterval(16)
        self.timer.timeout.connect(self._tick)
        styles.accents().changed.connect(self.update)

    def _clear(self) -> None:
        # plain lists until the music starts: the window opens without waiting for numpy
        self.levels = [0.0] * self.bands
        self.peaks = [0.0] * self.bands
        self._hold = [0.0] * self.bands
        self._wave = [0.0] * 160
        self._energy = 0.0

    def set_mode(self, mode: str) -> None:
        if mode not in VIS_ICONS:
            mode = "bars"
        self.mode = mode
        self._clear()
        self._sync()
        self.update()

    def set_active(self, active: bool) -> None:
        self._active = bool(active)
        self._sync()

    def _sync(self) -> None:
        if self._active and self.mode != "off" and self.isVisible():
            if not self.timer.isActive():
                self._last = time.perf_counter()
                self.timer.start()
        elif not self.isVisible() or self.mode == "off":
            self.timer.stop()
        # otherwise _tick keeps running until the levels have decayed

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._sync()

    def hideEvent(self, event) -> None:
        super().hideEvent(event)
        self.timer.stop()
        self._clear()

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.LeftButton:
            self.modeRequested.emit()

    # --- animation
    def _tick(self) -> None:
        now = time.perf_counter()
        dt = min(0.1, max(0.001, now - self._last))
        self._last = now
        if isinstance(self.levels, list):
            self.levels, self.peaks, self._hold, self._wave = (
                np.asarray(v, dtype=np.float32) for v in (self.levels, self.peaks, self._hold, self._wave))
        target = self.engine.spectrum(self.bands) if self._active else np.zeros(self.bands, np.float32)
        fall = math.exp(-dt * 9.0)
        self.levels = np.maximum(target, self.levels * fall + target * (1.0 - fall))
        rising = self.levels >= self.peaks
        self._hold = np.where(rising, 0.45, np.maximum(0.0, self._hold - dt))
        self.peaks = np.where(rising, self.levels,
                              np.where(self._hold > 0, self.peaks, np.maximum(0.0, self.peaks - dt * 0.9)))
        energy = float(target[: max(2, self.bands // 4)].mean()) if len(target) else 0.0
        k = 1.0 - math.exp(-dt * (22.0 if energy > self._energy else 6.0))
        self._energy += (energy - self._energy) * k
        if self.mode == "scope":
            self._wave = self._scope_points() if self._active else self._wave * fall
        self.update()
        if not self._active and self._energy < 0.004 and self.peaks.max() < 0.004 and \
                np.abs(self._wave).max() < 0.004:
            self._clear()
            self.timer.stop()
            self.update()

    def _scope_points(self) -> np.ndarray:
        """160 samples starting at a rising zero crossing, so the trace stands still."""
        x = self.engine.scope()
        span = 1200
        if len(x) < span * 2:
            return self._wave
        head = x[: len(x) - span]
        rising = np.flatnonzero((head[:-1] <= 0) & (head[1:] > 0))
        start = int(rising[-1]) if len(rising) else 0
        seg = x[start:start + span]
        pts = seg[: span - span % 160].reshape(160, -1).mean(axis=1)
        return np.clip(pts * 1.4, -1.0, 1.0).astype(np.float32)

    # --- painting
    def paintEvent(self, event) -> None:
        if self.mode == "off":
            return
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        {"bars": self._paint_bars, "scope": self._paint_scope,
         "pulse": self._paint_pulse}[self.mode](p, self._tokens())

    def _paint_bars(self, p: QPainter, c: dict) -> None:
        w, h = float(self.width()), float(self.height()) - 4
        if h < 6:
            return
        pitch = w / self.bands
        bw = max(1.5, pitch * 0.62)
        grad = QLinearGradient(0, h, 0, 0)
        grad.setColorAt(0.0, styles.rgba(c["accent"], 0.55))
        grad.setColorAt(0.55, QColor(c["accent"]))
        grad.setColorAt(1.0, QColor(c["accent2"]))
        path = QPainterPath()
        caps = QPainterPath()
        for i in range(self.bands):
            x = i * pitch + (pitch - bw) / 2
            bh = max(2.0, float(self.levels[i]) * (h - 4))
            path.addRoundedRect(QRectF(x, h - bh + 2, bw, bh), min(2.0, bw / 2), min(2.0, bw / 2))
            if self.peaks[i] > 0.01:
                cy = h - float(self.peaks[i]) * (h - 4) - 1.5
                caps.addRoundedRect(QRectF(x, max(0.0, cy), bw, 2), 1, 1)
        p.fillPath(path, grad)
        p.fillPath(caps, styles.rgba(c["text"], 0.85))

    def _paint_scope(self, p: QPainter, c: dict) -> None:
        w, h = float(self.width()), float(self.height())
        step = (w - 2) / (len(self._wave) - 1)
        line = QPolygonF([QPointF(1 + i * step, h / 2 - float(v) * (h / 2 - 4)) for i, v in enumerate(self._wave)])
        p.setBrush(Qt.NoBrush)
        p.setPen(QPen(styles.rgba(c["accent"], 0.22), 6, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        p.drawPolyline(line)
        p.setPen(QPen(QColor(c["accent2"]), 1.8, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        p.drawPolyline(line)

    def _paint_pulse(self, p: QPainter, c: dict) -> None:
        w, h = float(self.width()), float(self.height())
        center = QPointF(w / 2, h / 2)
        e = max(0.0, min(1.0, self._energy * 1.25))
        p.setPen(Qt.NoPen)
        for scale, alpha in ((1.0, 0.10), (0.72, 0.18), (0.46, 0.34)):
            rx = (w / 2 - 2) * scale * (0.16 + 0.84 * e)
            ry = (h / 2 - 2) * scale * (0.45 + 0.55 * e)
            p.setBrush(styles.rgba(c["accent"], alpha * (0.5 + 0.5 * e)))
            p.drawEllipse(center, rx, ry)
        core = 3.0 + 5.0 * e
        p.setBrush(QColor(c["accent2"]))
        p.drawRoundedRect(QRectF(center.x() - core * 3, center.y() - core / 2, core * 6, core),
                          core / 2, core / 2)


# ------------------------------------------------------------------- glow card
class GlowCard(QFrame):
    """Elevated card with a soft wash of the cover colours behind its content."""
    RADIUS = 10         # like QFrame#Card

    def __init__(self, parent=None):
        super().__init__(parent)
        self._cache: QPixmap | None = None
        styles.accents().changed.connect(self._invalidate)

    def _invalidate(self) -> None:
        self._cache = None
        self.update()

    def resizeEvent(self, event) -> None:
        self._cache = None
        super().resizeEvent(event)

    def paintEvent(self, event) -> None:
        if self._cache is None or self._cache.devicePixelRatio() != self.devicePixelRatioF():
            self._cache = self._render()
        QPainter(self).drawPixmap(0, 0, self._cache)

    def _render(self) -> QPixmap:
        c = styles.current()
        dpr = self.devicePixelRatioF()
        # round up: at 125 % or 150 % a truncated size would cut off the right and bottom edge
        pm = QPixmap(max(1, math.ceil(self.width() * dpr)), max(1, math.ceil(self.height() * dpr)))
        pm.setDevicePixelRatio(dpr)
        pm.fill(Qt.transparent)
        p = QPainter(pm)
        p.setRenderHint(QPainter.Antialiasing)
        r = QRectF(0.5, 0.5, self.width() - 1, self.height() - 1)
        path = QPainterPath()
        path.addRoundedRect(r, self.RADIUS, self.RADIUS)
        p.fillPath(path, QColor(c["panel"]))
        p.setClipPath(path)
        for cx, cy, radius, role, alpha in ((0.06, 0.25, 0.46, "glow1", 0.95),
                                            (0.80, 1.10, 0.40, "glow2", 0.70)):
            grad = QRadialGradient(QPointF(r.width() * cx, r.height() * cy), r.width() * radius)
            grad.setColorAt(0.0, styles.rgba(c[role], alpha))
            grad.setColorAt(0.5, styles.rgba(c[role], alpha * 0.40))
            grad.setColorAt(1.0, styles.rgba(c[role], 0.0))
            p.fillRect(r, grad)
        p.setClipping(False)
        edge = QLinearGradient(0, 0, 0, r.height())
        edge.setColorAt(0.0, QColor(c["spec_hi"]))
        edge.setColorAt(1.0, QColor(c["spec"]))
        p.setPen(QPen(edge, 1))
        p.setBrush(Qt.NoBrush)
        p.drawRoundedRect(r, self.RADIUS, self.RADIUS)
        p.end()
        return pm


class CoverArt(QWidget):
    """Rounded cover; emits clicked."""
    clicked = Signal()

    def __init__(self, side: int, radius: float = 12, parent=None):
        super().__init__(parent)
        self._side, self._radius = side, radius
        self._pm: QPixmap | None = None
        self._cache: QPixmap | None = None
        self.setFixedSize(side, side)
        self.setCursor(Qt.PointingHandCursor)
        styles.accents().themeChanged.connect(self._invalidate)

    def set_image(self, pm: QPixmap | None) -> None:
        self._pm = pm if pm is not None and not pm.isNull() else None
        self._invalidate()

    def _invalidate(self) -> None:
        self._cache = None
        self.update()

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == Qt.LeftButton and self.rect().contains(event.position().toPoint()):
            self.clicked.emit()

    def paintEvent(self, event) -> None:
        dpr = self.devicePixelRatioF()
        if self._cache is None or self._cache.devicePixelRatio() != dpr:
            src = self._pm or styles.placeholder_cover(self._side * 2)
            self._cache = rounded_pixmap(src, self._side, self._radius, dpr)
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.drawPixmap(0, 0, self._cache)
        p.setPen(QPen(QColor(styles.current()["spec_hi"]), 1))
        p.setBrush(Qt.NoBrush)
        p.drawRoundedRect(QRectF(0.5, 0.5, self._side - 1, self._side - 1), self._radius, self._radius)


# ------------------------------------------------------------------ welcome
class WelcomeCard(QWidget):
    """Empty-library onboarding: drop a folder or click to choose one."""
    browseRequested = Signal()
    addFilesRequested = Signal()
    pathsDropped = Signal(list)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAcceptDrops(True)
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setAccessibleName("Drop a music folder here or click to scan")
        self._hot = False
        self._note = ""
        self._progress: tuple[int, int] | None = None
        styles.accents().changed.connect(self.update)

    def set_progress(self, done: int, total: int) -> None:
        self._progress = (done, total)
        self._note = ""
        self.update()

    def set_note(self, text: str) -> None:
        self._progress = None
        self._note = text
        self.update()

    def _zone(self) -> QRectF:
        w, h = min(620.0, self.width() - 48.0), min(380.0, self.height() - 48.0)
        return QRectF(round((self.width() - w) / 2), round((self.height() - h) / 2), max(1.0, w), max(1.0, h))

    def _files_link(self) -> QRectF:
        z = self._zone()
        return QRectF(z.center().x() - 120, z.bottom() - 46, 240, 30)

    def mouseMoveEvent(self, event) -> None:
        hit = self._progress is None and self._zone().contains(event.position())
        self.setCursor(Qt.PointingHandCursor if hit else Qt.ArrowCursor)

    def mouseReleaseEvent(self, event) -> None:
        if event.button() != Qt.LeftButton or self._progress is not None:
            return
        pos = event.position()
        if self._files_link().contains(pos):
            self.addFilesRequested.emit()
        elif self._zone().contains(pos):
            self.browseRequested.emit()

    def keyPressEvent(self, event) -> None:
        if event.key() in (Qt.Key_Return, Qt.Key_Enter) and self._progress is None:
            self.browseRequested.emit()
            return
        super().keyPressEvent(event)

    def set_hot(self, hot: bool) -> None:
        """Highlight the card while music is dragged over it (or over the window)."""
        if hot != self._hot:
            self._hot = hot
            self.update()

    def dragEnterEvent(self, event) -> None:
        if is_droppable(event.mimeData(), streams=False):
            self.set_hot(True)
            accept_copy(event)
        else:
            event.ignore()

    def dragMoveEvent(self, event) -> None:
        accept_copy(event)        # only arrives after an accepted dragEnterEvent

    def dragLeaveEvent(self, event) -> None:
        self.set_hot(False)

    def hideEvent(self, event) -> None:
        self.set_hot(False)
        super().hideEvent(event)

    def dropEvent(self, event) -> None:
        self.set_hot(False)
        paths = dropped_paths(event.mimeData(), streams=False)
        accept_copy(event)
        if paths:
            self.pathsDropped.emit(paths)

    def paintEvent(self, event) -> None:
        c = styles.current()
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        z = self._zone()
        glow = QRadialGradient(z.center(), z.width() * 0.62)
        glow.setColorAt(0.0, styles.rgba(c["glow1"], 0.55))
        glow.setColorAt(1.0, styles.rgba(c["glow1"], 0.0))
        p.fillRect(self.rect(), glow)
        p.setBrush(QColor(c["raised"] if self._hot else c["panel"]))
        pen = QPen(QColor(c["accent"]) if self._hot or self.hasFocus() else QColor(c["border"]), 1.6)
        pen.setDashPattern([5, 4])
        p.setPen(pen)
        p.drawRoundedRect(z, 18, 18)
        cx = z.center().x()
        p.setPen(Qt.NoPen)
        p.setBrush(styles.rgba(c["accent"], 0.14))
        p.drawEllipse(QPointF(cx, z.top() + z.height() * 0.28), 44, 44)
        styles.draw_icon(p, "folder", QRectF(cx - 25, z.top() + z.height() * 0.28 - 25, 50, 50), c["accent"])
        p.setPen(QColor(c["text"]))
        p.setFont(styles.ui_font(17, 600))
        y = z.top() + z.height() * 0.46
        p.drawText(QRectF(z.left() + 16, y, z.width() - 32, 36), Qt.AlignCenter,
                   "Scanning your music…" if self._progress else
                   "Drop to add your music" if self._hot else "Drop a music folder here")
        p.setPen(QColor(c["dim"]))
        p.setFont(styles.ui_font(10.5))
        if self._progress:
            done, total = self._progress
            sub = f"{done:,} of {total:,} files" if total else "Looking for audio files…"
        else:
            sub = self._note or "or click to choose a folder to scan"
            # long folder paths in the note: keep what fits into two lines
            sub = "\n".join(p.fontMetrics().elidedText(line, Qt.ElideMiddle, int(z.width() - 48))
                            for line in sub.split("\n"))
        p.drawText(QRectF(z.left() + 24, y + 38, z.width() - 48, 44),
                   int(Qt.AlignHCenter | Qt.AlignTop | Qt.TextWordWrap), sub)
        if self._progress:
            done, total = self._progress
            track = QRectF(cx - 150, y + 84, 300, 5)
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(c["border"]))
            p.drawRoundedRect(track, 2.5, 2.5)
            p.setBrush(QColor(c["accent"]))
            track.setWidth(300 * (done / total if total else 0.0))
            p.drawRoundedRect(track, 2.5, 2.5)
        else:
            f = styles.ui_font(9.5)
            f.setUnderline(True)
            p.setFont(f)
            p.drawText(self._files_link(), Qt.AlignCenter, "Add individual files instead")
