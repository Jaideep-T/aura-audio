"""Stage / Ambient mode: full-screen artwork, cover glow and kinetic lyrics.

A separate top-level window, always dark.  The glow is rendered once per colour
change or resize into a pixmap; only the artwork, the lyrics and the transport
bar repaint while music plays.  All timers stop when the window is hidden.
"""
from __future__ import annotations

import bisect
import ctypes
import math
import os
import sys
import time

from PySide6.QtCore import (QEasingCurve, QEvent, QPoint, QPointF, QPropertyAnimation, QRectF, Qt,
                            QTimer, QVariantAnimation, Signal)
from PySide6.QtGui import QBrush, QColor, QFontMetricsF, QKeySequence, QPainter, QPen, QPixmap, QRadialGradient, QShortcut
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QWidget

import styles
from brand import APP_NAME
from cover_art import load_sharp
from lyrics_and_meta import run_async
from shortcuts import manager
from ui_widgets import (AccentSlider, IconButton, PlayButton, Visualizer, WaveformSeekBar, WrapLabel,
                        fix_time_width, volume_db)

HIDE_AFTER_MS = 2600
VOLUME_STEP = 2         # per key press; a held key repeats about thirty times a second


class FloatingArt(QWidget):
    """Large cover with a soft shadow that drifts slowly up and down.

    set_image() gets the picture that the panels use and shows it at once.  The sharp one
    follows a moment later: a worker reads the original bytes from the file again and
    scales them in a single step to exactly the pixels this widget covers on its screen
    (cover_art.load_sharp).  Everything is drawn on whole device pixels, so nothing is
    filtered a second time on the way to the screen."""
    RADIUS, FADE_MS = 18, 320

    def __init__(self, parent=None):
        super().__init__(parent)
        self._pm: QPixmap | None = None            # what the panels show
        self._track: dict | None = None            # whose file has the original
        self._sharp: QPixmap | None = None         # cover_px() wide
        self._token = 0
        self._cover: QPixmap | None = None         # rounded, ready to draw
        self._old: QPixmap | None = None           # fading out below it
        self._shadow: QPixmap | None = None
        self._phase = 0.0
        self._last = 0.0
        self._drawn = 0                            # drift of the last frame in device pixels
        self.timer = QTimer(self)
        self.timer.setInterval(33)
        self.timer.timeout.connect(self._tick)
        self._reload = QTimer(self)                # resizing must not read the file on every step
        self._reload.setSingleShot(True)
        self._reload.setInterval(40)
        self._reload.timeout.connect(self._load_sharp)
        self._fade = QVariantAnimation(self)
        self._fade.setStartValue(0.0)
        self._fade.setEndValue(1.0)
        self._fade.setDuration(self.FADE_MS)
        self._fade.setEasingCurve(QEasingCurve.InOutQuad)
        self._fade.valueChanged.connect(lambda _v: self.update())
        self._fade.finished.connect(self._end_fade)
        self.setAttribute(Qt.WA_TransparentForMouseEvents)

    # --- the picture
    def cover_side(self) -> int:
        return int(min(self.width(), self.height()) * 0.80)

    def cover_px(self) -> int:
        return int(self.cover_side() * self.devicePixelRatioF())

    def set_image(self, pm: QPixmap | None, track: dict | None = None) -> None:
        pm = pm if pm is not None and not pm.isNull() else None
        if pm is self._pm and pm is not None:
            return
        self._pm, self._track, self._sharp = pm, track if pm is not None else None, None
        self._token += 1               # an answer for the previous cover is out of date
        self._exchange()
        self._load_sharp()

    def _load_sharp(self) -> None:
        px, track = self.cover_px(), self._track
        if track is None or not self.isVisible() or px < 20 \
                or (self._sharp is not None and self._sharp.width() == px):
            return
        self._token += 1
        token = self._token

        def done(image) -> None:
            if token != self._token or image is None:
                return                 # nothing better than what is shown
            self._sharp = QPixmap.fromImage(image)
            if px != self.cover_px():
                self._reload.start()
            else:
                self._exchange()

        run_async(load_sharp, dict(track), px, local=not track.get("cover_url"), on_done=done)

    def _exchange(self) -> None:
        """Another picture: cross-fade to it.  A fade that is under way simply goes on."""
        if self.isVisible() and self._cover is not None and self._fade.state() != QVariantAnimation.Running:
            self._old = self._cover
            self._fade.start()
        self._cover = None
        self.update()

    def _end_fade(self) -> None:
        self._old = None
        self.update()

    def set_active(self, on: bool) -> None:
        if on and self.isVisible():
            if not self.timer.isActive():
                self._last = time.perf_counter()
                self.timer.start()
        else:
            self.timer.stop()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._fit()

    def event(self, event) -> bool:
        if event.type() == QEvent.DevicePixelRatioChange:
            self._fit()
        return super().event(event)

    def _fit(self) -> None:
        """Another size or screen: nothing that was rendered fits any more."""
        self._fade.stop()
        self._cover = self._old = self._shadow = None
        self._reload.start()
        self.update()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._load_sharp()

    def hideEvent(self, event) -> None:
        super().hideEvent(event)
        self._reload.stop()
        self._fade.stop()
        self._old = None

    def _tick(self) -> None:
        now = time.perf_counter()
        self._phase += min(0.1, now - self._last) * 0.9
        self._last = now
        if self._drift() != self._drawn:        # a step is a whole pixel: most ticks change nothing
            self.update()

    def _drift(self) -> int:
        return round(math.sin(self._phase) * self.cover_px() * 0.012)

    # --- painting
    def _render_cover(self, px: int, dpr: float) -> QPixmap:
        """The picture with rounded corners; *px* device pixels wide."""
        src = self._sharp
        if src is None or src.width() != px:
            if self._pm is None:
                src = styles.placeholder_cover(px, styles.stage_tokens())
            else:
                big = self._pm.scaled(px, px, Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation)
                src = big.copy((big.width() - px) // 2, (big.height() - px) // 2, px, px)
        out = QPixmap(px, px)
        out.fill(Qt.transparent)
        p = QPainter(out)
        p.setRenderHints(QPainter.Antialiasing | QPainter.SmoothPixmapTransform)
        p.setPen(Qt.NoPen)
        p.setBrush(QBrush(src))          # copies pixel by pixel; only the corners are blended
        p.drawRoundedRect(QRectF(0, 0, px, px), self.RADIUS * dpr, self.RADIUS * dpr)
        p.end()
        out.setDevicePixelRatio(dpr)
        return out

    def _render_shadow(self, px: int, dpr: float) -> QPixmap:
        pad = math.ceil(px * 0.12)
        out = QPixmap(px + 2 * pad, px + 2 * pad)
        out.fill(Qt.transparent)
        p = QPainter(out)
        p.setRenderHint(QPainter.Antialiasing)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(0, 0, 0, 9))
        for i in range(14):   # stacked translucent rounded rects = soft shadow
            grow = pad * 0.72 * (1 - i / 14)      # plus the offset below: stays inside the pixmap
            radius = self.RADIUS * dpr + grow
            p.drawRoundedRect(QRectF(pad - grow, pad - grow + px * 0.03, px + 2 * grow, px + 2 * grow),
                              radius, radius)
        p.end()
        out.setDevicePixelRatio(dpr)
        return out

    def paintEvent(self, event) -> None:
        px, dpr = self.cover_px(), self.devicePixelRatioF()
        if px < 20:
            return
        if self._cover is None:
            self._cover = self._render_cover(px, dpr)
        if self._shadow is None:
            self._shadow = self._render_shadow(px, dpr)
        p = QPainter(self)
        p.setRenderHints(QPainter.Antialiasing | QPainter.SmoothPixmapTransform)
        origin = p.deviceTransform()               # of this widget, in device pixels of the window
        self._drawn = self._drift()
        x = round(origin.dx() + (self.width() * dpr - px) / 2)
        y = round(origin.dy() + (self.height() * dpr - px) / 2) + self._drawn

        def at(margin: int) -> QPointF:
            return QPointF((x - margin - origin.dx()) / dpr, (y - margin - origin.dy()) / dpr)

        p.drawPixmap(at((self._shadow.width() - px) // 2), self._shadow)
        if self._old is not None and self._fade.state() == QVariantAnimation.Running:
            p.drawPixmap(at(0), self._old)
            p.setOpacity(float(self._fade.currentValue()))
        p.drawPixmap(at(0), self._cover)


class KineticLyrics(QWidget):
    """Time-synced lyrics: the active line grows and brightens, others recede."""
    seekRequested = Signal(float)
    BASE_PT = 27.0

    def __init__(self, parent=None):
        super().__init__(parent)
        self._times: list[float] = []
        self._lines: list[str] = []
        self._synced = False
        self._message = ""
        self.has_track = False
        self._tops: list[float] = []
        self._heights: list[float] = []
        self._layout_key = None
        self._index = -1
        self._focus = 0.0          # animated (fractional) line index
        self._scroll = 0.0         # animated content offset
        self._last = 0.0
        self.setMouseTracking(True)
        self.timer = QTimer(self)
        self.timer.setTimerType(Qt.PreciseTimer)
        self.timer.setInterval(16)
        self.timer.timeout.connect(self._tick)
        # lyrics arrive a moment after the track: do not flash "No lyrics" meanwhile
        self._empty = QTimer(self)
        self._empty.setSingleShot(True)
        self._empty.setInterval(1500)
        self._empty.timeout.connect(self._show_empty)

    def _show_empty(self) -> None:
        if not self._lines and self.has_track:
            self._message = "No lyrics for this track"
            self.update()

    def set_lyrics(self, synced: list[tuple[float, str]], plain: str) -> None:
        self._synced = bool(synced)
        self._message = ""
        self._empty.stop()
        if synced:
            self._times = [t for t, _ in synced]
            self._lines = [line or "♪" for _, line in synced]
        else:
            self._times = []
            self._lines = [ln.strip() for ln in plain.splitlines()] if plain.strip() else []
            if not self._lines:
                self._empty.start()
        self.unsetCursor()
        self._index = -1
        self._focus = 0.0
        self._layout_key = None
        self._relayout()
        self._scroll = self._target_scroll()
        self.update()

    def set_position(self, seconds: float, duration: float) -> None:
        if not self._lines:
            return
        if self._synced:
            idx = bisect.bisect_right(self._times, seconds + 0.15) - 1
        else:   # unsynced text scrolls along with the track
            idx = int(len(self._lines) * seconds / duration) if duration > 0 else 0
        idx = max(-1, min(len(self._lines) - 1, idx))
        if idx != self._index:
            self._index = idx
            if self.isVisible() and not self.timer.isActive():
                self._last = time.perf_counter()
                self.timer.start()

    def hideEvent(self, event) -> None:
        self.timer.stop()
        super().hideEvent(event)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._relayout()
        self._focus = float(max(0, self._index))
        self._scroll = self._target_scroll()

    def resizeEvent(self, event) -> None:
        self._relayout()
        self._scroll = self._target_scroll()
        super().resizeEvent(event)

    def _font(self):
        pt = self.BASE_PT * max(0.62, min(1.5, self.height() / 900.0))
        return styles.ui_font(pt if self._synced else pt * 0.62, 700 if self._synced else 500)

    def _relayout(self) -> None:
        key = (self.width(), self.height(), len(self._lines), self._synced)
        if key == self._layout_key:
            return
        self._layout_key = key
        fm = QFontMetricsF(self._font())
        gap = fm.height() * (0.55 if self._synced else 0.25)
        y = 0.0
        self._tops, self._heights = [], []
        width = max(50.0, self.width() - 24.0)
        for line in self._lines:
            rect = fm.boundingRect(QRectF(0, 0, width, 10000),
                                   int(Qt.AlignLeft | Qt.AlignTop | Qt.TextWordWrap), line or " ")
            self._tops.append(y)
            self._heights.append(rect.height())
            y += rect.height() + gap

    def _target_scroll(self) -> float:
        if not self._tops:
            return 0.0
        i = max(0, min(len(self._tops) - 1, self._index))
        return self._tops[i] + self._heights[i] / 2

    def _tick(self) -> None:
        now = time.perf_counter()
        dt = min(0.05, now - self._last)
        self._last = now
        k = 1.0 - math.exp(-dt * 7.5)
        goal, focus = self._target_scroll(), float(max(0, self._index))
        self._scroll += (goal - self._scroll) * k
        self._focus += (focus - self._focus) * k
        if abs(goal - self._scroll) < 0.4 and abs(focus - self._focus) < 0.01:
            self._scroll, self._focus = goal, focus
            self.timer.stop()
        self.update()

    def _line_at(self, y: float) -> int:
        pos = y - self.height() / 2 + self._scroll
        for i, (top, h) in enumerate(zip(self._tops, self._heights)):
            if top - 4 <= pos <= top + h + 4:
                return i
        return -1

    def mouseMoveEvent(self, event) -> None:
        if self._synced and self._line_at(event.position().y()) >= 0:
            self.setCursor(Qt.PointingHandCursor)
        else:
            self.unsetCursor()

    def mousePressEvent(self, event) -> None:
        i = self._line_at(event.position().y())
        if self._synced and event.button() == Qt.LeftButton and i >= 0:
            self.seekRequested.emit(self._times[i])

    def paintEvent(self, event) -> None:
        c = styles.stage_tokens()
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setRenderHint(QPainter.TextAntialiasing)
        if self._message:
            p.setFont(styles.ui_font(13))
            p.setPen(styles.rgba(c["dim"], 0.9))
            p.drawText(self.rect(), Qt.AlignCenter, self._message)
            return
        p.setFont(self._font())
        mid = self.height() / 2
        width = max(50.0, self.width() - 24.0)
        flags = int(Qt.AlignLeft | Qt.AlignTop | Qt.TextWordWrap)
        started = self._index >= 0 or not self._synced
        for i, line in enumerate(self._lines):
            top = mid + self._tops[i] - self._scroll
            h = self._heights[i]
            if top + h < -20 or top > self.height() + 20 or not line:
                continue
            near = max(0.0, 1.0 - abs(i - self._focus)) if started else 0.0
            center = top + h / 2
            edge = max(0.0, 1.0 - abs(center - mid) / (mid * 1.02 or 1.0))
            if self._synced:
                scale = 0.78 + 0.22 * near
                alpha = 0.10 + 0.48 * edge * (1.0 - near) + 0.90 * near
            else:
                scale, alpha = 1.0, 0.15 + 0.80 * min(1.0, edge * 1.6)
                near = 0.0
            cut = min(top, self.height() - top - h)        # fades out instead of being cut in half
            alpha *= max(near, min(1.0, max(0.0, 1.0 + cut / (h * 0.5 or 1.0))))
            p.save()
            p.translate(12, center)
            p.scale(scale, scale)
            color = QColor(c["text"])
            if near > 0.0:
                accent = QColor(c["accent2"])
                color = QColor(*(int(a + (b - a) * near * 0.85) for a, b in
                                 zip((color.red(), color.green(), color.blue()),
                                     (accent.red(), accent.green(), accent.blue()))))
            color.setAlphaF(max(0.0, min(1.0, alpha)))
            p.setPen(color)
            p.drawText(QRectF(0, -h / 2, width, h + 4), flags, line)
            p.restore()


class VolumeHud(QWidget):
    """Shows the volume for a moment after every change, also while the bar is hidden."""
    HOLD_MS, FADE_MS = 1100, 260

    def __init__(self, parent=None):
        super().__init__(parent)
        self._value, self._muted = 0, False
        self.setFixedSize(300, 62)
        self.setAttribute(Qt.WA_TransparentForMouseEvents)
        self._opacity = 1.0
        self._hold = QTimer(self)
        self._hold.setSingleShot(True)
        self._hold.setInterval(self.HOLD_MS)
        self._fade = QVariantAnimation(self)
        self._fade.setStartValue(1.0)
        self._fade.setEndValue(0.0)
        self._fade.setDuration(self.FADE_MS)
        self._fade.valueChanged.connect(self._faded)
        self._fade.finished.connect(self.hide)
        self._hold.timeout.connect(self._fade.start)
        self.hide()

    def _faded(self, opacity) -> None:
        self._opacity = float(opacity)
        self.update()

    def show_volume(self, value: int, muted: bool) -> None:
        self._value, self._muted, self._opacity = value, muted, 1.0
        self._fade.stop()
        self._hold.start()
        self.show()
        self.raise_()
        self.update()

    def hideEvent(self, event) -> None:
        super().hideEvent(event)
        self._hold.stop()
        self._fade.stop()

    def paintEvent(self, event) -> None:
        c = styles.stage_tokens()
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setOpacity(self._opacity)
        p.setPen(QPen(QColor("#2a313d"), 1))
        p.setBrush(QColor(16, 20, 28, 235))
        p.drawRoundedRect(QRectF(0.5, 0.5, self.width() - 1, self.height() - 1), 6, 6)
        styles.draw_icon(p, "mute" if self._muted or not self._value else "volume", QRectF(14, 17, 28, 28),
                         c["dim"] if self._muted else c["accent"])
        p.setFont(styles.ui_font(12, 600))
        p.setPen(QColor(c["text"]))
        p.drawText(QRectF(56, 9, 120, 24), Qt.AlignLeft | Qt.AlignVCenter, "Muted" if self._muted else f"{self._value} %")
        p.setFont(styles.ui_font(10))
        p.setPen(QColor(c["dim"]))
        p.drawText(QRectF(160, 9, 124, 24), Qt.AlignRight | Qt.AlignVCenter,
                   f"{self._value} %" if self._muted else volume_db(self._value))
        p.setPen(Qt.NoPen)
        p.setBrush(styles.rgba(c["dim"], 0.35))
        p.drawRoundedRect(QRectF(56, 41, 228, 5), 2.5, 2.5)
        if self._value:
            p.setBrush(QColor(c["dim"] if self._muted else c["accent"]))
            p.drawRoundedRect(QRectF(56, 41, max(5.0, 228 * self._value / 100), 5), 2.5, 2.5)


class StageWindow(QWidget):
    """The full-screen window.  Owned by MainWindow, which forwards state."""
    closed = Signal()
    playPause = Signal()
    nextTrack = Signal()
    prevTrack = Signal()
    stopRequested = Signal()
    shuffleToggled = Signal()
    repeatCycled = Signal()
    muteToggled = Signal()
    volumeChanged = Signal(int)         # wanted by the user; set_volume() confirms it
    paletteRequested = Signal()
    seekRequested = Signal(float)

    def __init__(self, engine, parent=None):
        super().__init__(parent, Qt.Window)
        self.setWindowTitle(f"{APP_NAME} — Stage")
        self.setObjectName("Stage")
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.StrongFocus)
        self._bg: QPixmap | None = None
        self._track: dict | None = None
        self._playing = False
        self._stopped = True
        self._seeking = False
        self._time_digits = 0
        tokens = styles.stage_tokens

        self.art = FloatingArt(self)
        self.lyrics = KineticLyrics(self)
        self.lyrics.seekRequested.connect(self.seekRequested)
        self.title = WrapLabel(APP_NAME, 2, self)
        self.artist = WrapLabel("", 2, self)
        for lbl in (self.title, self.artist):
            lbl.setAlignment(Qt.AlignHCenter | Qt.AlignTop)
            lbl.setAttribute(Qt.WA_TransparentForMouseEvents)

        # --- floating transport
        self.bar = QFrame(self)
        self.bar.setObjectName("StageBar")
        self.bar.setMouseTracking(True)
        h = QHBoxLayout(self.bar)
        h.setContentsMargins(18, 10, 14, 10)
        h.setSpacing(8)
        self.b_prev = IconButton("prev", "Previous", size=38, tokens=tokens)
        self.b_play = PlayButton("play", "Play / Pause", size=50, tokens=tokens)
        self.b_next = IconButton("next", "Next", size=38, tokens=tokens)
        self.elapsed = QLabel("00:00")
        self.remaining = QLabel("-00:00")
        self.seek = WaveformSeekBar(tokens=tokens)
        self.visualizer = Visualizer(engine, bands=28, tokens=tokens)
        self.visualizer.setFixedSize(120, 40)
        self.b_mute = IconButton("volume", "Mute", checkable=True, size=34, tokens=tokens)
        self.volume = AccentSlider(tokens=tokens)
        self.volume.setRange(0, 100)
        self.volume.setFixedWidth(104)
        self.volume.setToolTip("Volume")
        self.volume.setAccessibleName("Volume")
        self.vol_label = QLabel("100%\n−00.0 dB")
        self.vol_label.setObjectName("StageVolume")
        self.vol_label.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.b_exit = IconButton("exit_stage", "Leave stage", size=34, tokens=tokens)
        for w in (self.b_prev, self.b_play, self.b_next, self.elapsed):
            h.addWidget(w)
        h.addWidget(self.seek, 1)
        for w in (self.remaining, self.visualizer, self.b_mute, self.volume, self.vol_label, self.b_exit):
            h.addWidget(w)
        for w in self.bar.findChildren(QWidget):
            w.setMouseTracking(True)
            w.installEventFilter(self)
        self.bar.installEventFilter(self)
        self.lyrics.installEventFilter(self)

        self.b_prev.clicked.connect(self.prevTrack)
        self.b_play.clicked.connect(self.playPause)
        self.b_next.clicked.connect(self.nextTrack)
        self.b_mute.clicked.connect(self._toggle_mute)
        self.volume.valueChanged.connect(self._volume_wanted)
        self.hud = VolumeHud(self)
        self.b_exit.clicked.connect(self.close)
        self.seek.sliderPressed.connect(lambda: setattr(self, "_seeking", True))
        self.seek.sliderMoved.connect(lambda v: self.elapsed.setText(styles.fmt_time(v / 1000.0)))
        self.seek.sliderReleased.connect(self._seek_done)
        self.seek.sliderCanceled.connect(lambda: setattr(self, "_seeking", False))

        self._bar_shown = True
        self._slide = QPropertyAnimation(self.bar, b"pos", self)
        self._slide.setDuration(320)
        self._slide.setEasingCurve(QEasingCurve.OutCubic)
        self._idle = QTimer(self)
        self._idle.setSingleShot(True)
        self._idle.setInterval(HIDE_AFTER_MS)
        self._idle.timeout.connect(self._hide_bar)

        keys = manager()
        for action, slot in (("play_pause", self.playPause.emit), ("next_track", self.nextTrack.emit),
                             ("prev_track", self.prevTrack.emit), ("stop", self.stopRequested.emit),
                             ("shuffle", self.shuffleToggled.emit), ("repeat", self.repeatCycled.emit),
                             ("stage", self.close), ("palette", self._open_palette), ("mute", self._toggle_mute),
                             ("volume_up", lambda: self._step_volume(1)), ("volume_down", lambda: self._step_volume(-1)),
                             ("seek_forward", lambda: self._nudge(5)), ("seek_back", lambda: self._nudge(-5))):
            keys.bind(self, action, slot)
        QShortcut(QKeySequence("Escape"), self, activated=self.close)
        for b, action in ((self.b_prev, "prev_track"), (self.b_play, "play_pause"), (self.b_next, "next_track"),
                          (self.b_mute, "mute"), (self.b_exit, "stage")):
            keys.describe(b, b.accessibleName(), action)
        styles.accents().changed.connect(self._recolor)
        self._recolor()

    def _open_palette(self) -> None:
        self._wake()             # the cursor may be hidden, and the palette needs it
        self.paletteRequested.emit()

    # --------------------------------------------------------- state from main
    def set_track(self, track: dict | None) -> None:
        self.seek.cancel_drag()      # a drag belongs to the track it started on
        self._track = track
        self.lyrics.has_track = bool(track)
        if not track:
            self.title.setText(APP_NAME)
            self.artist.setText("Nothing playing")
        else:
            self.title.setText(track.get("title") or os.path.basename(track.get("path", "")))
            self.artist.setText(" — ".join(x for x in (track.get("artist"), track.get("album")) if x))
        self._layout()

    def set_cover(self, pm: QPixmap | None) -> None:
        """The cover of the track that set_track() named last."""
        self.art.set_image(pm, self._track)

    def set_state(self, state: str) -> None:
        self._playing = state == "playing"
        self._stopped = state == "stopped"
        self.b_play.set_kind("pause" if self._playing else "play")
        self._sync()

    # --- volume: the slider of the main window owns the value
    def set_muted(self, muted: bool) -> None:
        self.b_mute.setChecked(muted)
        self.b_mute.set_kind("mute" if muted else "volume")
        self._show_level()

    def set_volume(self, value: int) -> None:
        self.volume.blockSignals(True)
        self.volume.setValue(value)
        self.volume.blockSignals(False)
        self.volume.update()
        self._show_level()

    def _show_level(self) -> None:
        level = volume_db(self.volume.value())
        self.vol_label.setText(f"{self.volume.value()}%\n" + ("muted" if self.b_mute.isChecked() else level))

    def _volume_wanted(self, value: int) -> None:
        """Dragged, or turned with the wheel."""
        self.volumeChanged.emit(value)
        self.hud.show_volume(value, self.b_mute.isChecked())

    def _step_volume(self, direction: int) -> None:
        value = max(0, min(100, self.volume.value() + direction * VOLUME_STEP))
        if value != self.volume.value():
            self.volume.setValue(value)
        else:                   # at the end already: say so
            self.hud.show_volume(value, self.b_mute.isChecked())

    def _toggle_mute(self) -> None:
        self.muteToggled.emit()
        self.hud.show_volume(self.volume.value(), self.b_mute.isChecked())

    def set_position(self, pos: float, dur: float) -> None:
        if not self.isVisible():
            return
        digits = len(styles.fmt_time(max(pos, dur)))
        if digits != self._time_digits:
            self._time_digits = digits
            fix_time_width(self.elapsed, "", digits)
            fix_time_width(self.remaining, "-", digits)
        self.seek.setRange(0, int(dur * 1000) if dur > 0 else 0)
        if not self._seeking:
            self.seek.setValue(int(pos * 1000))
            self.elapsed.setText(styles.fmt_time(pos))
            live = dur <= 0 and not self._stopped
            self.remaining.setText("LIVE" if live else "-" + styles.fmt_time(max(0.0, dur - pos)))
        self.lyrics.set_position(pos, dur)

    def _seek_done(self) -> None:
        self._seeking = False
        if self.seek.maximum() > 0:
            self.seekRequested.emit(self.seek.value() / 1000.0)

    def _nudge(self, seconds: int) -> None:
        if self.seek.maximum() > 0 and not self._seeking:
            # move the playhead at once: a quick second key press continues from here
            self.seek.setValue(self.seek.value() + seconds * 1000)
            self.elapsed.setText(styles.fmt_time(self.seek.value() / 1000.0))
            self.seekRequested.emit(self.seek.value() / 1000.0)
            self._wake()

    # --------------------------------------------------------- window
    def open_on(self, window: QWidget) -> None:
        screen = window.screen()
        if self.windowState() & Qt.WindowFullScreen:     # reopened, maybe on another monitor
            self.setWindowState(Qt.WindowNoState)
        if screen is not None:
            self.setGeometry(screen.geometry())
        self.showFullScreen()
        self.raise_()
        self.activateWindow()
        self.setFocus()

    def is_on_screen(self) -> bool:
        return self.isVisible() and not self.isMinimized()

    def _sync(self) -> None:
        live = self._playing and self.is_on_screen()
        self.art.set_active(live)
        self.visualizer.set_active(live and self._bar_shown)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._wake()
        self._sync()

    def hideEvent(self, event) -> None:
        super().hideEvent(event)
        self._idle.stop()
        self._slide.stop()
        self._bar_shown = True
        self.hud.hide()
        self._show_cursor()
        self._sync()
        if not event.spontaneous():      # closed, not just minimized
            self.closed.emit()

    def changeEvent(self, event) -> None:
        super().changeEvent(event)
        if event.type() == QEvent.WindowStateChange:
            self._sync()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._bg = None
        self._layout()

    def _layout(self) -> None:
        w, h = self.width(), self.height()
        wide = w >= h * 1.1
        self.bar.resize(min(1080, w - 60), 72)
        floor = self._bar_pos(True).y() - 14          # everything stays above the transport bar
        left, column = (int(w * 0.04), int(w * 0.42)) if wide else (20, w - 40)
        for lbl in (self.title, self.artist):
            lbl.ensurePolished()
        title_h = self.title.heightForWidth(column)
        artist_h = self.artist.heightForWidth(column) if self.artist.text() else 0
        text_h = title_h + 6 + artist_h

        # The cover fills 80 % of the art widget; the rest is room for shadow and drift.
        margin = int(h * 0.05)
        cover = min(h * 0.53, w * 0.336, (floor - margin - text_h) / 1.07) if wide else min(w * 0.64, h * 0.32)
        cover = max(60.0, cover)
        gap = cover * 0.07
        block = cover + gap + text_h
        top = max(margin, min(h * 0.42 - cover / 2, floor - block)) if wide else margin
        art = int(cover / 0.80)
        self.art.setGeometry(left + (column - art) // 2, int(top - (art - cover) / 2), art, art)
        text_y = int(top + cover + gap)
        self.title.setGeometry(left, text_y, column, title_h)
        self.artist.setGeometry(left, text_y + title_h + 6, column, artist_h)
        if wide:
            y = int(h * 0.07)
            self.lyrics.setGeometry(int(w * 0.50), y, int(w * 0.45), max(60, min(int(h * 0.78), floor - y)))
        else:
            y = text_y + text_h + 14
            self.lyrics.setGeometry(30, y, w - 60, max(40, floor - y))
        self._slide.stop()
        self.bar.move(self._bar_pos(self._bar_shown))
        self.bar.raise_()
        self.hud.move((w - self.hud.width()) // 2, max(10, self._bar_pos(True).y() - self.hud.height() - 18))
        inside = self.bar.width()                 # give up the least important parts first
        self.visualizer.setVisible(inside >= 900)
        self.vol_label.setVisible(inside >= 760)
        self.volume.setFixedWidth(104 if inside >= 760 else 76)

    def _bar_pos(self, shown: bool) -> QPoint:
        x = (self.width() - self.bar.width()) // 2
        return QPoint(x, self.height() - self.bar.height() - 28 if shown else self.height() + 8)

    # --------------------------------------------------------- auto-hide
    def eventFilter(self, obj, event) -> bool:
        if event.type() in (QEvent.MouseMove, QEvent.MouseButtonPress):
            self._wake()
        return False

    def mouseMoveEvent(self, event) -> None:
        self._wake()

    def mouseDoubleClickEvent(self, event) -> None:
        """A double click on the artwork leaves; one that misses a button does not."""
        if event.button() == Qt.LeftButton and not self.bar.geometry().contains(event.position().toPoint()):
            self.close()

    def _wake(self) -> None:
        self._idle.start()
        if self._bar_shown:
            return
        self._bar_shown = True
        self._show_cursor()
        self._animate_bar()
        self._sync()

    def _show_cursor(self) -> None:
        """Windows keeps a hidden pointer hidden until the mouse moves, also after the stage
        was left with a key, and Qt does not change that (an override cursor restores the
        hidden one afterwards).  So tell Windows itself."""
        if self.cursor().shape() != Qt.BlankCursor:
            return
        self.setCursor(Qt.ArrowCursor)
        if sys.platform == "win32":
            user32 = ctypes.WinDLL("user32")        # an instance of its own: argtypes stay here
            user32.LoadCursorW.restype = ctypes.c_void_p
            user32.LoadCursorW.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
            user32.SetCursor.argtypes = [ctypes.c_void_p]
            user32.SetCursor(user32.LoadCursorW(None, 32512))       # IDC_ARROW

    def _hide_bar(self) -> None:
        over = self.bar.isVisible() and self.bar.underMouse()
        palette = self.findChild(QWidget, "PaletteScrim")
        if over or self._seeking or not self._playing or (palette is not None and palette.isVisible()):
            self._idle.start()
            return
        self._bar_shown = False
        self.lyrics.unsetCursor()
        self.setCursor(Qt.BlankCursor)
        self._animate_bar()
        self._sync()

    def _animate_bar(self) -> None:
        self._slide.stop()
        self._slide.setStartValue(self.bar.pos())
        self._slide.setEndValue(self._bar_pos(self._bar_shown))
        self._slide.start()

    # --------------------------------------------------------- painting
    def _recolor(self) -> None:
        c = styles.stage_tokens()
        self._bg = None
        if not getattr(self, "_styled", None) == (c["text"], c["dim"]):
            self._styled = (c["text"], c["dim"])
            self.setStyleSheet(f"""
                QWidget {{ background: transparent; }}
                QLabel {{ color: {c['dim']}; font-family: Consolas, monospace; font-size: 10pt; }}
                QLabel#StageVolume {{ font-size: 8.5pt; }}
                QFrame#StageBar {{ background: rgba(16, 20, 28, 226);
                    border: 1px solid rgba(255, 255, 255, 34); border-radius: 22px; }}
                QToolTip {{ background: {c['raised']}; color: {c['text']}; border: 1px solid {c['border']};
                    padding: 5px 8px; font-family: 'Segoe UI Variable Text', 'Segoe UI'; font-size: 9pt; }}""")
            self.vol_label.ensurePolished()
            self.vol_label.setFixedWidth(self.vol_label.fontMetrics().horizontalAdvance("−00.0 dB") + 6)
            self.title.setStyleSheet(f"color: {c['text']}; font-family: 'Segoe UI Variable Display', 'Segoe UI';"
                                     "font-size: 23pt; font-weight: 700;")
            self.artist.setStyleSheet(f"color: {c['dim']}; font-family: 'Segoe UI Variable Text', 'Segoe UI';"
                                      "font-size: 13pt;")
        if self.isVisible():
            self.update()

    def _render_background(self) -> QPixmap:
        """Cover-coloured glow at quarter resolution; upscaling keeps it soft."""
        c = styles.stage_tokens()
        w, h = max(1, self.width() // 4), max(1, self.height() // 4)
        small = QPixmap(w, h)
        small.fill(QColor(c["window"]))
        p = QPainter(small)
        p.setRenderHint(QPainter.Antialiasing)
        for cx, cy, r, role, alpha in ((0.22, 0.38, 0.62, "glow1", 1.0), (0.86, 0.86, 0.50, "glow2", 0.85),
                                       (0.72, 0.06, 0.34, "glow1", 0.45)):
            g = QRadialGradient(QPointF(w * cx, h * cy), w * r)
            g.setColorAt(0.0, styles.rgba(c[role], alpha))
            g.setColorAt(0.45, styles.rgba(c[role], alpha * 0.45))
            g.setColorAt(1.0, styles.rgba(c[role], 0.0))
            p.fillRect(0, 0, w, h, g)
        p.end()
        dpr = self.devicePixelRatioF()
        big = small.scaled(math.ceil(self.width() * dpr), math.ceil(self.height() * dpr),
                           Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
        big.setDevicePixelRatio(dpr)
        return big

    def paintEvent(self, event) -> None:
        if self._bg is None or self._bg.devicePixelRatio() != self.devicePixelRatioF():
            self._bg = self._render_background()
        p = QPainter(self)
        p.setRenderHints(QPainter.Antialiasing | QPainter.SmoothPixmapTransform)
        p.drawPixmap(0, 0, self._bg)
