"""Main window chrome: top bar, Now Playing header and the auto-mix chips.

These widgets only lay out controls and emit signals; all playback logic stays
in MainWindow.
"""
from __future__ import annotations

from PySide6.QtCore import QEvent, QPointF, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QFont, QFontMetricsF, QPainter, QPen
from PySide6.QtWidgets import (QAbstractButton, QFrame, QHBoxLayout, QLabel, QLineEdit, QMenuBar, QPushButton,
                               QSizePolicy, QSpacerItem, QVBoxLayout, QWidget)

import automix
import styles
from brand import APP_NAME
from icon_generator import CYAN
from shortcuts import manager
from ui_widgets import (AccentSlider, CoverArt, ElidedLabel, GlowCard, IconButton, PlayButton,
                        ThemeSwitcher, Visualizer, WaveformSeekBar, fix_time_width, volume_db)


class Logo(QAbstractButton):
    """The wordmark, painted directly so that it is sharp at every display scale: AURA bold
    and white, AUDIO in electric cyan.  No emblem: the icon is in the title bar already.  It
    is always whole; on narrow windows the command pill gives up the room.  A click opens the
    About dialog."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._bold, self._light = styles.ui_font(13, 800), styles.ui_font(13, 500)
        for font in (self._bold, self._light):
            font.setLetterSpacing(QFont.AbsoluteSpacing, 1.8)
        self._parts = APP_NAME.split(" ", 1)
        self._split = QFontMetricsF(self._bold).horizontalAdvance(self._parts[0] + " ")
        self.setFixedSize(round(self._split + QFontMetricsF(self._light).horizontalAdvance(self._parts[1])), 32)
        self.setToolTip(f"About {APP_NAME}")
        self.setAccessibleName(f"About {APP_NAME}")
        self.setCursor(Qt.PointingHandCursor)
        self.setFocusPolicy(Qt.NoFocus)

    def paintEvent(self, event) -> None:
        c = styles.current()
        p = QPainter(self)
        p.setRenderHint(QPainter.TextAntialiasing)
        line = round((self.height() + QFontMetricsF(self._bold).capHeight()) / 2)      # capitals on the centre line
        p.setFont(self._bold)
        p.setPen(QColor("#ffffff" if c["dark"] else c["text"]))
        p.drawText(QPointF(0, line), self._parts[0])
        p.setFont(self._light)
        p.setPen(QColor(CYAN if c["dark"] else c["theme_accent"]))
        p.drawText(QPointF(self._split, line), self._parts[1])


class SearchPill(QPushButton):
    """Opens the command palette; shows the shortcut as a key cap."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("SearchPill")
        self.setAccessibleName("Search or run a command")
        self.setCursor(Qt.PointingHandCursor)
        self.setFixedHeight(32)
        self.setFocusPolicy(Qt.NoFocus)
        manager().describe(self, "Command palette", "palette")
        manager().changed.connect(self.update)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self.setText("Search or run a command…" if self.width() >= 260 else "Search…")

    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        key = manager().text("palette").split(" or ")[0]
        if not key:
            return
        c = styles.current()
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setFont(styles.ui_font(8))
        width = p.fontMetrics().horizontalAdvance(key) + 14
        box = QRectF(self.width() - width - 9, 7.5, width, self.height() - 15)
        if box.left() < 14 + self.fontMetrics().horizontalAdvance(self.text()) + 8:
            return                              # a narrow window: the text alone, the key cap would cover it
        p.setPen(QPen(QColor(c["border"]), 1))
        p.setBrush(QColor(c["raised"]))
        p.drawRoundedRect(box, 5, 5)
        p.setPen(QColor(c["dim"]))
        p.drawText(box, Qt.AlignCenter, key)


