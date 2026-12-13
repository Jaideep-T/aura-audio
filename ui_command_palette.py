"""Command palette: fuzzy jump to tracks, artists, albums, playlists,
EQ presets, themes and settings.

The palette is an overlay child widget, so it can be shown over the main window
or over the stage.  Entries are plain dicts:
    {"kind", "title", "sub", "icon", "run": callable, "alt": callable | None}
"""
from __future__ import annotations

import re
from typing import Callable

from PySide6.QtCore import QEvent, QRectF, QSize, Qt, QTimer
from PySide6.QtGui import QColor, QFontMetrics, QPainter, QPen
from PySide6.QtWidgets import (QFrame, QLabel, QLineEdit, QListWidget, QListWidgetItem, QStyle,
                               QStyledItemDelegate, QVBoxLayout, QWidget)
from shiboken6 import isValid

import styles
from shortcuts import manager

MAX_RESULTS = 60
KIND_WEIGHT = {"Command": 14, "Theme": 10, "EQ": 10, "Mix": 12, "Playlist": 12, "Artist": 12,
               "Album": 8, "Track": 4}


def fuzzy_score(query: str, text: str) -> float | None:
    """Higher is better; None when *query* is not a subsequence of *text*.

    Both strings must already be lower case."""
    if not query:
        return 0.0
    pos = text.find(query)
    if pos >= 0:
        score = 100.0 - min(40.0, pos * 0.6) - min(20.0, (len(text) - len(query)) * 0.15)
        if pos == 0:
            score += 30.0
        elif not text[pos - 1].isalnum():
            score += 18.0
        return score
    score, last, streak = 0.0, -1, 0
    for ch in query:
        if ch == " ":
            streak = 0
            continue
        i = text.find(ch, last + 1)
        if i < 0:
            return None
        boundary = i == 0 or not text[i - 1].isalnum()
        streak = streak + 1 if i == last + 1 else 0
        score += 3.0 + (6.0 if boundary else 0.0) + min(8.0, streak * 4.0) - min(3.0, (i - last - 1) * 0.15)
        last = i
    per_char = score / max(1, len(query.replace(" ", "")))
    return per_char * 6.0 if per_char > 3.4 else None     # reject scattered noise


def rank(entries: list[dict], query: str, limit: int = MAX_RESULTS) -> list[dict]:
    """Best matches for *query* over entries that carry a lower-case "hay"."""
    query = re.sub(r"\s+", " ", query.strip().lower())
    if not query:
        return [e for e in entries if e["kind"] in ("Command", "Mix")][:limit]
    words = query.split(" ")
    scored: list[tuple[float, int]] = []
    for i, e in enumerate(entries):
        hay = e["hay"]
        if all(w in hay for w in words):
            s = fuzzy_score(query, e["low"])
            s = 60.0 if s is None else s + 20.0
            scored.append((s + KIND_WEIGHT.get(e["kind"], 0), i))
    if len(scored) < 8:       # only then pay for real fuzzy matching
        have = {i for _, i in scored}
        for i, e in enumerate(entries):
            if i not in have:
                s = fuzzy_score(query, e["low"])
                if s is not None:
                    scored.append((s + KIND_WEIGHT.get(e["kind"], 0) * 0.5, i))
    scored.sort(key=lambda x: (-x[0], x[1]))
    return [entries[i] for _, i in scored[:limit]]


