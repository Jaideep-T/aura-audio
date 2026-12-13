"""Insights: listening statistics dashboard.

All numbers come from Database.insights(), which runs in a worker thread.
Charts follow one rule set: magnitude bars use the single accent hue, the format
share uses fixed categorical colours per format, text always wears text colours.
"""
from __future__ import annotations

import math
import time

from PySide6.QtCore import QEvent, QPointF, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QFontMetricsF, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import (QFrame, QGridLayout, QHBoxLayout, QLabel, QPushButton, QScrollArea,
                               QSizePolicy, QToolTip, QVBoxLayout, QWidget)

import styles
from color_engine import text_on
from database import Database
from lyrics_and_meta import run_async
from ui_widgets import ElidedLabel

# Fixed slot per format: the colour follows the format, never its rank.
# Validated categorical order (adjacent pairs stay distinct for CVD readers).
FORMAT_COLORS = {"FLAC": ("#257de0", "#338ced"), "MP3": ("#e0591a", "#e76624"),
                 "AAC": ("#00957a", "#00a888"), "ALAC": ("#b87a00", "#d28e05"),
                 "Opus": ("#e0508c", "#e24d8b"), "WAV": ("#008a17", "#0aac23"),
                 "OGG Vorbis": ("#6a4ce2", "#9887ef")}
OTHER_COLOR = ("#808898", "#7d8798")
FORMAT_ORDER = list(FORMAT_COLORS)


def fmt_hours(seconds: float) -> str:
    """Compact listening time: 42 min, 3.4 h, 1,204 h."""
    seconds = max(0.0, float(seconds or 0))
    if seconds < 3600:
        return f"{int(seconds // 60)} min"
    hours = seconds / 3600
    return f"{hours:,.1f} h" if hours < 100 else f"{hours:,.0f} h"


def bar_path(r: QRectF, radius: float, vertical: bool) -> QPainterPath:
    """Bar that is square at the baseline and rounded at the data end, as one
    outline (two overlapping shapes would show a seam when anti-aliased)."""
    d = 2 * min(radius, r.width() / 2, r.height() / 2)
    path = QPainterPath()
    if vertical:
        path.moveTo(r.bottomLeft())
        path.arcTo(QRectF(r.left(), r.top(), d, d), 180, -90)
        path.arcTo(QRectF(r.right() - d, r.top(), d, d), 90, -90)
        path.lineTo(r.bottomRight())
    else:
        path.moveTo(r.topLeft())
        path.arcTo(QRectF(r.right() - d, r.top(), d, d), 90, -90)
        path.arcTo(QRectF(r.right() - d, r.bottom() - d, d, d), 0, -90)
        path.lineTo(r.bottomLeft())
    path.closeSubpath()
    return path


def plural(n: int, word: str) -> str:
    return f"{n:,} {word}" + ("" if n == 1 else "s")


class StatTile(QFrame):
    def __init__(self, label: str, parent=None):
        super().__init__(parent)
        self.setObjectName("Card")
        v = QVBoxLayout(self)
        v.setContentsMargins(18, 14, 18, 14)
        v.setSpacing(2)
        self.label = ElidedLabel(label)
        self.label.setObjectName("Dim")
        self.value = QLabel("–")
        self.value.setObjectName("HeroTitle")
        self.note = ElidedLabel("")
        self.note.setObjectName("Dim")
        for w in (self.label, self.value, self.note):
            v.addWidget(w)

    def set(self, value: str, note: str = "") -> None:
        self.value.setText(value)
        self.note.setText(note)