class TopBar(QFrame):
    """Logo, menus, command-palette pill and the one-click view controls: one row with one
    centre line, 8 pixels between its parts, and the pill in the middle of the window."""
    searchRequested = Signal()
    SIDE, GAP, PILL_MIN, PILL_MAX = 14, 8, 130, 440

    def __init__(self, menu_bar: QMenuBar, parent=None):
        super().__init__(parent)
        self.setObjectName("TopBar")
        h = QHBoxLayout(self)
        h.setContentsMargins(self.SIDE, self.GAP, self.SIDE, self.GAP)
        h.setSpacing(self.GAP)
        self.logo = Logo()
        self.menu_bar = menu_bar
        menu_bar.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        h.addWidget(self.logo, 0, Qt.AlignVCenter)
        h.addWidget(menu_bar, 0, Qt.AlignVCenter)
        h.addSpacerItem(QSpacerItem(self.PILL_MIN, 0, QSizePolicy.Expanding, QSizePolicy.Minimum))
        self.search = SearchPill(self)          # placed by _place(): a layout centres it between its
        self.themes = ThemeSwitcher()           # neighbours, which are not equally wide
        self.b_eq = IconButton("eq", "Studio Pro equalizer", checkable=True)
        self.b_visual = IconButton("bars", "Visualizer style")
        self.b_mini = IconButton("mini", "Mini-player")
        self.b_stage = IconButton("stage", "Stage mode")
        for w in (self.themes, self.b_eq, self.b_visual, self.b_mini, self.b_stage):
            h.addWidget(w, 0, Qt.AlignVCenter)
        for b, action in ((self.b_eq, "equalizer"), (self.b_visual, "visualizer"), (self.b_mini, "mini"),
                          (self.b_stage, "stage")):
            manager().describe(b, b.accessibleName(), action)
        self.search.clicked.connect(self.searchRequested)

    def _place(self) -> None:
        left, right = self.menu_bar.geometry().right() + 1 + self.GAP, self.themes.x() - self.GAP
        middle = self.width() / 2
        half = min(self.PILL_MAX / 2, middle - left, right - middle)
        if 2 * half < self.PILL_MIN:            # a narrow window: what is free between the two sides
            middle, half = (left + right) / 2, min(self.PILL_MAX, right - left) / 2
        self.search.setGeometry(round(middle - half), (self.height() - self.search.height()) // 2,
                                round(2 * half), self.search.height())

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self.layout().activate()
        self._place()

    def event(self, event) -> bool:
        done = super().event(event)
        if event.type() == QEvent.LayoutRequest:
            self._place()
        return done