class _Row(QStyledItemDelegate):
    """Paints one result; entries stay in Python because they hold callables."""

    def __init__(self, owner: "CommandPalette"):
        super().__init__(owner)
        self.owner = owner

    def sizeHint(self, option, index) -> QSize:
        return QSize(200, 48)

    def paint(self, p: QPainter, option, index) -> None:
        if index.row() >= len(self.owner.results):
            return
        entry = self.owner.results[index.row()]
        c = styles.current()
        selected = bool(option.state & QStyle.State_Selected)
        r = QRectF(option.rect).adjusted(4, 2, -4, -2)
        p.save()
        p.setRenderHint(QPainter.Antialiasing)
        if selected:
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(c["sel"]))
            p.drawRoundedRect(r, 9, 9)
            p.setBrush(QColor(c["accent"]))
            p.drawRoundedRect(QRectF(r.left(), r.center().y() - 10, 3, 20), 1.5, 1.5)
        styles.draw_icon(p, entry["icon"], QRectF(r.left() + 12, r.center().y() - 11, 22, 22),
                         c["accent"] if selected else c["dim"])
        p.setFont(styles.ui_font(8.5))
        kind_w = QFontMetrics(p.font()).horizontalAdvance(entry["kind"]) + 14
        p.setPen(QColor(c["dim"]))
        p.drawText(QRectF(r.right() - kind_w - 6, r.top(), kind_w, r.height()), Qt.AlignCenter, entry["kind"])
        left, width = r.left() + 46, r.width() - 46 - kind_w - 18
        p.setFont(styles.ui_font(10.5, 600))
        p.setPen(QColor(c["text"]))
        title = QFontMetrics(p.font()).elidedText(styles.one_line(entry["title"]), Qt.ElideRight, int(width))
        if entry["sub"]:
            p.drawText(QRectF(left, r.top() + 3, width, 21), int(Qt.AlignLeft | Qt.AlignVCenter), title)
            p.setFont(styles.ui_font(9))
            p.setPen(QColor(c["dim"]))
            sub = QFontMetrics(p.font()).elidedText(styles.one_line(entry["sub"]), Qt.ElideRight, int(width))
            p.drawText(QRectF(left, r.top() + 23, width, 18), int(Qt.AlignLeft | Qt.AlignVCenter), sub)
        else:
            p.drawText(QRectF(left, r.top(), width, r.height()), int(Qt.AlignLeft | Qt.AlignVCenter), title)
        p.restore()