class BarList(QWidget):
    """Ranked horizontal bars in one hue; one number at the end of each bar."""
    activated = Signal(str)
    ROW = 44

    def __init__(self, parent=None):
        super().__init__(parent)
        self.rows: list[dict] = []     # title, sub, value, text, tip, key
        self._hover = -1
        self.setMouseTracking(True)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        styles.accents().changed.connect(self.update)

    def set_rows(self, rows: list[dict]) -> None:
        self.rows = rows
        self._hover = -1
        self.setFixedHeight(max(1, len(rows)) * self.ROW)
        self.updateGeometry()
        self.update()

    def sizeHint(self) -> QSize:
        return QSize(280, max(1, len(self.rows)) * self.ROW)

    def _row_at(self, y: float) -> int:
        i = int(y // self.ROW)
        return i if 0 <= i < len(self.rows) else -1

    def mouseMoveEvent(self, event) -> None:
        i = self._row_at(event.position().y())
        if i != self._hover:
            self._hover = i
            self.setCursor(Qt.PointingHandCursor if i >= 0 else Qt.ArrowCursor)
            self.update()
        if i >= 0:
            QToolTip.showText(event.globalPosition().toPoint(), styles.plain_tip(self.rows[i]["tip"]), self)
        else:
            QToolTip.hideText()

    def leaveEvent(self, event) -> None:
        self._hover = -1
        self.update()

    def mouseReleaseEvent(self, event) -> None:
        i = self._row_at(event.position().y())
        if event.button() == Qt.LeftButton and i >= 0:
            self.activated.emit(self.rows[i]["key"])

    def paintEvent(self, event) -> None:
        c = styles.current()
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        if not self.rows:
            p.setPen(QColor(c["dim"]))
            p.drawText(self.rect(), Qt.AlignCenter, "Nothing here yet")
            return
        top = max(r["value"] for r in self.rows) or 1
        name_font, value_font = styles.ui_font(9.5, 600), styles.ui_font(9.5)
        value_w = max(QFontMetricsF(value_font).horizontalAdvance(r["text"]) for r in self.rows) + 10
        for i, r in enumerate(self.rows):
            y = i * self.ROW
            if i == self._hover:
                p.setPen(Qt.NoPen)
                p.setBrush(QColor(c["hover"]))
                p.drawRoundedRect(QRectF(0, y + 1, self.width(), self.ROW - 2), 8, 8)
            p.setFont(name_font)
            fm = QFontMetricsF(name_font)
            width = self.width() - 16
            title = fm.elidedText(styles.one_line(r["title"]), Qt.ElideRight, width)
            p.setPen(QColor(c["text"]))
            p.drawText(QRectF(8, y + 4, width, 18), int(Qt.AlignLeft | Qt.AlignVCenter), title)
            used = fm.horizontalAdvance(title) + 8
            if r["sub"] and width - used > 40:
                p.setFont(value_font)
                p.setPen(QColor(c["dim"]))
                p.drawText(QRectF(8 + used, y + 4, width - used, 18), int(Qt.AlignLeft | Qt.AlignVCenter),
                           QFontMetricsF(value_font).elidedText(styles.one_line(r["sub"]), Qt.ElideRight,
                                                                width - used))
            bar_max = max(10.0, self.width() - 16 - value_w)
            bw = max(3.0, bar_max * r["value"] / top)
            p.fillPath(bar_path(QRectF(8, y + 27, bw, 8), 4, False), QColor(c["accent"]))
            p.setFont(value_font)
            p.setPen(QColor(c["text"]))
            p.drawText(QRectF(8 + bw + 8, y + 21, value_w, 20), int(Qt.AlignLeft | Qt.AlignVCenter), r["text"])


class DayColumns(QWidget):
    """Minutes listened per day, last 30 days."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.days: list[tuple[str, float]] = []
        self._hover = -1
        self.setFixedHeight(170)
        self.setMouseTracking(True)
        styles.accents().changed.connect(self.update)

    def set_days(self, days: list[tuple[str, float]]) -> None:
        self.days = days
        self.update()

    def _plot(self) -> QRectF:
        return QRectF(44, 12, max(10.0, self.width() - 52), self.height() - 40)

    def mouseMoveEvent(self, event) -> None:
        r = self._plot()
        # floor, not int(): int() rounds towards zero and would put the axis labels on day 0
        i = math.floor((event.position().x() - r.left()) / (r.width() / len(self.days))) if self.days else -1
        i = i if 0 <= i < len(self.days) else -1
        if i != self._hover:
            self._hover = i
            self.update()
        if i >= 0:
            day, secs = self.days[i]
            QToolTip.showText(event.globalPosition().toPoint(), f"{day}: {fmt_hours(secs)}", self)
        else:
            QToolTip.hideText()

    def leaveEvent(self, event) -> None:
        self._hover = -1
        self.update()

    def paintEvent(self, event) -> None:
        c = styles.current()
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        r = self._plot()
        p.setFont(styles.ui_font(8.5))
        peak = max((s for _, s in self.days), default=0.0) / 60.0
        step = next((s for s in (5, 10, 15, 30, 60, 120, 240, 480, 720) if peak <= s * 2), 1440)
        for k in range(3):
            y = r.bottom() - r.height() * k / 2
            p.setPen(QPen(QColor(c["border"]), 1))
            p.drawLine(QPointF(r.left(), y), QPointF(r.right(), y))
            mins = step * k
            p.setPen(QColor(c["dim"]))
            p.drawText(QRectF(0, y - 9, 38, 18), int(Qt.AlignRight | Qt.AlignVCenter),
                       f"{mins // 60}h" if mins >= 60 and mins % 60 == 0 else f"{mins}m")
        if not self.days:
            return
        pitch = r.width() / len(self.days)
        bw = min(24.0, max(2.0, pitch - 2))
        for i, (day, secs) in enumerate(self.days):
            x = r.left() + i * pitch + (pitch - bw) / 2
            if secs > 0:
                bh = min(r.height(), max(2.0, r.height() * (secs / 60.0) / (step * 2)))
                p.fillPath(bar_path(QRectF(x, r.bottom() - bh, bw, bh), 4, True),
                           QColor(c["accent2"] if i == self._hover else c["accent"]))
            if (len(self.days) - 1 - i) % 7 == 0:
                p.setPen(QColor(c["dim"]))
                last = i == len(self.days) - 1
                p.drawText(QRectF(x + bw / 2 - 34, r.bottom() + 6, 68 - (26 if last else 0), 18),
                           int((Qt.AlignRight if last else Qt.AlignHCenter) | Qt.AlignVCenter), day)


class FormatBar(QWidget):
    """Share of the library per format: one segmented bar plus a legend."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.parts: list[tuple[str, int, str]] = []     # name, count, colour
        self._boxes: list[QRectF] = []
        self.setMouseTracking(True)
        self.setMinimumHeight(64)
        styles.accents().themeChanged.connect(self._recolor)
        self._counts: dict[str, int] = {}

    def set_counts(self, counts: dict[str, int]) -> None:
        self._counts = counts
        self._recolor()

    def _recolor(self) -> None:
        dark = 1 if styles.current()["dark"] else 0
        other = sum(n for f, n in self._counts.items() if f not in FORMAT_COLORS)
        self.parts = [(f, self._counts[f], FORMAT_COLORS[f][dark]) for f in FORMAT_ORDER if self._counts.get(f)]
        if other:
            self.parts.append(("Other", other, OTHER_COLOR[dark]))
        rows = (len(self.parts) + 1) // 2
        self.setFixedHeight(46 + max(1, rows) * 24)
        self.update()

    def mouseMoveEvent(self, event) -> None:
        total = sum(n for _, n, _ in self.parts) or 1
        for box, (name, n, _) in zip(self._boxes, self.parts):
            if box.contains(event.position()):
                QToolTip.showText(event.globalPosition().toPoint(),
                                  f"{name}: {plural(n, 'track')} ({100 * n / total:.1f}%)", self)
                return
        QToolTip.hideText()

    def paintEvent(self, event) -> None:
        c = styles.current()
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        total = sum(n for _, n, _ in self.parts)
        self._boxes = []
        if not total:
            p.setPen(QColor(c["dim"]))
            p.drawText(self.rect(), Qt.AlignCenter, "No tracks in the library")
            return
        usable = self.width() - 2.0 * (len(self.parts) - 1)
        x = 0.0
        p.setFont(styles.ui_font(9, 600))
        for name, n, color in self.parts:
            w = max(3.0, usable * n / total)
            box = QRectF(x, 2, w, 28)
            self._boxes.append(box)
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(color))
            p.drawRoundedRect(box, 4, 4)
            label = f"{100 * n / total:.0f}%"
            if QFontMetricsF(p.font()).horizontalAdvance(label) + 16 <= w:
                p.setPen(QColor(text_on(color)))
                p.drawText(box.adjusted(8, 0, 0, 0), int(Qt.AlignLeft | Qt.AlignVCenter), label)
            x += w + 2
        col = self.width() / 2
        p.setFont(styles.ui_font(9.5))
        for i, (name, n, color) in enumerate(self.parts):
            lx, ly = (i % 2) * col, 42 + (i // 2) * 24
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(color))
            p.drawRoundedRect(QRectF(lx, ly + 5, 10, 10), 3, 3)
            p.setPen(QColor(c["text"]))
            p.drawText(QRectF(lx + 18, ly, col - 20, 20), int(Qt.AlignLeft | Qt.AlignVCenter),
                       f"{name}  ·  {plural(n, 'track')}")