class NowPlayingHeader(GlowCard):
    """Cover, title, visualizer and transport on the ambient glow card."""

    def __init__(self, engine, parent=None):
        super().__init__(parent)
        self.setFixedHeight(140)
        outer = QHBoxLayout(self)
        outer.setContentsMargins(16, 14, 18, 12)
        outer.setSpacing(16)
        self.np_cover = CoverArt(112, 12)
        manager().describe(self.np_cover, "Open stage mode", "stage")
        outer.addWidget(self.np_cover, 0, Qt.AlignVCenter)
        col = QVBoxLayout()
        col.setSpacing(4)
        outer.addLayout(col, 1)

        # --- title row
        top = QHBoxLayout()
        top.setSpacing(16)
        info = QVBoxLayout()
        info.setSpacing(2)
        self.np_title = ElidedLabel(APP_NAME)
        self.np_title.setObjectName("HeroTitle")
        self.np_artist = ElidedLabel("Nothing playing")
        self.np_artist.setObjectName("NowArtist")
        self.np_badge = QLabel("")
        self.np_badge.setObjectName("SpecBadge")
        self.np_badge.setVisible(False)
        info.addWidget(self.np_title)
        sub = QHBoxLayout()
        sub.setSpacing(10)
        sub.addWidget(self.np_badge)
        sub.addWidget(self.np_artist, 1)
        info.addLayout(sub)
        info.addStretch(1)
        top.addLayout(info, 1)
        self.visualizer = Visualizer(engine, bands=44)
        self.visualizer.setFixedSize(300, 56)
        self.visualizer.setCursor(Qt.PointingHandCursor)
        top.addWidget(self.visualizer, 0, Qt.AlignTop)
        col.addLayout(top, 1)

        # --- transport row
        row = QHBoxLayout()
        row.setSpacing(4)
        self.b_shuffle = IconButton("shuffle", "Shuffle", checkable=True)
        self.b_prev = IconButton("prev", "Previous", size=36)
        self.b_play = PlayButton("play", "Play / Pause", size=46)
        self.b_next = IconButton("next", "Next", size=36)
        self.b_repeat = IconButton("repeatoff", "Repeat")
        self.b_stop = IconButton("stop", "Stop")
        for b in (self.b_shuffle, self.b_prev, self.b_play, self.b_next, self.b_repeat, self.b_stop):
            row.addWidget(b)
        row.addSpacing(8)
        self.t_elapsed = QLabel("00:00")
        self.t_remaining = QLabel("-00:00")
        self.t_total = QLabel("/ 00:00")
        for lbl in (self.t_elapsed, self.t_remaining, self.t_total):
            lbl.setObjectName("TimeLabel")
        self._time_digits = 0
        self.seek = WaveformSeekBar()
        row.addWidget(self.t_elapsed)
        row.addSpacing(6)
        row.addWidget(self.seek, 1)
        row.addSpacing(6)
        row.addWidget(self.t_remaining)
        row.addWidget(self.t_total)
        row.addSpacing(8)
        self.b_mute = IconButton("volume", "Mute", checkable=True)
        self.volume = AccentSlider(Qt.Horizontal)
        self.volume.setRange(0, 100)
        self.volume.setFixedWidth(110)
        self.volume.setToolTip("Volume")
        self.volume.setAccessibleName("Volume")
        self.vol_label = QLabel("70%")
        self.vol_label.setObjectName("TimeLabel")
        self.vol_label.setFixedWidth(40)
        self.b_output = IconButton("output", "Audio output")
        for w in (self.b_mute, self.volume, self.vol_label, self.b_output):
            row.addWidget(w)
        for b, action in ((self.b_shuffle, "shuffle"), (self.b_prev, "prev_track"), (self.b_play, "play_pause"),
                          (self.b_next, "next_track"), (self.b_stop, "stop"), (self.b_mute, "mute")):
            manager().describe(b, b.accessibleName(), action)
        col.addLayout(row)
        self.set_time_span(0.0)

    def set_volume_text(self, value: int) -> None:
        self.vol_label.setText(f"{value}%")
        self.volume.setToolTip(f"Volume: {volume_db(value)}")

    def set_time_span(self, seconds: float) -> None:
        """Fixed label widths for the longest time that can appear: the transport
        row must neither shift while the digits change nor clip "1:23:45"."""
        digits = len(styles.fmt_time(seconds))
        if digits == self._time_digits:
            return
        self._time_digits = digits
        for lbl, prefix in ((self.t_elapsed, ""), (self.t_remaining, "-"), (self.t_total, "/ ")):
            fix_time_width(lbl, prefix, digits)
        self.t_remaining.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self._fit_parts()

    def _fit_parts(self) -> None:
        """Give up the least important parts first on narrow windows."""
        w = self.width() - 18 * (self._time_digits - 5)      # hours need room as well
        self.t_total.setVisible(w >= 1080)
        self.vol_label.setVisible(w >= 1000)
        self.b_stop.setVisible(w >= 920)
        self.visualizer.setFixedWidth(300 if w >= 1000 else 180)
        self.volume.setFixedWidth(110 if w >= 920 else 76)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._fit_parts()

    def minimumSizeHint(self) -> QSize:
        return QSize(760, 140)


class MixChip(QPushButton):
    """Pill button whose icon follows the live accent."""

    def __init__(self, icon: str, text: str, tip: str, parent=None):
        super().__init__(text, parent)
        self.setObjectName("Chip")
        self.setToolTip(tip)
        self.setCursor(Qt.PointingHandCursor)
        self.setFocusPolicy(Qt.NoFocus)
        self.setIconSize(QSize(16, 16))
        self._kind = icon
        self._label = text
        styles.accents().settled.connect(self._tint)
        self._tint()

    def set_compact(self, compact: bool) -> None:
        self.setText("" if compact else self._label)

    def _tint(self) -> None:
        self.setIcon(styles.make_icon(self._kind, styles.current()["accent"], 48))


class FilterRow(QWidget):
    """Playlist filter plus the one-click auto-mix chips (icons only when narrow)."""
    mixRequested = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        h = QHBoxLayout(self)
        h.setContentsMargins(0, 0, 0, 0)
        h.setSpacing(8)
        self.filter = QLineEdit()
        self.filter.setPlaceholderText("Filter current playlist…")
        self.filter.setClearButtonEnabled(True)
        self.filter.setMinimumWidth(140)
        h.addWidget(self.filter, 1)
        self.chips: dict[str, MixChip] = {}
        for kind, (label, icon, tip) in automix.MIXES.items():
            chip = MixChip(icon, label, f"{label}: {tip}")
            chip.setAccessibleName(label)
            chip.clicked.connect(lambda _c=False, k=kind: self.mixRequested.emit(k))
            h.addWidget(chip)
            self.chips[kind] = chip

    def minimumSizeHint(self) -> QSize:
        return QSize(300, super().minimumSizeHint().height())

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        for chip in self.chips.values():
            chip.set_compact(self.width() < 640)