class CommandPalette(QWidget):
    """Dimmed overlay with the search box and result list."""

    def __init__(self, provider: Callable[[], list[dict]], parent: QWidget):
        super().__init__(parent)
        self._provider = provider
        self._entries: list[dict] = []
        self.results: list[dict] = []
        self._focus_back: QWidget | None = None
        self.setObjectName("PaletteScrim")
        self.box = QFrame(self)
        self.box.setObjectName("PaletteBox")
        v = QVBoxLayout(self.box)
        v.setContentsMargins(10, 10, 10, 8)
        v.setSpacing(6)
        self.input = QLineEdit()
        self.input.setPlaceholderText("Jump to a track, artist, album, playlist, EQ preset or setting…")
        self.input.setAccessibleName("Command palette search")
        self.list = QListWidget()
        self.list.setItemDelegate(_Row(self))
        self.list.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.list.setUniformItemSizes(True)
        self.list.setFocusPolicy(Qt.NoFocus)
        self.list.setMouseTracking(True)
        self.hint = QLabel("↑↓ choose   ·   Enter open   ·   Ctrl+Enter queue or play   ·   Esc close")
        self.hint.setObjectName("Dim")
        self.hint.setAlignment(Qt.AlignCenter)
        v.addWidget(self.input)
        v.addWidget(self.list, 1)
        v.addWidget(self.hint)
        self._debounce = QTimer(self)
        self._debounce.setSingleShot(True)
        self._debounce.setInterval(70)
        self._debounce.timeout.connect(self._search)
        self.input.textChanged.connect(lambda _t: self._debounce.start())
        self.input.installEventFilter(self)
        self.list.itemClicked.connect(lambda _i: self._activate(False))
        self.list.itemEntered.connect(self.list.setCurrentItem)
        styles.accents().themeChanged.connect(self._restyle)
        self._restyle()
        self.hide()

    def _restyle(self) -> None:
        c = styles.current()
        self.setStyleSheet(f"""
            QFrame#PaletteBox {{ background: {c['panel']}; border: 1px solid {c['border']}; border-radius: 16px; }}
            QFrame#PaletteBox QLineEdit {{ font-size: 13pt; padding: 10px 12px; border-radius: 11px;
                background: {c['base']}; color: {c['text']}; }}
            QFrame#PaletteBox QListWidget {{ background: transparent; border: none; }}
            QFrame#PaletteBox QLabel#Dim {{ color: {c['dim']}; font-family: {styles.FONT}; font-size: 8.5pt; }}""")

    # --- opening
    def open_on(self, window: QWidget) -> None:
        if self.isVisible() and self.parentWidget() is window:
            self.close_palette()
            return
        if self.isVisible():              # open on the other window
            self.close_palette()
        if self.parentWidget() is not window:
            self.setParent(window)
        self._focus_back = window.focusWidget()
        window.installEventFilter(self)
        self._entries = self._provider()
        for e in self._entries:
            if "hay" not in e:
                e["low"] = e["title"].lower()
                e["hay"] = f"{e['low']} {e['sub'].lower()} {e['kind'].lower()}"
        self.input.clear()
        self._debounce.stop()
        self._search()
        self._fit()
        self.show()
        self.raise_()
        self.input.setFocus()

    def close_palette(self) -> None:
        self._debounce.stop()
        self.hide()
        self._entries, self.results = [], []
        self.list.clear()
        back, self._focus_back = self._focus_back, None
        if self.parentWidget() is not None:
            self.parentWidget().removeEventFilter(self)
            if back is not None and isValid(back) and back.isVisible() and back is not self.input:
                back.setFocus()           # typing continues where it was interrupted
            else:
                self.parentWidget().setFocus()

    def _fit(self) -> None:
        host = self.parentWidget().rect()
        self.setGeometry(host)
        w = max(280, min(680, host.width() - 60))
        h = max(240, min(520, host.height() - 120))
        self.box.setGeometry((host.width() - w) // 2, max(30, int(host.height() * 0.13)), w, h)

    # --- searching
    def _search(self) -> None:
        self.list.clear()
        self.results = rank(self._entries, self.input.text())
        for e in self.results:
            item = QListWidgetItem()
            item.setData(Qt.AccessibleTextRole, f"{e['kind']}: {e['title']}")
            self.list.addItem(item)
        if self.list.count():
            self.list.setCurrentRow(0)
        self.hint.setVisible(True)

    def _activate(self, alternate: bool) -> None:
        row = self.list.currentRow()
        if not 0 <= row < len(self.results):
            return
        entry = self.results[row]
        self.close_palette()
        action = (entry.get("alt") if alternate else None) or entry["run"]
        # run after the overlay is gone, so dialogs and focus changes behave
        QTimer.singleShot(0, action)

    # --- events
    def eventFilter(self, obj, event) -> bool:
        if obj is self.input and event.type() == QEvent.KeyPress:
            key = event.key()
            # Tab moves through the results too: it must not reach the widgets behind the overlay
            steps = {Qt.Key_Down: 1, Qt.Key_Up: -1, Qt.Key_Tab: 1, Qt.Key_Backtab: -1,
                     Qt.Key_PageDown: 8, Qt.Key_PageUp: -8}
            if key in steps:
                n = self.list.count()
                if n:
                    step = steps[key]
                    row = self.list.currentRow() + step
                    self.list.setCurrentRow(row % n if abs(step) == 1 else max(0, min(n - 1, row)))
                return True
            if key in (Qt.Key_Return, Qt.Key_Enter):
                if self._debounce.isActive():      # Enter pressed before the debounce fired
                    self._debounce.stop()
                    self._search()
                self._activate(bool(event.modifiers() & Qt.ControlModifier))
                return True
            # a letter that is typed stays in the field, even if the palette key is a single letter
            typed = bool(event.text()) and event.text().isprintable() and not event.modifiers() & (
                Qt.ControlModifier | Qt.AltModifier | Qt.MetaModifier)
            if key == Qt.Key_Escape or (not typed and manager().matches(event, "palette")):
                self.close_palette()
                return True
        elif obj is self.input and event.type() == QEvent.ShortcutOverride:
            # keep window shortcuts (Space, Escape, F11…) away while typing
            event.accept()
            return True
        elif obj is self.parentWidget() and event.type() == QEvent.Resize and self.isVisible():
            self._fit()
        elif obj is self.parentWidget() and event.type() == QEvent.Hide and not event.spontaneous() \
                and not self.isHidden():
            self.close_palette()          # else it would reappear, outdated, with the window
        return False

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.LeftButton and not self.box.geometry().contains(event.position().toPoint()):
            self.close_palette()

    def paintEvent(self, event) -> None:
        p = QPainter(self)
        p.fillRect(self.rect(), QColor(0, 0, 0, 130 if styles.current()["dark"] else 70))
        p.setRenderHint(QPainter.Antialiasing)
        p.setPen(Qt.NoPen)
        box = QRectF(self.box.geometry())
        for i in range(12):
            p.setBrush(QColor(0, 0, 0, 9))
            g = 24 - i * 2
            p.drawRoundedRect(box.adjusted(-g, -g + 8, g, g + 8), 16 + g, 16 + g)
        p.setPen(QPen(styles.rgba(styles.current()["accent"], 0.35), 1))
        p.setBrush(Qt.NoBrush)
        p.drawRoundedRect(box.adjusted(-1, -1, 1, 1), 17, 17)