class InsightsPage(QWidget):
    """Dashboard page in the main area."""
    artistActivated = Signal(str)
    albumActivated = Signal(str)
    trackActivated = Signal(str)

    def __init__(self, db: Database, parent=None):
        super().__init__(parent)
        self.db = db
        self._token = 0
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        outer.addWidget(scroll)
        body = QWidget()
        scroll.setWidget(body)
        root = QVBoxLayout(body)
        root.setContentsMargins(4, 4, 10, 10)
        root.setSpacing(12)

        head = QHBoxLayout()
        title = QLabel("Insights")
        title.setObjectName("HeroTitle")
        self.range_note = ElidedLabel("")
        self.range_note.setObjectName("Dim")
        refresh = QPushButton("Refresh")
        refresh.setObjectName("Chip")
        refresh.clicked.connect(self.refresh)
        head.addWidget(title)
        head.addSpacing(10)
        head.addWidget(self.range_note, 1, Qt.AlignVCenter)
        head.addWidget(refresh)
        root.addLayout(head)

        tiles = QHBoxLayout()
        tiles.setSpacing(12)
        self.t_hours = StatTile("Total listening")
        self.t_plays = StatTile("Plays")
        self.t_library = StatTile("Library")
        self.t_lossless = StatTile("Lossless share")
        for t in (self.t_hours, self.t_plays, self.t_library, self.t_lossless):
            tiles.addWidget(t, 1)
        root.addLayout(tiles)

        grid = QGridLayout()
        grid.setSpacing(12)
        grid.setColumnStretch(0, 1)
        grid.setColumnStretch(1, 1)
        self.days = DayColumns()
        self.formats = FormatBar()
        self.artists, self.albums, self.tracks = BarList(), BarList(), BarList()
        grid.addWidget(self._card("Listening time, last 30 days", self.days), 0, 0)
        grid.addWidget(self._card("Library by format", self.formats), 0, 1)
        grid.addWidget(self._card("Top artists by listening time", self.artists), 1, 0)
        grid.addWidget(self._card("Top albums by listening time", self.albums), 1, 1)
        grid.addWidget(self._card("Most-played tracks", self.tracks), 2, 0, 1, 2)
        root.addLayout(grid)
        root.addStretch(1)
        self.artists.activated.connect(self.artistActivated)
        self.albums.activated.connect(self.albumActivated)
        self.tracks.activated.connect(self.trackActivated)

    @staticmethod
    def _card(title: str, widget: QWidget) -> QFrame:
        card = QFrame()
        card.setObjectName("Card")
        v = QVBoxLayout(card)
        v.setContentsMargins(16, 12, 16, 14)
        v.setSpacing(8)
        lbl = QLabel(title)
        lbl.setObjectName("SectionTitle")
        v.addWidget(lbl)
        v.addWidget(widget)
        v.addStretch(1)
        return card

    def showEvent(self, event: QEvent) -> None:
        super().showEvent(event)
        self.refresh()

    def refresh(self) -> None:
        self._token += 1
        token = self._token

        def done(data: dict) -> None:
            if token == self._token:
                self.set_data(data)

        run_async(self.db.insights, local=True, on_done=done,
                  on_error=lambda e: self.range_note.setText(f"Could not load statistics: {e}"))

    def set_data(self, d: dict) -> None:
        since = d["since"]
        if since:
            self.range_note.setText("Listening history since " + time.strftime("%d %b %Y", time.localtime(since)))
        else:
            self.range_note.setText("Listening history starts with the next track you play")
        self.t_hours.set(fmt_hours(d["seconds"]), f"{fmt_hours(d['week_seconds'])} in the last 7 days")
        self.t_plays.set(f"{d['plays']:,}", f"{plural(d['distinct'], 'different track')}")
        self.t_library.set(f"{d['tracks']:,}", f"{fmt_hours(d['library_seconds'])} of music")
        share = 100 * d["lossless"] / d["tracks"] if d["tracks"] else 0
        self.t_lossless.set(f"{share:.0f}%", plural(d["lossless"], "track"))
        self.days.set_days(d["days"])
        self.formats.set_counts(d["formats"])
        self.artists.set_rows([{
            "title": a["name"], "sub": "", "value": a["seconds"], "text": fmt_hours(a["seconds"]),
            "tip": f"{a['name']}: {fmt_hours(a['seconds'])}, {plural(a['plays'], 'play')}", "key": a["name"],
        } for a in d["artists"]])
        self.albums.set_rows([{
            "title": a["name"], "sub": a["artist"], "value": a["seconds"], "text": fmt_hours(a["seconds"]),
            "tip": f"{a['name']} by {a['artist']}: {fmt_hours(a['seconds'])}, {plural(a['plays'], 'play')}",
            "key": a["name"],
        } for a in d["albums"]])
        self.tracks.set_rows([{
            "title": t["title"], "sub": t["artist"], "value": t["playcount"], "text": f"{t['playcount']:,}",
            "tip": f"{t['title']} by {t['artist'] or 'unknown artist'}: {plural(t['playcount'], 'play')}",
            "key": t["path"],
        } for t in d["top_tracks"]])
