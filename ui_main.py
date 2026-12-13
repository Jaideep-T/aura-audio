"""Main window: header, navigation rail, side panels and playlist tabs.

Start: the window is built and shown first; _deferred_init() does the rest 50 ms later.
Dialogs, the stage, the equalizer panel, Insights and the less used side panels are
imported and built when they are opened for the first time.
"""
from __future__ import annotations

import ctypes
import json
import logging
import math
import os
import random
import re
import subprocess
import sys
import time
from ctypes import wintypes
from functools import lru_cache
from typing import TYPE_CHECKING

from PySide6.QtCore import (QAbstractAnimation, QAbstractNativeEventFilter, QAbstractTableModel, QByteArray, QDir,
                            QEvent, QEventLoop, QFile, QItemSelectionModel, QMimeData, QModelIndex, QPoint, QRect,
                            QRectF, QSize, QStandardPaths, Qt, QTimer, QUrl, Signal)
from PySide6.QtGui import (QAction, QActionGroup, QColor, QDesktopServices, QFont,
                           QFontMetrics, QPainter, QPixmap, QStandardItem, QStandardItemModel)
from PySide6.QtWidgets import (QAbstractItemView, QApplication, QComboBox, QDialog, QFileDialog,
                               QFileSystemModel, QFormLayout, QFrame, QGridLayout, QHBoxLayout, QHeaderView,
                               QInputDialog, QLabel, QLineEdit, QListWidget, QListWidgetItem, QMainWindow, QMenu,
                               QMenuBar, QMessageBox, QPushButton, QSplitter,
                               QStackedWidget, QStyledItemDelegate,
                               QSystemTrayIcon, QTableView, QTabWidget, QTreeView,
                               QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget)

import audio_devices
import automix
import dsp
import styles
from audio_engine import AudioEngine, analyze_waveform
from brand import APP_NAME
from database import Database
from icon_generator import app_icon
from lazyload import preload
from lyrics_and_meta import Scrobbler, fetch_cover_art, run_async
from playlist_io import (PLAYLIST_EXTS, PLAYLIST_FILTER, is_url, log_name, read_playlist,
                         write_playlist)
from scanner import LibraryScanner, is_under
from shortcuts import manager, protect_typing
from subsonic_client import SubsonicClient, radio_item, resolve_stream_url
from tagging import AUDIO_EXTS, is_audio_file, read_file
from ui_context_lyrics import ContextPanel
from ui_shell import FilterRow, NowPlayingHeader, TopBar
from ui_widgets import (VIS_ICONS, VIS_MODES, AccentProgressBar, ElidedLabel, IconButton, Menu,
                        NavRail, Segmented, ViewTips, WelcomeCard, accept_copy, dropped_paths,
                        hide_tip, is_droppable, paint_drop_frame, scroll_page, scroll_smoothly, show_tip)

if TYPE_CHECKING:       # imported where they are first used
    from ui_album_grid import Album, AlbumGrid, AlbumPreview
    from ui_command_palette import CommandPalette
    from ui_equalizer import StudioPanel
    from ui_insights import InsightsPage
    from ui_miniplayer import MiniPlayer
    from ui_stage import StageWindow

log = logging.getLogger(__name__)
# what the first click needs; loaded in the background as soon as the window is open
PRELOAD = ["numpy", "mutagen", "PIL.Image", "PIL.JpegImagePlugin", "PIL.PngImagePlugin", "av", "cover_art",
           "PySide6.QtMultimedia", "requests", "ui_album_grid", "ui_command_palette", "ui_equalizer", "ui_stage", "ui_insights",
           "ui_settings", "ui_shortcuts", "ui_miniplayer", "ui_tag_editor", "ui_cover_manager", "ui_smart_playlist"]

COLUMNS = [("num", "#"), ("title", "Title"), ("artist", "Artist"), ("album", "Album"),
           ("albumartist", "Album Artist"), ("track", "Track"), ("year", "Year"),
           ("genre", "Genre"), ("duration", "Duration"), ("format", "Format"),
           ("bitrate", "Bitrate"), ("samplerate", "Sample Rate"), ("playcount", "Play Count"),
           ("rating", "Rating"), ("path", "File Path")]
COL = {k: i for i, (k, _) in enumerate(COLUMNS)}
DEFAULT_WIDTHS = {"num": 46, "title": 240, "artist": 160, "album": 180, "albumartist": 150,
                  "track": 50, "year": 55, "genre": 100, "duration": 70, "format": 70,
                  "bitrate": 80, "samplerate": 100, "playcount": 90, "rating": 90, "path": 320}
NUMERIC = {"track", "year", "duration", "bitrate", "samplerate", "playcount", "rating"}
RIGHT_ALIGNED = (NUMERIC | {"num"}) - {"rating"}
ROW_HEIGHT, STAR_W = 32, 16
MIME_ROWS = "application/x-auraplay-rows"
REPEAT_OFF, REPEAT_TRACK, REPEAT_PLAYLIST, REPEAT_STOP_AFTER = range(4)
REPEAT_NAMES = ["Repeat: Off", "Repeat: Track", "Repeat: Playlist", "Stop After Current Track"]
REPEAT_ICONS = ["repeatoff", "repeat1", "repeat", "stopafter"]
SETTLED_MS = 1500           # a track that is skipped within this time is not announced
VK_MEDIA = {0xB3: "playpause", 0xB0: "next", 0xB1: "prev", 0xB2: "stop"}


# ===================================================================== helpers
def build_items(db: Database, paths: list[str]) -> list[dict]:
    """Expand files/folders/playlists/URLs into playlist item dicts (worker thread)."""
    files: list[str] = []
    extra: dict[str, dict] = {}
    for p in paths:
        if is_url(p):
            files.append(p)
            continue
        p = os.path.normpath(p)
        if os.path.isdir(p):
            for cur, dirs, names in os.walk(p):
                dirs.sort(key=str.lower)
                for n in sorted(names, key=str.lower):
                    if is_audio_file(n):
                        files.append(os.path.join(cur, n))
        elif p.lower().endswith(PLAYLIST_EXTS):
            try:
                for e in read_playlist(p):
                    files.append(e["path"])
                    extra.setdefault(e["path"], e)
            except Exception as exc:
                log.warning("Cannot read playlist %s: %s", p, exc)
        elif is_audio_file(p):
            files.append(p)
    lib = db.get_tracks([f for f in files if not is_url(f)])
    items = []
    for f in files:
        if f in lib:
            items.append(dict(lib[f]))
        elif is_url(f):
            base = dict(extra.get(f) or {})
            base["path"] = f
            base.setdefault("title", f)
            base.setdefault("format", "Stream")
            items.append(base)
        elif os.path.isfile(f):
            row = read_file(f)
            row.pop("_rating_tag", None)
            items.append(row)
        elif f in extra:
            row = dict(extra[f])
            row["_failed"] = True
            items.append(row)
    return items


def open_in_explorer(path: str) -> None:
    if is_url(path):
        QDesktopServices.openUrl(QUrl(path))
        return
    if sys.platform == "win32":
        subprocess.Popen(f'explorer /select,"{os.path.normpath(path)}"')
    else:
        QDesktopServices.openUrl(QUrl.fromLocalFile(os.path.dirname(path)))


QUERY_FIELDS = {"artist", "album", "genre", "format", "title", "year", "albumartist", "path"}
_QUERY_TOKEN = re.compile(r'(?:(\w+):)?(?:"([^"]*)"?|(\S+))')


def parse_query(text: str) -> tuple[list[tuple[str, str]], list[str]]:
    """Split 'artist:"Miles Davis" blue' into ([("artist", "miles davis")], ["blue"]).

    Not shlex: titles contain apostrophes and paths contain backslashes."""
    filters, words = [], []
    for field, quoted, bare in _QUERY_TOKEN.findall(text):
        value = (quoted or bare).lower()
        if field.lower() in QUERY_FIELDS:
            if value:
                filters.append((field.lower(), value))
        elif field:
            words.append(f"{field.lower()}:{value}")
        elif value and not (value.endswith(":") and value[:-1] in QUERY_FIELDS):
            words.append(value)
    return filters, words


def display_path(path: str) -> str:
    """Path for the screen; login tokens in stream URLs are masked."""
    return re.sub(r"([?&](t|s|p)=)[^&]+", r"\1•••", path) if is_url(path) else path


def track_matches(t: dict, filters, words) -> bool:
    for field, value in filters:
        if value not in str(t.get(field) or "").lower():
            return False
    if words:
        hay = " ".join(str(t.get(k) or "") for k in ("title", "artist", "album", "albumartist", "genre")).lower()
        return all(w in hay for w in words)
    return True


# ================================================================ playlist model
class PlaylistModel(QAbstractTableModel):
    changed = Signal()
    ratingChanged = Signal(str, int)
    ROLES = {Qt.DisplayRole, Qt.FontRole, Qt.DecorationRole, Qt.ForegroundRole, Qt.TextAlignmentRole,
             Qt.UserRole}       # no ToolTipRole: see PlaylistView.viewportEvent

    def __init__(self, name: str, pid: int | None = None, smart_id: int | None = None, parent=None):
        super().__init__(parent)
        self.name = name
        self.pid = pid
        self.smart_id = smart_id
        self.items: list[dict] = []
        self.playing: dict | None = None
        self._bold = QFont()
        self._bold.setBold(True)

    # --- basic model API
    def rowCount(self, parent=QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self.items)

    def columnCount(self, parent=QModelIndex()) -> int:
        return 0 if parent.isValid() else len(COLUMNS)

    def headerData(self, section, orientation, role=Qt.DisplayRole):
        if orientation == Qt.Horizontal and role == Qt.DisplayRole:
            return COLUMNS[section][1]
        if orientation == Qt.Horizontal and role == Qt.TextAlignmentRole \
                and COLUMNS[section][0] in RIGHT_ALIGNED:
            return int(Qt.AlignRight | Qt.AlignVCenter)      # above the numbers, not beside them
        return None

    def flags(self, index):
        f = Qt.ItemIsEnabled | Qt.ItemIsSelectable | Qt.ItemIsDragEnabled
        if not index.isValid():
            return f | Qt.ItemIsDropEnabled
        if COLUMNS[index.column()][0] == "rating":
            f |= Qt.ItemIsEditable
        return f

    def text(self, row: int, item: dict, key: str) -> str:
        """What the table shows for one field."""
        if key == "num":             # the playing row shows the play icon instead
            return "" if item is self.playing else str(row + 1)
        v = item.get(key)
        if key == "duration":
            return styles.fmt_time(v) if v else ("∞" if is_url(item.get("path", "")) else "")
        if key == "bitrate":
            return f"{v} kbps" if v else ""
        if key == "samplerate":
            return f"{v / 1000:g} kHz" if v else ""
        if key in ("track", "year", "playcount"):
            return str(v) if v else ""
        if key == "path":
            return display_path(str(v or ""))
        return "" if v is None else str(v)

    def data(self, index, role=Qt.DisplayRole):
        if role not in self.ROLES or not index.isValid():
            return None
        item = self.items[index.row()]
        key = COLUMNS[index.column()][0]
        if role == Qt.DisplayRole:
            return int(item.get(key) or 0) if key == "rating" else self.text(index.row(), item, key)
        if role == Qt.FontRole:
            return self._bold if item is self.playing else None
        if role == Qt.DecorationRole:
            if key == "num" and item is self.playing:
                return styles.make_icon("play", styles.current()["accent"], 32)
        elif role == Qt.ForegroundRole:
            if item.get("_failed"):
                return QColor(styles.current()["dim"])
            if item is self.playing:
                return QColor(styles.current()["accent2"])
        elif role == Qt.TextAlignmentRole:
            if key in RIGHT_ALIGNED:
                return int(Qt.AlignRight | Qt.AlignVCenter)
        elif role == Qt.UserRole:
            return item
        return None

    def setData(self, index, value, role=Qt.EditRole):
        if index.isValid() and COLUMNS[index.column()][0] == "rating":
            item = self.items[index.row()]
            item["rating"] = int(value)
            self.dataChanged.emit(index, index)
            self.ratingChanged.emit(item["path"], int(value))
            self.changed.emit()
            return True
        return False

    def sort(self, column, order=Qt.AscendingOrder):
        if column < 0 or column >= len(COLUMNS):
            return
        key = COLUMNS[column][0]
        if key == "num":
            return

        def sort_key(it):
            v = it.get(key)
            if key in NUMERIC:
                try:
                    return (0, float(v or 0))
                except (TypeError, ValueError):
                    return (0, 0.0)
            return (0, str(v or "").lower())

        self._reorder(sorted(self.items, key=sort_key, reverse=(order == Qt.DescendingOrder)))

    def _reorder(self, new_order: list[dict]) -> None:
        """Same rows in a new order; selection and current row follow their tracks."""
        self.layoutAboutToBeChanged.emit()
        old = self.persistentIndexList()
        tracks = [self.items[i.row()] for i in old]
        self.items[:] = new_order
        row_by_id = {id(it): r for r, it in enumerate(self.items)} if old else {}
        self.changePersistentIndexList(
            old, [self.index(row_by_id[id(t)], i.column()) for t, i in zip(tracks, old)])
        self.layoutChanged.emit()
        self.changed.emit()

    # --- drag & drop
    def supportedDropActions(self):
        return Qt.CopyAction | Qt.MoveAction

    def supportedDragActions(self):
        # Copy only: the drag carries real file URLs, and a Move drop onto an
        # Explorer folder would move the user's music files.
        return Qt.CopyAction

    def mimeTypes(self):
        return [MIME_ROWS, "text/uri-list"]

    def mimeData(self, indexes):
        rows = sorted({i.row() for i in indexes})
        mime = QMimeData()
        mime.setData(MIME_ROWS, QByteArray(json.dumps(
            {"pid": os.getpid(), "model": id(self), "rows": rows}).encode()))
        urls = []
        for r in rows:
            p = self.items[r]["path"]
            urls.append(QUrl(p) if is_url(p) else QUrl.fromLocalFile(p))
        mime.setUrls(urls)
        return mime

    # --- mutation helpers
    def row_of(self, item: dict | None) -> int:
        if item is None:
            return -1
        for i, it in enumerate(self.items):
            if it is item:
                return i
        return -1

    def insert_items(self, row: int, items: list[dict]) -> list[dict]:
        if row < 0 or row > len(self.items):
            row = len(self.items)
        new = [dict(i) for i in items]
        if not new:
            return []
        self.beginInsertRows(QModelIndex(), row, row + len(new) - 1)
        self.items[row:row] = new
        self.endInsertRows()
        self.changed.emit()
        return new

    def remove_rows(self, rows: list[int]) -> None:
        rows = sorted({r for r in rows if 0 <= r < len(self.items)}, reverse=True)
        i = 0
        while i < len(rows):      # one notification per contiguous block
            last = first = rows[i]
            i += 1
            while i < len(rows) and rows[i] == first - 1:
                first = rows[i]
                i += 1
            self.beginRemoveRows(QModelIndex(), first, last)
            del self.items[first:last + 1]
            self.endRemoveRows()
        self.changed.emit()

    def move_rows(self, rows: list[int], dest: int) -> list[dict]:
        rows = sorted(set(r for r in rows if 0 <= r < len(self.items)))
        picked = set(rows)
        moving = [self.items[r] for r in rows]
        rest = [it for r, it in enumerate(self.items) if r not in picked]
        dest = max(0, min(len(rest), dest - sum(1 for r in rows if r < dest)))
        self._reorder(rest[:dest] + moving + rest[dest:])
        return moving

    def clear(self) -> None:
        self.beginResetModel()
        self.items = []
        self.playing = None
        self.endResetModel()
        self.changed.emit()

    def set_items(self, items: list[dict]) -> None:
        self.beginResetModel()
        self.items = [dict(i) for i in items]
        self.playing = None
        self.endResetModel()

    def set_playing(self, item: dict | None) -> None:
        old = self.row_of(self.playing)
        self.playing = item
        for r in (old, self.row_of(item)):
            if r >= 0:
                self.dataChanged.emit(self.index(r, 0), self.index(r, len(COLUMNS) - 1))

    def refresh_item(self, item: dict) -> None:
        r = self.row_of(item)
        if r >= 0:
            self.dataChanged.emit(self.index(r, 0), self.index(r, len(COLUMNS) - 1))

    def refresh_all(self) -> None:
        if self.items:
            self.dataChanged.emit(self.index(0, 0), self.index(len(self.items) - 1, len(COLUMNS) - 1))


def star_strip(rating: int, dpr: float) -> QPixmap:
    """The five stars of a rating as one picture: ten polygons per row are slow to draw."""
    c = styles.current()
    return _star_strip(max(0, min(5, rating)), dpr, "#f5b301" if c["dark"] else "#a06a00", c["dim"])


@lru_cache(maxsize=64)
def _star_strip(rating: int, dpr: float, full: str, empty: str) -> QPixmap:
    pm = QPixmap(math.ceil(STAR_W * 5 * dpr), math.ceil(STAR_W * dpr))
    pm.setDevicePixelRatio(dpr)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing)
    for i in range(5):
        on = i < rating
        styles.draw_icon(p, "star" if on else "star_empty", QRectF(i * STAR_W + 0.5, 0.5, STAR_W - 1, STAR_W - 1),
                         full if on else empty)
    p.end()
    return pm


class StarDelegate(QStyledItemDelegate):
    """Clicks on the stars.  PlaylistView paints them; paint() only serves drag pictures."""
    STAR_W = STAR_W

    def paint(self, painter, option, index):
        strip = star_strip(int(index.data(Qt.DisplayRole) or 0), painter.device().devicePixelRatioF())
        painter.save()
        painter.setClipRect(option.rect)         # a narrow column must not spill into the next one
        painter.drawPixmap(option.rect.x() + 4, option.rect.center().y() - STAR_W // 2, strip)
        painter.restore()

    def editorEvent(self, event, model, option, index):
        if event.type() == QEvent.MouseButtonRelease and event.button() == Qt.LeftButton:
            x = event.position().x() - option.rect.x() - 4
            if 0 <= x <= self.STAR_W * 5:
                n = min(5, int(x // self.STAR_W) + 1)
                current = int(index.data(Qt.DisplayRole) or 0)
                model.setData(index, 0 if n == current else n, Qt.EditRole)
                return True
        if event.type() in (QEvent.MouseButtonPress, QEvent.MouseButtonDblClick):
            return event.type() == QEvent.MouseButtonDblClick
        return False

    def createEditor(self, parent, option, index):
        return None

    def sizeHint(self, option, index):
        return QSize(self.STAR_W * 5 + 8, 20)


class PlaylistView(QTableView):
    pathsDropped = Signal(object, list, int)   # view, paths, row
    rowsCopied = Signal(object, list, int)      # view, items, row
    playRequested = Signal(object, int)
    deleteRequested = Signal(object)

    registry: dict[int, PlaylistModel] = {}

    def __init__(self, model: PlaylistModel, parent=None):
        super().__init__(parent)
        PlaylistView.registry[id(model)] = model
        self.setModel(model)
        self.setItemDelegateForColumn(COL["rating"], StarDelegate(self))
        self.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.setDragEnabled(True)
        self.setAcceptDrops(True)
        self.setDropIndicatorShown(False)      # painted below: Qt marks a single cell, not the row
        self.setDragDropMode(QAbstractItemView.DragDrop)
        self.setDefaultDropAction(Qt.CopyAction)
        self.setAlternatingRowColors(False)
        self.setShowGrid(False)
        self.setWordWrap(False)
        self.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.setContextMenuPolicy(Qt.CustomContextMenu)
        rows = self.verticalHeader()
        rows.setVisible(False)
        rows.setSectionResizeMode(QHeaderView.Fixed)      # no row is ever measured
        rows.setDefaultSectionSize(ROW_HEIGHT)
        # Qt only moves the pixels it has and paints the new strip while scrolling if the
        # viewport promises to fill its background itself; otherwise every step paints it all.
        self.viewport().setAttribute(Qt.WA_OpaquePaintEvent)
        self.viewport().setCursor(Qt.CursorShape.ArrowCursor)     # never what a neighbour has set
        self.filtered = False       # rows are currently hidden by the playlist filter
        self._drop_hot = False      # something that can be added is dragged over the view
        self._drop_at: int | None = None
        self._hover_y = -1          # the whole row lights up under the mouse, as it is selected whole
        self._lit = -1              # the row that is painted highlighted
        self._elided: dict[tuple, str] = {}        # (text, width, bold) -> what fits
        self._elided_for: tuple = ()
        self.setObjectName("Tracks")
        self.setProperty("rowsOnly", True)          # shortcuts.FocusGuard: Left and Right are free
        scroll_smoothly(self)
        for bar in (self.verticalScrollBar(), self.horizontalScrollBar()):
            bar.valueChanged.connect(self._scrolled)
        h = self.horizontalHeader()
        h.setDefaultAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        h.setSectionsMovable(True)
        h.setMinimumSectionSize(28)
        h.setHighlightSections(False)
        h.setStretchLastSection(False)
        h.setContextMenuPolicy(Qt.CustomContextMenu)
        h.setSortIndicator(-1, Qt.AscendingOrder)
        self.setSortingEnabled(True)
        self.doubleClicked.connect(lambda idx: self.playRequested.emit(self, idx.row()))
        model.rowsInserted.connect(self._unsorted)
        model.modelReset.connect(self._unsorted)

    def _scrolled(self, _value: int) -> None:
        """Scrolling moves the painted pixels: the drop frame and the hover must not move along."""
        hide_tip()
        if self._drop_hot:
            self.viewport().update()
        else:
            self._light(self._hover_row())

    def viewportEvent(self, event) -> bool:
        kind = event.type()
        if kind in (QEvent.HoverEnter, QEvent.HoverMove):
            self._set_hover(int(event.position().y()))
        elif kind in (QEvent.HoverLeave, QEvent.Leave):
            self._set_hover(-1)
        elif kind == QEvent.ToolTip:
            index = self.indexAt(event.pos())
            return show_tip(event, self.viewport(), self._cut_text(index), self.visualRect(index))
        return super().viewportEvent(event)

    def _cut_text(self, index: QModelIndex) -> str | None:
        """The whole text of a cell that has no room for it."""
        if not index.isValid() or COLUMNS[index.column()][0] in ("num", "rating"):
            return None
        item = self.pmodel.items[index.row()]
        text = styles.one_line(self.pmodel.text(index.row(), item, COLUMNS[index.column()][0]))
        font = QFont(self.font())
        font.setBold(item is self.pmodel.playing)
        room = self.horizontalHeader().sectionSize(index.column()) - 16
        return text if QFontMetrics(font).horizontalAdvance(text) > room else None

    def _set_hover(self, y: int) -> None:
        self._hover_y = y
        self._light(self._hover_row())

    def _light(self, row: int) -> None:
        """Highlight *row* and repaint nothing but the two rows this concerns."""
        if row == self._lit:
            return
        old, self._lit = self._lit, row
        for r in (old, row):
            if 0 <= r < len(self.pmodel.items):
                self.viewport().update(0, self.rowViewportPosition(r), self.viewport().width(), self.rowHeight(r))

    def _hover_row(self) -> int:
        return self.rowAt(self._hover_y) if self._hover_y >= 0 else -1

    def _unsorted(self, *_args) -> None:
        """New or moved rows break the sort order: do not go on claiming it."""
        h = self.horizontalHeader()
        if h.sortIndicatorSection() >= 0:
            h.setSortIndicator(-1, Qt.AscendingOrder)

    @property
    def pmodel(self) -> PlaylistModel:
        return self.model()

    def selected_rows(self) -> list[int]:
        return sorted({i.row() for i in self.selectionModel().selectedRows()})

    def selected_items(self) -> list[dict]:
        return [self.pmodel.items[r] for r in self.selected_rows()]

    def paintEvent(self, event):
        """Paint the exposed rows in one go.

        Qt's own loop asks the model about six times per cell, 2800 calls for a
        maximized window: 60 ms.  This takes a tenth of that and looks the same."""
        c = styles.current()
        p = QPainter(self.viewport())
        self._lit = -1 if self._drop_hot else self._hover_row()
        panel = QColor(c["panel"])
        for area in event.region():          # usually the strip that scrolled into view
            p.setClipRect(area)
            p.fillRect(area, panel)          # the viewport is opaque: see __init__
            self._paint_rows(p, area, c)
        p.setClipping(False)
        self._paint_hints(p, c)

    def _paint_rows(self, p: QPainter, area: QRect, c: dict) -> None:
        model, header = self.pmodel, self.horizontalHeader()
        row = self.rowAt(area.top())
        if row < 0:
            return
        cells = []
        for col, (key, _) in enumerate(COLUMNS):
            x, w = header.sectionViewportPosition(col), header.sectionSize(col)
            if w > 0 and x <= area.right() and x + w > area.left():       # hidden ones have no size
                side = Qt.AlignRight if key in RIGHT_ALIGNED else Qt.AlignLeft
                cells.append((col, key, x, w, int(side | Qt.AlignVCenter | Qt.TextSingleLine)))
        normal, bold = QFont(self.font()), QFont(self.font())
        bold.setBold(True)
        metrics = {False: QFontMetrics(normal), True: QFontMetrics(bold)}
        dpr = self.devicePixelRatioF()
        if self._elided_for != (normal.key(), dpr) or len(self._elided) > 20000:
            self._elided, self._elided_for = {}, (normal.key(), dpr)
        text, dim, playing = QColor(c["text"]), QColor(c["dim"]), QColor(c["accent2"])
        selected, hover = QColor(c["sel"]), styles.rgba(c["text"], 0.055)
        is_selected, width = self.selectionModel().isSelected, self.viewport().width()
        while row >= 0:
            y, h = self.rowViewportPosition(row), self.rowHeight(row)
            if y > area.bottom():
                break
            item = model.items[row]
            now = item is model.playing
            if is_selected(model.index(row, 0)):
                p.fillRect(0, y, width, h, selected)
            if row == self._lit:
                p.fillRect(0, y, width, h, hover)
            p.setPen(dim if item.get("_failed") else playing if now else text)
            p.setFont(bold if now else normal)
            for col, key, x, w, align in cells:
                if key == "rating":
                    stars = star_strip(int(item.get("rating") or 0), dpr)
                    p.drawPixmap(QRectF(x + 4, y + (h - STAR_W) // 2, min(STAR_W * 5, w - 4), STAR_W), stars,
                                 QRectF(0, 0, min(STAR_W * 5, w - 4) * dpr, STAR_W * dpr))
                    continue
                if key == "num" and now:
                    styles.draw_icon(p, "play", QRectF(x + w - 22, y + (h - 14) / 2, 14, 14), c["accent"])
                    continue
                label = model.text(row, item, key)
                if not label:
                    continue
                w -= 16
                wanted = (label, w, now)
                short = self._elided.get(wanted)
                if short is None:
                    short = self._elided[wanted] = metrics[now].elidedText(styles.one_line(label),
                                                                          Qt.ElideRight, w)
                p.drawText(x + 8, y, w, h, align, short)
            row = self.rowAt(y + h)

    def _paint_hints(self, p: QPainter, c: dict) -> None:
        hint = ""
        if not self.pmodel.items:
            keys = manager().text("palette")
            hint = "" if self._drop_hot else ("This playlist is empty.\n\nDouble-click something in the Library"
                                              + (f", drop files here, or press {keys}." if keys else " or drop files here."))
        elif self.filtered and self.rowAt(0) < 0:
            hint = "No track in this playlist matches the filter."
        area = QRectF(self.viewport().rect())
        if hint:
            p.setPen(QColor(c["dim"]))
            p.setFont(styles.ui_font(11))
            p.drawText(area.adjusted(20, 0, -20, 0), int(Qt.AlignCenter | Qt.TextWordWrap), hint)
        if self._drop_hot:
            paint_drop_frame(p, area)
            if not self.pmodel.items:
                p.setPen(QColor(c["text"]))
                p.setFont(styles.ui_font(13, 600))
                p.drawText(area, Qt.AlignCenter, "Drop to add to this playlist")
            elif self._drop_at is not None:
                y = min(max(self._row_y(self._drop_at), 1.0), area.height() - 2.0)
                p.setRenderHint(QPainter.Antialiasing)
                p.setPen(Qt.NoPen)
                p.setBrush(QColor(c["accent"]))
                p.drawRoundedRect(QRectF(4, y - 1.5, area.width() - 8, 3), 1.5, 1.5)

    def _row_y(self, row: int) -> float:
        """Viewport position of the gap above *row*."""
        n = len(self.pmodel.items)
        if row < n:
            return float(self.rowViewportPosition(row))
        return float(self.rowViewportPosition(n - 1) + self.rowHeight(n - 1)) if n else 0.0

    def set_drop_hint(self, on: bool, row: int | None = None) -> None:
        if (on, row) != (self._drop_hot, self._drop_at):
            self._drop_hot, self._drop_at = on, row
            self.viewport().update()

    def keyPressEvent(self, event):
        if event.key() == Qt.Key_Delete:
            self.deleteRequested.emit(self)
            return
        if event.key() in (Qt.Key_Return, Qt.Key_Enter):
            rows = self.selected_rows()
            if rows:
                self.playRequested.emit(self, rows[0])
            return
        super().keyPressEvent(event)

    def dragEnterEvent(self, event):
        if event.mimeData().hasFormat(MIME_ROWS) or is_droppable(event.mimeData()):
            super().dragEnterEvent(event)       # starts the view's auto-scroll state
            accept_copy(event)
            self.set_drop_hint(True, self._drop_row(event.position().toPoint()))
        else:
            event.ignore()

    def dragMoveEvent(self, event):              # only arrives after an accepted dragEnterEvent
        super().dragMoveEvent(event)
        accept_copy(event)
        self.set_drop_hint(True, self._drop_row(event.position().toPoint()))

    def dragLeaveEvent(self, event):
        super().dragLeaveEvent(event)
        self.set_drop_hint(False)

    def _drop_row(self, pos: QPoint) -> int:
        idx = self.indexAt(pos)
        if not idx.isValid():
            return len(self.pmodel.items)
        rect = self.visualRect(idx)
        return idx.row() + (1 if pos.y() > rect.center().y() else 0)

    def _source_rows(self, mime: QMimeData) -> tuple[PlaylistModel | None, list[int]]:
        """The playlist and rows of a drag that started in this process."""
        try:
            info = json.loads(bytes(mime.data(MIME_ROWS)).decode())
            if info.get("pid") != os.getpid():
                return None, []
            return PlaylistView.registry.get(info["model"]), [int(r) for r in info["rows"]]
        except (ValueError, KeyError, TypeError, AttributeError):
            return None, []

    def dropEvent(self, event):
        mime = event.mimeData()
        row = self._drop_row(event.position().toPoint())
        self.stopAutoScroll()
        self.setState(QAbstractItemView.NoState)
        self.set_drop_hint(False)
        src, rows = self._source_rows(mime) if mime.hasFormat(MIME_ROWS) else (None, [])
        if src is not None:
            if src is self.pmodel:
                moved = self.pmodel.move_rows(rows, row)
                self._unsorted()
                self.clearSelection()
                for it in moved:
                    r = self.pmodel.row_of(it)
                    self.selectionModel().select(self.pmodel.index(r, 0),
                                                 QItemSelectionModel.Select | QItemSelectionModel.Rows)
            else:
                items = [src.items[r] for r in rows if 0 <= r < len(src.items)]
                self.rowsCopied.emit(self, items, row)
            accept_copy(event)
            return
        paths = dropped_paths(mime)
        if paths:
            accept_copy(event)
            self.pathsDropped.emit(self, paths, row)
        else:
            event.ignore()


# ==================================================================== panels
class SideTree(QTreeView):
    """Tree on a side card.  It fills its own background, so that Qt can move the
    painted rows while scrolling and only paints the new one."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setUniformRowHeights(True)
        self.viewport().setAttribute(Qt.WA_OpaquePaintEvent)
        self.viewport().setCursor(Qt.CursorShape.ArrowCursor)
        ViewTips(self)
        scroll_smoothly(self)

    def paintEvent(self, event):
        p = QPainter(self.viewport())
        for area in event.region():
            p.fillRect(area, QColor(styles.current()["panel"]))
        p.end()
        super().paintEvent(event)


class CollectionTree(SideTree):
    def __init__(self, panel: "CollectionPanel"):
        super().__init__()
        self.panel = panel
        self.setDragEnabled(True)
        self.setDragDropMode(QAbstractItemView.DragOnly)
        self.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.setHeaderHidden(True)
        self.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.setContextMenuPolicy(Qt.CustomContextMenu)

    def startDrag(self, actions):
        from ui_album_grid import drag_files
        drag_files(self, self.panel.selected_paths())


class CollectionPanel(QWidget):
    """The library as a tree or as a grid of album covers; one search for both."""
    addPaths = Signal(list, str)
    editTags = Signal(list)
    playAlbum = Signal(list)         # paths
    playTrack = Signal(str)
    fetchCovers = Signal(list)       # tracks
    VIEWS = [("list", "list", "List"), ("grid", "grid", "Album Grid")]
    GROUPINGS = [("artist_album", "Artist / Album"), ("albumartist_album", "Album Artist / Album"),
                 ("genre_artist_album", "Genre / Artist / Album"), ("year_album", "Year / Album"),
                 ("folder", "Folder View")]
    NODE = Qt.UserRole + 1           # number of a branch in self._nodes

    def __init__(self, db: Database, parent=None):
        super().__init__(parent)
        self.db = db
        self.tracks: list[dict] = []
        v = self._root = QVBoxLayout(self)
        v.setContentsMargins(6, 6, 6, 6)
        self.switch = Segmented(self.VIEWS)
        self.switch.set_current(db.get("library_view"))
        v.addWidget(self.switch)
        self.group_row = QWidget()               # the grid has an order of its own
        top = QHBoxLayout(self.group_row)
        top.setContentsMargins(0, 0, 0, 0)
        self.grouping = QComboBox()
        for key, label in self.GROUPINGS:
            self.grouping.addItem(label, key)
        idx = self.grouping.findData(db.get("grouping"))
        self.grouping.setCurrentIndex(max(0, idx))
        top.addWidget(QLabel("Group by:"))
        top.addWidget(self.grouping, 1)
        v.addWidget(self.group_row)
        self.search = QLineEdit()
        self.search.setPlaceholderText("Search the library…")
        self.search.setToolTip('Words, or fields: artist:"Miles Davis" format:flac genre:jazz')
        self.search.setClearButtonEnabled(True)
        self.search.setAcceptDrops(False)        # dropped files belong to the playlist
        v.addWidget(self.search)
        self.model = QStandardItemModel(self)
        self.tree = CollectionTree(self)
        self.tree.setModel(self.model)
        v.addWidget(self.tree, 1)
        self.grid: AlbumGrid | None = None       # made by the first look at it
        self.preview: AlbumPreview | None = None
        self._preview_next: Album | None = None
        self._preview_wait = QTimer(self)
        self._preview_wait.setSingleShot(True)
        self._preview_wait.timeout.connect(self._show_preview)
        self.count = QLabel()
        self.count.setObjectName("Dim")
        v.addWidget(self.count)
        self._generation = 0                     # of self.tracks
        self._albums: tuple[int, list] = (-1, [])      # for that generation
        self._shown_for: dict[str, tuple] = {}   # view -> what it was built for
        self._matches: list[dict] = []           # what the search has left
        self._built_mode = None                  # grouping and search state the tree shows now
        self._built_filtered = False
        self._opened: set[tuple] = set()         # expanded branches, kept across rebuilds
        self._nodes: list[tuple[dict, int]] = []      # branch number -> (its part of the library, depth)
        self._loaded: set[int] = set()           # branches whose items exist
        self._debounce = QTimer(self)
        self._debounce.setSingleShot(True)
        self._debounce.setInterval(250)
        self._debounce.timeout.connect(self.rebuild)
        self.search.textChanged.connect(lambda _t: self._debounce.start())
        self.grouping.currentIndexChanged.connect(self._grouping_changed)
        self.tree.doubleClicked.connect(self._double_clicked)
        self.tree.customContextMenuRequested.connect(self._menu)
        self.tree.expanded.connect(self._load)
        self.switch.changed.connect(self._view_changed)
        self._show_view(self.switch.current())

    def _grouping_changed(self) -> None:
        self.db.set("grouping", self.grouping.currentData())
        self.rebuild()

    # --- list or grid
    def _view_changed(self, view: str) -> None:
        self.db.set("library_view", view)
        self._show_view(view)
        if self._shown_for.get(view) != self._state(view):     # searched or scanned meanwhile
            self.rebuild()
        else:
            self._show_count()

    def _show_view(self, view: str) -> None:
        hide_tip()
        if view == "grid" and self.grid is None:
            self._make_grid()
        new, old = (self.grid, self.tree) if view == "grid" else (self.tree, self.grid)
        new.show()
        if old is not None:
            if old.hasFocus():              # else it goes to whatever comes next in the window
                new.setFocus()
            old.hide()
        self.group_row.setVisible(view == "list")
        if view == "list":
            self._close_preview()

    def _make_grid(self) -> None:
        from ui_album_grid import AlbumGrid, AlbumPreview
        self.grid, self.preview = AlbumGrid(), AlbumPreview()
        self.preview.hide()
        at = self._root.indexOf(self.count)
        self._root.insertWidget(at, self.grid, 1)
        self._root.insertWidget(at + 1, self.preview)
        self.grid.picked.connect(self._picked)
        self.grid.opened.connect(self._play_album)
        self.grid.customContextMenuRequested.connect(self._album_menu)
        self.preview.playAlbum.connect(self._play_album)
        self.preview.playTrack.connect(self.playTrack)
        self.preview.closed.connect(self._close_preview)
        self.preview.list.customContextMenuRequested.connect(
            lambda pos: self._track_menu(self.preview.list, self.preview.list.selected_paths(), pos))

    def _state(self, view: str) -> tuple:
        text = self.search.text().strip()
        return (self._generation, text, self.grouping.currentData()) if view == "list" else (self._generation, text)

    def refresh_covers(self) -> None:
        """Covers have changed on the disk."""
        if self.grid is not None:
            self.grid.thumbs.outdate()

    # --- the tracks of one album below the grid
    def _preview_height(self, album: "Album") -> int:
        return min(self.preview.wanted_height(album), max(130, int(self.height() * 0.40)))

    def _picked(self, album: "Album") -> None:
        """A single click.  If the list would cover the card that was clicked, it waits
        until no second click can follow: a double click must not land on the list."""
        self._preview_next = album
        bottom = self.grid.visualRect(self.grid.currentIndex()).bottom()
        space = self.grid.height() + (self.preview.height() if self.preview.isVisible() else 0)
        if bottom < space - self._preview_height(album) - 8:
            self._show_preview()
        else:
            self._preview_wait.start(QApplication.doubleClickInterval())

    def _show_preview(self) -> None:
        self._preview_wait.stop()
        album = self._preview_next
        if album is None or self.switch.current() != "grid":
            return
        searching = len(self._matches) != len(self.tracks)
        self.preview.show_album(album, {t["path"] for t in self._matches} if searching else set())
        self.preview.setFixedHeight(self._preview_height(album))
        self.preview.show()
        self._root.activate()
        row = self.grid.amodel.rows.get(album.key)
        if row is not None:
            self.grid.scrollTo(self.grid.amodel.index(row))

    def _close_preview(self) -> None:
        self._preview_wait.stop()
        self._preview_next = None
        if self.preview is not None:
            self.preview.hide()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if self.preview is not None and self.preview.isVisible():
            self.preview.setFixedHeight(self._preview_height(self.preview.album))

    def _play_album(self, album: "Album") -> None:
        self._preview_wait.stop()
        self.playAlbum.emit(album.paths())

    def _album_menu(self, pos) -> None:
        albums = self.grid.selected()
        if not albums:
            return
        paths = [p for a in albums for p in a.paths()]
        tracks = [dict(t, albumartist=a.artist) for a in albums for t in a.tracks]
        self._track_menu(self.grid, paths, pos, tracks)

    def _track_menu(self, view, paths: list[str], pos, albums: list[dict] | None = None) -> None:
        if not paths:
            return
        m = Menu(self)
        m.addAction("Play Now", lambda: self.playAlbum.emit(paths) if albums else self.playTrack.emit(paths[0]))
        m.addAction("Queue Next", lambda: self.addPaths.emit(paths, "queue_next"))
        m.addSeparator()
        m.addAction("Add to Playlist", lambda: self.addPaths.emit(paths, "append"))
        m.addAction("Open in New Playlist", lambda: self.addPaths.emit(paths, "new_tab"))
        m.addSeparator()
        m.addAction("Edit Tags…", lambda: self.editTags.emit(paths))
        if albums:
            m.addAction("Fetch Cover Art", lambda: self.fetchCovers.emit(albums))
        m.addSeparator()
        m.addAction("Open in File Explorer", lambda: open_in_explorer(paths[0]))
        m.run(view.viewport().mapToGlobal(pos))

    # --- content
    def reload(self) -> None:
        self.tracks = self.db.all_tracks()
        self._generation += 1
        self.refresh_covers()
        self.rebuild()

    def rebuild(self) -> None:
        self._debounce.stop()
        hide_tip()
        filters, words = parse_query(self.search.text())
        tracks = [t for t in self.tracks if track_matches(t, filters, words)] if filters or words else self.tracks
        view = self.switch.current()
        before, self._shown_for[view] = self._shown_for.get(view), self._state(view)
        self._matches = tracks
        if view == "grid":
            self.grid.set_albums(self._albums_with(tracks),
                                 keep=before is not None and before[1] == self._shown_for[view][1])
            album = self.preview.album if self.preview.isVisible() else None
            row = self.grid.amodel.rows.get(album.key) if album else None
            if row is not None:
                self._preview_next = self.grid.amodel.albums[row]      # its tracks may have changed
                self._show_preview()
            else:
                self._close_preview()
        else:
            self._build_tree(tracks, bool(filters or words))
        self._show_count()

    def _albums_with(self, tracks: list[dict]) -> list:
        """The albums that any of *tracks* belongs to, always whole: a search for a song
        finds its album, and playing that plays all of it."""
        if self._albums[0] != self._generation:
            from ui_album_grid import group_albums
            self._albums = (self._generation, group_albums(self.tracks))
        if len(tracks) == len(self.tracks):
            return self._albums[1]
        found = {t["path"] for t in tracks}
        return [a for a in self._albums[1] if any(t["path"] in found for t in a.tracks)]

    def _show_count(self) -> None:
        tracks = self._matches
        total = sum(float(t.get("duration") or 0) for t in tracks)
        songs = f"{len(tracks):,} track{'' if len(tracks) == 1 else 's'}"
        text = f"{songs} • {total / 3600:.1f} h"
        if self.switch.current() == "grid":
            albums = len(self.grid.amodel.albums)
            text = f"{albums:,} album{'' if albums == 1 else 's'} • {songs}"
            text += " found" if len(tracks) != len(self.tracks) else ""
        elif len(tracks) != len(self.tracks):
            text += f" (of {len(self.tracks):,})"
        self.count.setText(text)

    def _build_tree(self, tracks: list[dict], filtered: bool) -> None:
        mode = self.grouping.currentData()
        keep = mode == self._built_mode and not self._built_filtered
        if keep:
            self._opened = self._expanded()
        elif mode != self._built_mode:
            self._opened = set()
        scroll = self.tree.verticalScrollBar().value() if keep else 0
        self.tree.setUpdatesEnabled(False)
        self.model.clear()
        self._nodes, self._loaded = [], set()
        self._built_mode, self._built_filtered = mode, filtered
        root = self._folder_tree(tracks) if mode == "folder" else self._group_tree(tracks, mode)
        for item in self._child_items(root, 0):
            self.model.appendRow(item)
        if not self._built_filtered:
            self._expand(self._opened)
        elif len(tracks) <= 300:
            self._expand_all(self.model.invisibleRootItem())
        else:
            self._expand_all(self.model.invisibleRootItem(), deep=False)
        self.tree.setUpdatesEnabled(True)
        if scroll and not self._built_filtered:
            self.tree.doItemsLayout()
            self.tree.verticalScrollBar().setValue(scroll)

    # The library is grouped into nested dicts: {label or (album, year): node, None: [tracks]}.
    # Tree items exist only for the branches that have been opened.
    def _group_tree(self, tracks: list[dict], mode: str) -> dict:
        def album_key(t):
            return (t.get("album") or "Unknown Album", int(t.get("year") or 0))

        def artist_of(t, use_aa):
            if use_aa:
                return t.get("albumartist") or t.get("artist") or "Unknown Artist"
            return t.get("artist") or "Unknown Artist"

        tree: dict = {}
        for t in tracks:
            if mode == "artist_album":
                keys = [artist_of(t, False), album_key(t)]
            elif mode == "albumartist_album":
                keys = [artist_of(t, True), album_key(t)]
            elif mode == "genre_artist_album":
                keys = [t.get("genre") or "Unknown Genre", artist_of(t, True), album_key(t)]
            else:
                keys = [str(t.get("year") or "Unknown Year"), (t.get("album") or "Unknown Album", 0)]
            node = tree
            for k in keys:
                node = node.setdefault(k, {})
            node.setdefault(None, []).append(t)
        return tree

    def _folder_tree(self, tracks: list[dict]) -> dict:
        roots = sorted((os.path.normpath(f) for f in self.db.get("library_folders") or []),
                       key=len, reverse=True)
        tree: dict = {}
        for t in tracks:
            d = os.path.dirname(t["path"])
            base = next((r for r in roots if d == r or d.startswith(os.path.join(r, ""))), None)
            if base is None:
                parts = [p for p in d.replace("\\", "/").split("/") if p]
            else:
                rel = os.path.relpath(d, base)
                parts = [os.path.basename(base) or base] + ([] if rel == "." else rel.replace("\\", "/").split("/"))
            node = tree
            for part in parts:
                node = node.setdefault(part, {})
            node.setdefault(None, []).append(t)
        return tree

    def _ordered(self, node: dict) -> tuple[list, list[dict]]:
        """Branches and tracks directly inside *node*, in display order."""
        if self._built_mode == "folder":
            return (sorted((k for k in node if k is not None), key=str.lower),
                    sorted(node.get(None, []), key=lambda t: os.path.basename(t["path"]).lower()))
        return (sorted((k for k in node if k is not None),
                       key=lambda k: (k[1], k[0].lower()) if isinstance(k, tuple) else (0, str(k).lower())),
                sorted(node.get(None, []), key=lambda t: (int(t.get("disc") or 0), int(t.get("track") or 0),
                                                          (t.get("title") or "").lower())))

    def _child_items(self, node: dict, depth: int) -> list[QStandardItem]:
        folder = self._built_mode == "folder"
        branches, leaves = self._ordered(node)
        out = []
        for k in branches:
            label = k if not isinstance(k, tuple) else f"{k[0]} ({k[1]})" if k[1] else k[0]
            item = QStandardItem(label if folder else styles.one_line(label))
            if not folder:
                f = item.font()
                f.setBold(depth == 0)
                item.setFont(f)
            item.setData(len(self._nodes), self.NODE)
            self._nodes.append((node[k], depth + 1))
            item.appendRow(QStandardItem())          # gives it an arrow; _load() replaces it
            out.append(item)
        show_artist = self._built_mode == "year_album" or len({t.get("artist") for t in leaves}) > 1
        for t in leaves:
            if folder:
                leaf = QStandardItem(os.path.basename(t["path"]))
                leaf.setData(t["path"], Qt.UserRole)
            else:
                leaf = self._leaf(t, show_artist)
            out.append(leaf)
        return out

    def _load(self, index: QModelIndex) -> None:
        """Create the children of a branch when it is opened for the first time."""
        item = self.model.itemFromIndex(index)
        node_id = item.data(self.NODE) if item is not None else None
        if node_id is None or node_id in self._loaded:
            return
        self._loaded.add(node_id)
        children = self._child_items(*self._nodes[node_id])
        item.setRowCount(0)
        for child in children:
            item.appendRow(child)

    def _expanded(self) -> set[tuple]:
        """Open branches as tuples of labels: a rescan must not close them."""
        out: set[tuple] = set()

        def walk(item: QStandardItem, path: tuple) -> None:
            for r in range(item.rowCount()):
                child = item.child(r)
                if child.hasChildren() and self.tree.isExpanded(child.index()):
                    key = path + (child.text(),)
                    out.add(key)
                    walk(child, key)

        walk(self.model.invisibleRootItem(), ())
        return out

    def _expand(self, opened: set[tuple]) -> None:
        def walk(item: QStandardItem, path: tuple) -> None:
            for r in range(item.rowCount()):
                child = item.child(r)
                key = path + (child.text(),)
                if key in opened:
                    self._load(child.index())
                    self.tree.setExpanded(child.index(), True)
                    walk(child, key)

        if opened:
            walk(self.model.invisibleRootItem(), ())

    def _expand_all(self, item: QStandardItem, deep: bool = True) -> None:
        for r in range(item.rowCount()):
            child = item.child(r)
            if child.hasChildren():
                self._load(child.index())
                self.tree.setExpanded(child.index(), True)
                if deep:
                    self._expand_all(child)

    @staticmethod
    def _leaf(t: dict, show_artist: bool = False) -> QStandardItem:
        num = f"{int(t['track']):02d}. " if t.get("track") else ""
        text = f"{num}{t.get('title') or os.path.basename(t['path'])}"
        if show_artist and t.get("artist"):
            text += f" — {t['artist']}"
        item = QStandardItem(styles.one_line(text))
        item.setData(t["path"], Qt.UserRole)
        return item

    def _paths_under(self, item: QStandardItem) -> list[str]:
        """Every track of a branch in display order, whether it has been opened or not."""
        path, node_id = item.data(Qt.UserRole), item.data(self.NODE)
        if path or node_id is None:
            return [path] if path else []

        def walk(node: dict) -> list[str]:
            branches, leaves = self._ordered(node)
            return [p for k in branches for p in walk(node[k])] + [t["path"] for t in leaves]

        return walk(self._nodes[node_id][0])

    def selected_paths(self) -> list[str]:
        out, seen = [], set()
        for idx in self.tree.selectionModel().selectedIndexes():
            for p in self._paths_under(self.model.itemFromIndex(idx)):
                if p not in seen:
                    seen.add(p)
                    out.append(p)
        return out

    def _double_clicked(self, index) -> None:
        item = self.model.itemFromIndex(index)
        paths = self._paths_under(item)
        if paths:
            self.addPaths.emit(paths, "append_play" if item.data(Qt.UserRole) else "append")

    def _menu(self, pos) -> None:
        paths = self.selected_paths()
        if not paths:
            return
        m = Menu(self)
        m.addAction("Add to Playlist", lambda: self.addPaths.emit(paths, "append"))
        m.addAction("Replace Playlist && Play", lambda: self.addPaths.emit(paths, "replace_play"))
        m.addAction("Queue Next", lambda: self.addPaths.emit(paths, "queue_next"))
        m.addAction("Open in New Playlist", lambda: self.addPaths.emit(paths, "new_tab"))
        m.addSeparator()
        m.addAction("Edit Tags…", lambda: self.editTags.emit(paths))
        m.addAction("Open in File Explorer", lambda: open_in_explorer(paths[0]))
        m.run(self.tree.viewport().mapToGlobal(pos))


class PlaylistsPanel(QWidget):
    openPlaylist = Signal(int)
    openSmart = Signal(int)
    importRequested = Signal()
    exportRequested = Signal(int)
    changed = Signal()

    def __init__(self, db: Database, parent=None):
        super().__init__(parent)
        self.db = db
        v = QVBoxLayout(self)
        v.setContentsMargins(6, 6, 6, 6)
        self.tree = scroll_smoothly(QTreeWidget())
        self.tree.setHeaderHidden(True)
        self.tree.setContextMenuPolicy(Qt.CustomContextMenu)
        ViewTips(self.tree)
        v.addWidget(self.tree, 1)
        grid = QGridLayout()
        b_new = QPushButton("New")
        b_smart = QPushButton("New Smart…")
        b_smart.setToolTip("New smart playlist: filled by rules")
        b_imp = QPushButton("Import…")
        b_exp = QPushButton("Export…")
        b_edit = QPushButton("Edit Smart…")
        b_del = QPushButton("Delete")
        for i, b in enumerate((b_new, b_smart, b_imp, b_exp, b_edit, b_del)):
            grid.addWidget(b, i // 2, i % 2)
        v.addLayout(grid)
        b_new.clicked.connect(self._new)
        b_imp.clicked.connect(self.importRequested)
        b_exp.clicked.connect(self._export)
        b_del.clicked.connect(self._delete)
        b_smart.clicked.connect(self._new_smart)
        b_edit.clicked.connect(self._edit_smart)
        self.tree.itemDoubleClicked.connect(self._open)
        self.tree.customContextMenuRequested.connect(self._menu)
        self.refresh()

    def refresh(self) -> None:
        """Rebuild the list.  This also runs after every autosave of a playlist, so
        the selection, the closed groups and the scroll position have to survive."""
        selected = self._selected()
        closed = {i for i in range(self.tree.topLevelItemCount())
                  if not self.tree.topLevelItem(i).isExpanded()}
        scroll = self.tree.verticalScrollBar().value()
        current = None
        self.tree.clear()
        regular = QTreeWidgetItem(["Playlists"])
        smart = QTreeWidgetItem(["Smart Playlists"])
        for top in (regular, smart):
            f = top.font(0)
            f.setBold(True)
            top.setFont(0, f)
            top.setFlags(Qt.ItemIsEnabled)
        for p in self.db.playlists():
            it = QTreeWidgetItem([f"{styles.one_line(p['name'])}  ({p['n']})"])
            it.setData(0, Qt.UserRole, ("pl", p["id"]))
            regular.addChild(it)
            current = it if selected and tuple(selected) == ("pl", p["id"]) else current
        for s in self.db.smart_playlists():
            it = QTreeWidgetItem([styles.one_line(s["name"])])
            it.setData(0, Qt.UserRole, ("smart", s["id"]))
            smart.addChild(it)
            current = it if selected and tuple(selected) == ("smart", s["id"]) else current
        self.tree.addTopLevelItems([regular, smart])
        for i in range(2):
            self.tree.topLevelItem(i).setExpanded(i not in closed)
        if current is not None:
            self.tree.setCurrentItem(current)
        if scroll:
            self.tree.doItemsLayout()
            self.tree.verticalScrollBar().setValue(scroll)

    def _selected(self):
        it = self.tree.currentItem()
        return it.data(0, Qt.UserRole) if it else None

    def _open(self, item, _col=0) -> None:
        data = item.data(0, Qt.UserRole)
        if not data:
            return
        if data[0] == "pl":
            self.openPlaylist.emit(data[1])
        else:
            self.openSmart.emit(data[1])

    def _new(self) -> None:
        name, ok = QInputDialog.getText(self, "New Playlist", "Name:")
        if ok and name.strip():
            pid = self.db.create_playlist(name.strip())
            self.refresh()
            self.openPlaylist.emit(pid)

    def _export(self) -> None:
        data = self._selected()
        if data and data[0] == "pl":
            self.exportRequested.emit(data[1])
        else:
            QMessageBox.information(self, "Export", "Select a playlist to export, or use File → "
                                                    "Save Playlist As… for the current tab.")

    def _delete(self) -> None:
        data = self._selected()
        if not data:
            return
        if QMessageBox.question(self, "Delete", "Delete the selected playlist?") != QMessageBox.Yes:
            return
        if data[0] == "pl":
            self.db.delete_playlist(data[1])
        else:
            self.db.delete_smart_playlist(data[1])
        self.refresh()
        self.changed.emit()

    def _new_smart(self) -> None:
        from ui_smart_playlist import SmartPlaylistDialog
        dlg = SmartPlaylistDialog(self.db, parent=self)
        styles.tint_dialog(dlg)
        if dlg.exec():
            sid = self.db.save_smart_playlist(dlg.name.text().strip(), dlg.definition())
            self.refresh()
            self.openSmart.emit(sid)

    def _edit_smart(self) -> None:
        from ui_smart_playlist import SmartPlaylistDialog
        data = self._selected()
        if not data or data[0] != "smart":
            QMessageBox.information(self, "Smart Playlist", "Select a smart playlist to edit.")
            return
        sp = next((s for s in self.db.smart_playlists() if s["id"] == data[1]), None)
        if not sp:
            return
        dlg = SmartPlaylistDialog(self.db, sp["name"], sp["definition"], self)
        styles.tint_dialog(dlg)
        if dlg.exec():
            self.db.save_smart_playlist(dlg.name.text().strip(), dlg.definition(), sp["id"])
            self.refresh()
            self.openSmart.emit(sp["id"])

    def _menu(self, pos) -> None:
        item = self.tree.itemAt(pos)
        if not item or not item.data(0, Qt.UserRole):
            return
        self.tree.setCurrentItem(item)
        data = item.data(0, Qt.UserRole)
        m = Menu(self)
        m.addAction("Open", lambda: self._open(item))
        if data[0] == "pl":
            m.addAction("Rename…", lambda: self._rename(data[1]))
            m.addAction("Export…", lambda: self.exportRequested.emit(data[1]))
        else:
            m.addAction("Edit…", self._edit_smart)
        m.addAction("Delete", self._delete)
        m.run(self.tree.viewport().mapToGlobal(pos))

    def _rename(self, pid: int) -> None:
        name, ok = QInputDialog.getText(self, "Rename Playlist", "Name:",
                                        text=self.db.playlist_name(pid) or "")
        if ok and name.strip():
            self.db.rename_playlist(pid, name.strip())
            self.refresh()
            self.changed.emit()


class FilesTree(SideTree):
    def startDrag(self, _actions):
        # Copy only.  The file system model also offers Move, which is what Explorer
        # picks for a folder on the same drive: the song would leave the library.
        super().startDrag(Qt.CopyAction)


class FilesPanel(QWidget):
    addPaths = Signal(list, str)
    status = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        v = QVBoxLayout(self)
        v.setContentsMargins(6, 6, 6, 6)
        self.path = QLineEdit()
        self.path.setPlaceholderText("Type a folder path and press Enter")
        self.path.setAcceptDrops(False)
        v.addWidget(self.path)
        self.fs = QFileSystemModel(self)
        self.fs.setRootPath("")
        self.fs.setFilter(QDir.AllDirs | QDir.Files | QDir.NoDotAndDotDot | QDir.Drives)
        self.fs.setNameFilters([f"*{e}" for e in sorted(AUDIO_EXTS | set(PLAYLIST_EXTS))])
        self.fs.setNameFilterDisables(False)
        self.tree = FilesTree()
        self.tree.setModel(self.fs)
        for c in (1, 2, 3):
            self.tree.hideColumn(c)
        self.tree.setHeaderHidden(True)
        self.tree.setDragEnabled(True)
        self.tree.setDragDropMode(QAbstractItemView.DragOnly)
        self.tree.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.tree.setContextMenuPolicy(Qt.CustomContextMenu)
        v.addWidget(self.tree, 1)
        row = QHBoxLayout()
        add = QPushButton("Add to Playlist")
        play = QPushButton("Replace && Play")
        row.addWidget(add)
        row.addWidget(play)
        v.addLayout(row)
        music = QStandardPaths.writableLocation(QStandardPaths.MusicLocation)
        if music and os.path.isdir(music):
            self.go(music)
        self.path.returnPressed.connect(lambda: self.go(self.path.text()))
        self.tree.doubleClicked.connect(self._double)
        self.tree.clicked.connect(lambda idx: self.path.setText(os.path.normpath(self.fs.filePath(idx))))
        self.tree.customContextMenuRequested.connect(self._menu)
        add.clicked.connect(lambda: self._emit("append"))
        play.clicked.connect(lambda: self._emit("replace_play"))

    def go(self, path: str) -> None:
        path = path.strip().strip('"')
        if not path:
            return
        path = os.path.normpath(path)
        if not os.path.exists(path):
            self.status.emit(f"Folder not found: {path}")
            return
        idx = self.fs.index(path)
        self.tree.setCurrentIndex(idx)
        self.tree.expand(idx)
        self.tree.scrollTo(idx, QAbstractItemView.PositionAtTop)
        self.path.setText(path)

    def selected_paths(self) -> list[str]:
        return [os.path.normpath(self.fs.filePath(i)) for i in self.tree.selectionModel().selectedRows(0)]

    def _emit(self, mode: str) -> None:
        paths = self.selected_paths()
        if paths:
            self.addPaths.emit(paths, mode)

    def _double(self, idx) -> None:
        path = os.path.normpath(self.fs.filePath(idx))
        if os.path.isdir(path):
            self.addPaths.emit([path], "append")
        else:
            self.addPaths.emit([path], "append_play")

    def _menu(self, pos) -> None:
        paths = self.selected_paths()
        if not paths:
            return
        m = Menu(self)
        m.addAction("Add to Playlist", lambda: self.addPaths.emit(paths, "append"))
        m.addAction("Replace Playlist && Play", lambda: self.addPaths.emit(paths, "replace_play"))
        m.addAction("Queue Next", lambda: self.addPaths.emit(paths, "queue_next"))
        m.addAction("Open in New Playlist", lambda: self.addPaths.emit(paths, "new_tab"))
        m.addSeparator()
        m.addAction("Open in File Explorer", lambda: open_in_explorer(paths[0]))
        m.run(self.tree.viewport().mapToGlobal(pos))


class StreamingPanel(QWidget):
    """Subsonic server browser + internet radio stations."""
    addItems = Signal(list, str)
    status = Signal(str)

    LIST_TYPES = [("newest", "Recently added"), ("recent", "Recently played"),
                  ("frequent", "Most played"), ("random", "Random"),
                  ("alphabeticalByName", "A–Z by name"), ("alphabeticalByArtist", "A–Z by artist"),
                  ("starred", "Starred"), ("highest", "Top rated")]

    def __init__(self, db: Database, parent=None):
        super().__init__(parent)
        self.db = db
        self.client: SubsonicClient | None = None
        self._offset = 0
        self._list_token = 0
        v = QVBoxLayout(self)
        v.setContentsMargins(6, 6, 6, 6)
        tabs = QTabWidget()
        v.addWidget(tabs)

        # ---- Subsonic
        sub = QWidget()
        sv = QVBoxLayout(sub)
        form = QFormLayout()
        self.url = QLineEdit(db.get("subsonic_url") or "")
        self.url.setPlaceholderText("https://music.example.com")
        self.user = QLineEdit(db.get("subsonic_user") or "")
        self.password = QLineEdit(db.get("subsonic_password") or "")
        self.password.setEchoMode(QLineEdit.Password)
        form.addRow("Server:", self.url)
        form.addRow("Username:", self.user)
        form.addRow("Password:", self.password)
        sv.addLayout(form)
        row = QHBoxLayout()
        self.connect_btn = QPushButton("Connect")
        self.sub_status = ElidedLabel("Not connected")
        self.sub_status.setObjectName("Dim")
        row.addWidget(self.connect_btn)
        row.addWidget(self.sub_status, 1)
        sv.addLayout(row)
        row2 = QHBoxLayout()
        self.list_type = QComboBox()
        for key, label in self.LIST_TYPES:
            self.list_type.addItem(label, key)
        self.sub_search = QLineEdit()
        self.sub_search.setPlaceholderText("Search server…")
        self.sub_search.setAcceptDrops(False)
        row2.addWidget(self.list_type)
        row2.addWidget(self.sub_search, 1)
        sv.addLayout(row2)
        self.albums = scroll_smoothly(QTreeWidget())
        self.albums.setHeaderHidden(True)
        self.albums.setSelectionMode(QAbstractItemView.ExtendedSelection)
        ViewTips(self.albums)
        sv.addWidget(self.albums, 1)
        row3 = QHBoxLayout()
        add = QPushButton("Add to Playlist")
        more = QPushButton("Load More")
        row3.addWidget(add)
        row3.addWidget(more)
        sv.addLayout(row3)
        tabs.addTab(scroll_page(sub), "Subsonic")

        # ---- Radio
        radio = QWidget()
        rv = QVBoxLayout(radio)
        self.stations = scroll_smoothly(QListWidget())
        ViewTips(self.stations)
        rv.addWidget(self.stations, 1)
        rform = QFormLayout()
        self.r_name = QLineEdit()
        self.r_url = QLineEdit()
        self.r_url.setPlaceholderText("http://… (.m3u, .pls or direct MP3/AAC/FLAC stream)")
        rform.addRow("Name:", self.r_name)
        rform.addRow("URL:", self.r_url)
        rv.addLayout(rform)
        rrow = QHBoxLayout()
        r_add = QPushButton("Add Station")
        r_del = QPushButton("Remove")
        r_play = QPushButton("Play")
        rrow.addWidget(r_add)
        rrow.addWidget(r_del)
        rrow.addWidget(r_play)
        rv.addLayout(rrow)
        tabs.addTab(scroll_page(radio), "Radio")

        self.connect_btn.clicked.connect(self._connect)
        self.list_type.currentIndexChanged.connect(lambda _i: self._load_albums(reset=True))
        self.sub_search.returnPressed.connect(self._search)
        self.albums.itemExpanded.connect(self._expand_album)
        self.albums.itemDoubleClicked.connect(lambda it, _c: self._add_tree_items([it], "append_play"))
        add.clicked.connect(lambda: self._add_tree_items(self.albums.selectedItems(), "append"))
        more.clicked.connect(lambda: self._load_albums(reset=False))
        r_add.clicked.connect(self._add_station)
        r_del.clicked.connect(self._del_station)
        r_play.clicked.connect(self._play_station)
        self.stations.itemDoubleClicked.connect(lambda _it: self._play_station())
        self._seed_radio()
        self._load_stations()

    # ---- subsonic
    def _connect(self) -> None:
        self.db.set("subsonic_url", self.url.text().strip())
        self.db.set("subsonic_user", self.user.text().strip())
        self.db.set("subsonic_password", self.password.text())
        self.client = SubsonicClient(self.url.text(), self.user.text().strip(), self.password.text())
        self.sub_status.setText("Connecting…")
        client = self.client

        def ok(version):
            self.sub_status.setText(f"Connected: {version}")
            self._load_albums(reset=True)

        def fail(exc):
            self.sub_status.setText(f"Error: {exc}")

        run_async(client.ping, on_done=ok, on_error=fail)

    def _album_item(self, a: dict) -> QTreeWidgetItem:
        label = f"{a.get('artist', '')} — {a.get('name') or a.get('title', '')}"
        if a.get("year"):
            label += f" ({a['year']})"
        it = QTreeWidgetItem([label])
        it.setData(0, Qt.UserRole, ("album", a["id"]))
        it.setChildIndicatorPolicy(QTreeWidgetItem.ShowIndicator)
        return it

    def _load_albums(self, reset: bool) -> None:
        if self.client is None:
            return
        if reset:
            self._offset = 0
            self.albums.clear()
        client, offset = self.client, self._offset
        list_type = self.list_type.currentData()
        self._list_token += 1
        token = self._list_token

        def done(albums):
            if token != self._list_token:
                return
            for a in albums:
                self.albums.addTopLevelItem(self._album_item(a))
            self._offset += len(albums)

        run_async(client.get_album_list2, list_type, 100, offset, on_done=done,
                  on_error=lambda e: self.sub_status.setText(f"Error: {e}"))

    def _search(self) -> None:
        if self.client is None or not self.sub_search.text().strip():
            return
        client = self.client
        self._list_token += 1
        token = self._list_token

        def done(res):
            if token != self._list_token:
                return
            self.albums.clear()
            for a in res.get("album", []) or []:
                self.albums.addTopLevelItem(self._album_item(a))
            songs = res.get("song", []) or []
            if songs:
                top = QTreeWidgetItem([f"Songs ({len(songs)})"])
                top.setData(0, Qt.UserRole, ("group", None))
                for s in songs:
                    child = QTreeWidgetItem([f"{s.get('artist', '')} — {s.get('title', '')}"])
                    child.setData(0, Qt.UserRole, ("song", client.song_to_item(s)))
                    top.addChild(child)
                self.albums.addTopLevelItem(top)

        run_async(client.search3, self.sub_search.text().strip(), on_done=done,
                  on_error=lambda e: self.sub_status.setText(f"Error: {e}"))

    def _expand_album(self, item: QTreeWidgetItem) -> None:
        kind, aid = item.data(0, Qt.UserRole)
        if kind != "album" or item.childCount() or self.client is None:
            return
        client = self.client

        def done(album):
            if item.childCount():      # expanded twice before the first answer came
                return
            for s in album.get("song", []) or []:
                n = f"{int(s.get('track') or 0):02d}. " if s.get("track") else ""
                child = QTreeWidgetItem([f"{n}{s.get('title', '')}"])
                child.setData(0, Qt.UserRole, ("song", client.song_to_item(s)))
                item.addChild(child)
            if item.childCount() == 0:
                item.setChildIndicatorPolicy(QTreeWidgetItem.DontShowIndicator)

        run_async(client.get_album, aid, on_done=done,
                  on_error=lambda e: self.sub_status.setText(f"Error: {e}"))

    def _add_tree_items(self, items: list, mode: str) -> None:
        if self.client is None:
            return
        songs: list[dict] = []
        albums: list[str] = []
        for it in items:
            kind, data = it.data(0, Qt.UserRole)
            if kind == "song":
                songs.append(data)
            elif kind == "album":
                albums.append(data)
            elif kind == "group":
                for i in range(it.childCount()):
                    songs.append(it.child(i).data(0, Qt.UserRole)[1])
        if not albums:
            if songs:
                self.addItems.emit(songs, mode)
            return
        client = self.client

        def fetch():
            out = list(songs)
            for aid in albums:
                album = client.get_album(aid)
                out.extend(client.song_to_item(s) for s in album.get("song", []) or [])
            return out

        run_async(fetch, on_done=lambda res: self.addItems.emit(res, mode),
                  on_error=lambda e: self.sub_status.setText(f"Error: {e}"))

    # ---- radio
    def _seed_radio(self) -> None:
        if self.db.get("radio_seeded"):
            return
        self.db.add_radio_station("Radio Paradise (FLAC)", "https://stream.radioparadise.com/flac")
        self.db.add_radio_station("SomaFM Groove Salad", "https://somafm.com/groovesalad.pls")
        self.db.set("radio_seeded", True)

    def _load_stations(self) -> None:
        self.stations.clear()
        for s in self.db.radio_stations():
            it = QListWidgetItem(s["name"])
            it.setData(Qt.UserRole, s)
            self.stations.addItem(it)

    def _add_station(self) -> None:
        name, url = self.r_name.text().strip(), self.r_url.text().strip()
        if not url.startswith(("http://", "https://")):
            QMessageBox.warning(self, "Radio", "Enter a valid http(s) stream URL.")
            return
        self.db.add_radio_station(name or url, url)
        self.r_name.clear()
        self.r_url.clear()
        self._load_stations()

    def _del_station(self) -> None:
        it = self.stations.currentItem()
        if it:
            self.db.delete_radio_station(it.data(Qt.UserRole)["id"])
            self._load_stations()

    def _play_station(self) -> None:
        it = self.stations.currentItem()
        if not it:
            return
        s = it.data(Qt.UserRole)
        self.status.emit(f"Resolving {s['name']}…")
        run_async(resolve_stream_url, s["url"],
                  on_done=lambda url: self.addItems.emit([radio_item(s["name"], url)], "append_play"),
                  on_error=lambda e: self.status.emit(f"Radio error: {e}"))


# ============================================================ windows media keys
class MediaKeyFilter(QAbstractNativeEventFilter):
    WM_HOTKEY = 0x0312
    MOD_NOREPEAT = 0x4000

    def __init__(self, callback):
        super().__init__()
        self.callback = callback
        self.installed = False
        self.registered: list[int] = []
        self.hwnd = 0

    def register(self, hwnd: int) -> list[str]:
        if sys.platform != "win32":
            return []
        if not self.installed:
            QApplication.instance().installNativeEventFilter(self)
            self.installed = True
        self.hwnd = hwnd
        user32 = ctypes.windll.user32
        user32.RegisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT]
        failed = []
        for vk, name in VK_MEDIA.items():
            if user32.RegisterHotKey(hwnd, vk, self.MOD_NOREPEAT, vk):
                self.registered.append(vk)
            else:
                failed.append(name)
        return failed

    def unregister(self) -> None:
        if sys.platform != "win32":
            return
        user32 = ctypes.windll.user32
        user32.UnregisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int]
        for vk in self.registered:
            user32.UnregisterHotKey(self.hwnd, vk)
        self.registered.clear()
        if self.installed:
            QApplication.instance().removeNativeEventFilter(self)
            self.installed = False

    def nativeEventFilter(self, eventType, message):
        try:
            if bytes(eventType) == b"windows_generic_MSG":
                msg = wintypes.MSG.from_address(int(message))
                if msg.message == self.WM_HOTKEY and int(msg.wParam) in VK_MEDIA:
                    self.callback(VK_MEDIA[int(msg.wParam)])
                    return True, 0
        except Exception:
            pass
        return False, 0


# ================================================================== main window
class _Body(QWidget):
    """Central widget that tells the window its new size, after the layout has run."""
    resized = Signal()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self.resized.emit()


class MainWindow(QMainWindow):
    PANELS = [("context", "Now", "Now Playing"), ("collection", "Library", "Library"),       # key, sidebar, menu
              ("playlists", "Playlists", "Playlists"), ("files", "Files", "Files"),
              ("streaming", "Streaming", "Subsonic / Radio"), ("insights", "Insights", "Insights")]

    def __init__(self, db: Database):
        super().__init__()
        self.db = db
        self.setWindowTitle(APP_NAME)
        self.setWindowIcon(app_icon())
        self.setMinimumSize(820, 560)
        self.setAcceptDrops(True)
        manager().load(db)
        protect_typing(QApplication.instance())

        self.engine = AudioEngine(self)
        self.scanner = LibraryScanner(db, self)
        self.scrobbler = Scrobbler(db, self)

        self.play_model: PlaylistModel | None = None
        self.play_item: dict | None = None
        self.user_queue: list[tuple[PlaylistModel, dict]] = []
        self.history: list[tuple[PlaylistModel, dict]] = []
        # model -> {id(row): row}; keeping the rows alive stops Python from
        # reusing an id for another track
        self._shuffle_played: dict[PlaylistModel, dict[int, dict]] = {}
        self._fail_streak = 0
        self._seeking = False
        self._quitting = False
        self._shut_down = False
        self._dirty_models: set[PlaylistModel] = set()
        self._saving: dict[PlaylistModel, int] = {}      # dirty, and a worker is writing this state
        self._listened = 0.0
        self._listen_track: dict | None = None
        self._last_pos = 0.0
        self._started_at = 0
        self._scrobbled = False
        self._tray_hint_shown = False

        # now-playing state shared by header, stage and mini-player
        self.stage: StageWindow | None = None
        self.mini: MiniPlayer | None = None
        self.studio: StudioPanel | None = None
        self.insights: InsightsPage | None = None
        self._now: dict | None = None
        self._cover: QPixmap | None = None
        self._cover_palette: dict | None = None
        self._lyrics: tuple[list, str] = ([], "")
        self._peaks: bytes | None = None
        self._wave_token = 0
        self._onboarding = False
        self._welcome_dismissed = False
        self._last_panel = "collection"
        self._library_entries: tuple[list | None, list[dict]] = (None, [])

        self.repeat_mode = max(0, min(3, int(db.get("repeat") or 0)))
        self.shuffle = bool(db.get("shuffle"))
        self.media_keys = MediaKeyFilter(self._media_key)
        self._save_timer = QTimer(self)
        self._save_timer.setSingleShot(True)
        self._save_timer.setInterval(1500)
        self._save_timer.timeout.connect(self._autosave)
        self._prefs: dict = {}              # settings that change many times per second
        self._prefs_timer = QTimer(self)
        self._prefs_timer.setSingleShot(True)
        self._prefs_timer.setInterval(600)
        self._prefs_timer.timeout.connect(self._flush_prefs)
        self.notification_timer = QTimer(self)
        self.notification_timer.setSingleShot(True)
        self.notification_timer.setInterval(SETTLED_MS)
        self.notification_timer.timeout.connect(self._notify)
        self._output_name = ""

        self._build_ui()
        self._build_menus()
        self._build_tray()
        self._wire()
        self.apply_settings(initial=True)
        self._restore_tabs()
        self._restore_window()
        self.collection.reload()
        self._refresh_page()
        self.current_view().setFocus()          # else the first theme button has it, and Space presses that
        QTimer.singleShot(50, self._deferred_init)

    def _deferred_init(self) -> None:
        """The window is on the screen: get ready for what comes next, in small steps."""
        if self._quitting:
            return
        steps = [lambda: self._show_studio(True) if self.db.get("studio_open") else None,
                 lambda: preload(PRELOAD), lambda: self.panel("files"), lambda: self.panel("streaming"),
                 self.engine.warm_up, self.scanner.scan_all]

        def step() -> None:
            if self._quitting:
                return
            job = steps.pop(0)
            try:
                job()
            except Exception:
                log.exception("Deferred start failed")
            if steps:
                QTimer.singleShot(400 if len(steps) <= 2 else 15, step)

        step()

    # ------------------------------------------------------------- building
    @staticmethod
    def _card(widget: QWidget, margin: int = 8) -> QFrame:
        card = QFrame()
        card.setObjectName("Card")
        v = QVBoxLayout(card)
        v.setContentsMargins(margin, margin, margin, margin)
        v.addWidget(widget)
        return card

    def _build_ui(self) -> None:
        # setMenuWidget() replaces the stock menu bar: never call menuBar() here,
        # it would create a second one and delete the top bar.
        self.menu_bar = QMenuBar()
        self.top = TopBar(self.menu_bar)
        self.setMenuWidget(self.top)

        central = _Body()
        central.resized.connect(self._fit_studio)
        cv = self._column = QVBoxLayout(central)
        cv.setContentsMargins(12, 4, 12, 4)
        cv.setSpacing(10)
        self.header = NowPlayingHeader(self.engine)
        for name in ("np_cover", "np_title", "np_artist", "np_badge", "visualizer", "b_shuffle", "b_prev",
                     "b_play", "b_next", "b_repeat", "b_stop", "b_mute", "volume", "vol_label",
                     "t_elapsed", "t_remaining", "t_total", "seek"):
            setattr(self, name, getattr(self.header, name))
        self.b_eq = self.top.b_eq
        cv.addWidget(self.header)

        # --- body: rail | side card | main pages
        self.body = QWidget()
        body = QHBoxLayout(self.body)
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(8)
        self.rail = NavRail([(key, label) for key, label, _ in self.PANELS])
        body.addWidget(self.rail)
        self.splitter = QSplitter(Qt.Horizontal)
        self.splitter.setHandleWidth(10)
        self.side = QStackedWidget()
        self.context = ContextPanel(self.db)
        self.collection = CollectionPanel(self.db)
        self.playlists_panel = PlaylistsPanel(self.db)
        self.panels: dict[str, QWidget] = {"context": self.context, "collection": self.collection,
                                           "playlists": self.playlists_panel}       # the others: panel()
        for panel in self.panels.values():
            self.side.addWidget(panel)
        self.side.setCurrentWidget(self.collection)
        self.side_card = self._card(self.side, 4)
        self.side_card.setMinimumWidth(300)
        self.splitter.addWidget(self.side_card)

        page = QWidget()
        pv = QVBoxLayout(page)
        pv.setContentsMargins(4, 4, 4, 4)
        pv.setSpacing(4)
        self.filter_row = FilterRow()
        self.pl_filter = self.filter_row.filter
        self.pl_filter.setAcceptDrops(False)
        pv.addWidget(self.filter_row)
        self.tabs = QTabWidget()
        self.tabs.setTabsClosable(True)
        self.tabs.setMovable(True)
        self.tabs.setDocumentMode(True)
        self.tabs.setObjectName("PlaylistTabs")
        self.tabs.setElideMode(Qt.ElideRight)
        self.tabs.tabBar().setChangeCurrentOnDrag(True)      # drag tracks over a tab to open it
        plus = IconButton("plus", "New playlist", size=30)
        manager().describe(plus, "New playlist", "new_playlist")
        plus.clicked.connect(self.create_playlist)
        corner = QWidget()                       # Qt puts a bare button below the tabs' centre line
        ch = QHBoxLayout(corner)
        ch.setContentsMargins(4, 4, 0, 6)        # as tall as the tab bar
        ch.addWidget(plus)
        self.tabs.setCornerWidget(corner, Qt.TopRightCorner)
        pv.addWidget(self.tabs, 1)

        self.pages = QStackedWidget()
        self.pages.setMinimumWidth(380)
        self.playlist_page = self._card(page)
        self.welcome = WelcomeCard()
        for w in (self.playlist_page, self.welcome):
            self.pages.addWidget(w)
        self.splitter.addWidget(self.pages)
        self.splitter.setStretchFactor(0, 0)
        self.splitter.setStretchFactor(1, 1)
        self.splitter.setChildrenCollapsible(False)
        self.splitter.setSizes([380, 900])
        body.addWidget(self.splitter, 1)
        cv.addWidget(self.body, 1)
        cv.addStretch(0)            # takes the room below when _fit_studio() hides the body
        self.setCentralWidget(central)

        sb = self.statusBar()
        sb.setContentsMargins(14, 0, 8, 4)
        self.status_msg = ElidedLabel("")      # long paths must not widen the window
        self.scan_progress = AccentProgressBar()
        self.scan_progress.setFixedWidth(200)
        self.scan_progress.setVisible(False)
        self.lib_count = QLabel("")
        sb.addWidget(self.status_msg, 1)
        sb.addPermanentWidget(self.scan_progress)
        sb.addPermanentWidget(self.lib_count)
        self._palette: CommandPalette | None = None
        self._tab_focus(self)

    @staticmethod
    def _tab_focus(part: QWidget) -> None:
        """Reachable with Tab, but a mouse click must not take the keyboard focus away
        from the playlist: Space would press the button again instead of pausing."""
        for kind in (QPushButton, QComboBox):
            for w in part.findChildren(kind):
                if w.focusPolicy() != Qt.NoFocus:
                    w.setFocusPolicy(Qt.TabFocus)

    @property
    def command_palette(self) -> "CommandPalette":
        if self._palette is None:
            from ui_command_palette import CommandPalette
            self._palette = CommandPalette(self._palette_entries, self)
            self._palette.input.setAcceptDrops(False)
        return self._palette

    def panel(self, key: str) -> QWidget:
        """A side panel; Files and Streaming are built when they are needed."""
        if key not in self.panels:
            if key == "files":
                panel = self.files = FilesPanel()
                panel.addPaths.connect(self.add_paths)
            else:
                panel = self.streaming = StreamingPanel(self.db)
                panel.addItems.connect(self.add_items)
            panel.status.connect(lambda s: self.show_status(s, 5000))
            self._tab_focus(panel)
            self.panels[key] = panel
            self.side.addWidget(panel)
        return self.panels[key]

    def _insights_page(self) -> "InsightsPage":
        if self.insights is None:
            from ui_insights import InsightsPage
            page = self.insights = InsightsPage(self.db)
            page.artistActivated.connect(lambda name: self.browse_library("artist", name))
            page.albumActivated.connect(lambda name: self.browse_library("album", name))
            page.trackActivated.connect(self.play_library_track)
            self._tab_focus(page)
            self.pages.addWidget(page)
        return self.insights

    def _act(self, menu: QMenu, text: str, slot, shortcut: str = "") -> QAction:
        """Menu item.  *shortcut*: id of the command in shortcuts.py whose keys it gets.
        No "&" in the texts: the menus have no underlined letters."""
        action = QAction(text, self)
        if shortcut:
            manager().attach(action, shortcut)
        action.triggered.connect(lambda _checked=False: slot())
        menu.addAction(action)
        return action

    def _menu(self, title: str) -> Menu:
        menu = Menu(title, self.menu_bar)
        self.menu_bar.addMenu(menu)
        return menu

    def _build_menus(self) -> None:
        m = self._menu("File")
        self._act(m, "Add Music Folder…", self.browse_library_folder, "add_library_folder")
        self._act(m, "Add Files to Playlist…", self.add_files_dialog, "add_files")
        self._act(m, "Add Folder to Playlist…", self.add_folder_dialog, "add_folder")
        self._act(m, "Add Stream URL…", self.add_url_dialog, "add_url")
        m.addSeparator()
        self._act(m, "New Playlist", self.create_playlist, "new_playlist")
        self._act(m, "Import Playlist…", self.import_playlist, "import_playlist")
        self._act(m, "Save Playlist As…", self.export_current, "save_playlist")
        self._act(m, "Clear Playlist…", self.clear_playlist, "clear_playlist")
        m.addSeparator()
        self._act(m, "Quit", self.quit_app, "quit")

        p = self._menu("Playback")
        self._act(p, "Play / Pause", self.play_pause, "play_pause")
        self._act(p, "Stop", self.stop, "stop")
        self._act(p, "Next", self.next_track, "next_track")
        self._act(p, "Previous", self.prev_track, "prev_track")
        p.addSeparator()
        self.act_shuffle = manager().attach(QAction("Shuffle", self, checkable=True), "shuffle")
        self.act_shuffle.setChecked(self.shuffle)
        self.act_shuffle.toggled.connect(self.set_shuffle)
        p.addAction(self.act_shuffle)
        rm = p.add_submenu("Repeat")
        self.repeat_group = QActionGroup(self)
        self.repeat_actions = []
        for i, name in enumerate(REPEAT_NAMES):
            a = QAction(name, self, checkable=True)
            a.setChecked(i == self.repeat_mode)
            a.triggered.connect(lambda _c=False, i=i: self.set_repeat(i))
            self.repeat_group.addAction(a)
            rm.addAction(a)
            self.repeat_actions.append(a)
        rm.addSeparator()
        self._act(rm, "Next Mode", self.cycle_repeat, "repeat")
        mix = p.add_submenu("Auto-Mix")
        for kind, (label, _icon, _tip) in automix.MIXES.items():
            self._act(mix, label, lambda k=kind: self.start_mix(k), f"mix_{kind}")
        p.addSeparator()
        self._act(p, "Audio Output…", self.show_outputs, "output")

        t = self._menu("Tools")
        self._act(t, "Command Palette…", self.open_palette, "palette")
        self._act(t, "Studio Pro Equalizer", self.toggle_equalizer, "equalizer")
        self._act(t, "Equalizer and DSP On / Off", self.toggle_dsp, "dsp")
        t.addSeparator()
        self._act(t, "Edit Track Tags…", self.edit_selected_tags, "edit_tags")
        self._act(t, "Album Cover Manager…", self.show_cover_manager, "cover_manager")
        self._act(t, "Rescan Library", self.scanner.scan_all, "rescan")
        t.addSeparator()
        self._act(t, "Settings…", self.show_settings, "settings")

        v = self._menu("View")
        self._act(v, "Stage Mode", self.toggle_stage, "stage")
        self._act(v, "Mini-Player", self.toggle_mini, "mini")
        self._act(v, "Library as List / Album Grid", self.toggle_library_view, "library_layout")
        v.addSeparator()
        tm = v.add_submenu("Theme")
        group = QActionGroup(self)
        self.theme_actions: dict[str, QAction] = {}
        for key, theme in styles.THEMES.items():
            a = QAction(theme["name"], self, checkable=True)
            a.triggered.connect(lambda _c=False, k=key: self.set_theme(k))
            group.addAction(a)
            tm.addAction(a)
            self.theme_actions[key] = a
        tm.addSeparator()
        self._act(tm, "Next Theme", self.next_theme, "next_theme")
        vm = v.add_submenu("Visualizer")
        group = QActionGroup(self)
        self.visual_actions: dict[str, QAction] = {}
        for key, label in VIS_MODES:
            a = QAction(label, self, checkable=True)
            a.triggered.connect(lambda _c=False, k=key: self.set_visualizer(k))
            group.addAction(a)
            vm.addAction(a)
            self.visual_actions[key] = a
        vm.addSeparator()
        self._act(vm, "Next Style", self.next_visualizer, "visualizer")
        v.addSeparator()
        for key, _short, label in self.PANELS:
            self._act(v, f"Show {label}", lambda k=key: self.show_panel(k), f"view_{key}")
        self._act(v, "Jump to Playing Track", self.jump_to_playing, "jump_to_playing")

        h = self._menu("Help")
        self._act(h, "Keyboard Shortcuts…", lambda: self.show_settings("Keyboard Shortcuts"))
        self._act(h, "View Logs…", self.show_logs, "logs")
        h.addSeparator()
        self._act(h, f"About {APP_NAME}", self.about)

        for action, slot in (("search", self.focus_search), ("mute", self.b_mute.toggle),
                             ("seek_forward", lambda: self.seek_by(5)), ("seek_back", lambda: self.seek_by(-5)),
                             ("volume_up", lambda: self.volume_by(5)), ("volume_down", lambda: self.volume_by(-5))):
            manager().bind(self, action, slot)

    def _build_tray(self) -> None:
        self.tray = QSystemTrayIcon(self.windowIcon(), self)
        self.tray.setToolTip(APP_NAME)
        menu = Menu()
        self.tray_play = menu.addAction("Play", self.play_pause)
        menu.addAction("Next", self.next_track)
        menu.addAction("Previous", self.prev_track)
        menu.addAction("Stop", self.stop)
        menu.addSeparator()
        menu.addAction("Show / Hide", self.toggle_visible)
        menu.addAction("Mini-Player", self.toggle_mini)
        menu.addSeparator()
        menu.addAction("Quit", self.quit_app)
        self.tray.setContextMenu(menu)
        self._tray_menu = menu
        self.tray.activated.connect(self._tray_activated)
        if QSystemTrayIcon.isSystemTrayAvailable():
            self.tray.show()

    def _wire(self) -> None:
        e = self.engine
        self.b_play.clicked.connect(self.play_pause)
        self.b_stop.clicked.connect(self.stop)
        self.b_next.clicked.connect(self.next_track)
        self.b_prev.clicked.connect(self.prev_track)
        self.b_shuffle.toggled.connect(self.set_shuffle)
        self.b_repeat.clicked.connect(self.cycle_repeat)
        self.b_eq.clicked.connect(self.toggle_equalizer)
        self.b_mute.toggled.connect(self.set_muted)
        self.header.b_output.clicked.connect(self.show_outputs)
        self.volume.valueChanged.connect(self.set_volume)
        self.seek.sliderPressed.connect(lambda: setattr(self, "_seeking", True))
        self.seek.sliderReleased.connect(self._seek_released)
        self.seek.sliderMoved.connect(self._seek_moved)
        self.seek.sliderCanceled.connect(lambda: setattr(self, "_seeking", False))
        self.np_cover.clicked.connect(self.toggle_stage)
        self.visualizer.modeRequested.connect(self.next_visualizer)
        self.top.logo.clicked.connect(self.about)
        self.top.searchRequested.connect(self.open_palette)
        self.top.themes.themeSelected.connect(self.set_theme)
        self.top.b_visual.clicked.connect(self.next_visualizer)
        self.top.b_mini.clicked.connect(self.toggle_mini)
        self.top.b_stage.clicked.connect(self.toggle_stage)
        self.rail.selected.connect(self.show_panel)

        e.trackStarted.connect(self._on_track_started)
        e.positionChanged.connect(self._on_position)
        e.stateChanged.connect(self._on_state)
        e.nextNeeded.connect(self._on_next_needed)
        e.playbackFinished.connect(self._on_finished)
        e.playFailed.connect(self._on_play_failed)
        e.error.connect(lambda msg: self.show_status(msg, 8000))
        e.outputsChanged.connect(self._outputs_changed)

        self.scanner.progress.connect(self._scan_progress)
        self.scanner.scanStarted.connect(self._scan_started)
        self.scanner.scanFinished.connect(self._scan_finished)
        self.scanner.libraryChanged.connect(self._library_changed)
        self.scrobbler.status.connect(lambda s: self.show_status(s, 4000))

        self.welcome.browseRequested.connect(self.browse_library_folder)
        self.welcome.addFilesRequested.connect(self.add_files_dialog)
        self.welcome.pathsDropped.connect(self._welcome_drop)
        self.collection.addPaths.connect(self.add_paths)
        self.collection.editTags.connect(self.edit_tags)
        self.collection.playAlbum.connect(self.play_album)
        self.collection.playTrack.connect(self.play_library_track)
        self.collection.fetchCovers.connect(self.fetch_covers)
        self.playlists_panel.openPlaylist.connect(self.open_playlist)
        self.playlists_panel.openSmart.connect(self.open_smart)
        self.playlists_panel.importRequested.connect(self.import_playlist)
        self.playlists_panel.exportRequested.connect(self.export_playlist_id)
        self.playlists_panel.changed.connect(self._playlists_changed)
        self.context.seekRequested.connect(self.seek_to)
        self.context.lyricsSaved.connect(lambda p: self.show_status("Lyrics saved", 3000))
        self.context.coverChanged.connect(self._cover_changed)
        self.context.coverFound.connect(lambda _track: self.collection.refresh_covers())
        self.context.lyricsChanged.connect(self._lyrics_changed)

        self.tabs.tabCloseRequested.connect(self.close_tab)
        self.tabs.tabBarDoubleClicked.connect(self.rename_tab)
        self.tabs.currentChanged.connect(self._tab_changed)
        self.pl_filter.textChanged.connect(self._apply_playlist_filter)
        self.filter_row.mixRequested.connect(self.start_mix)
        styles.accents().settled.connect(self._refresh_playing_row)
        styles.accents().themeChanged.connect(self._retheme_tabs)

    # ------------------------------------------------------------- settings
    def apply_settings(self, initial: bool = False) -> None:
        db = self.db
        self._apply_theme(animate=not initial)
        self.engine.set_crossfade(float(db.get("crossfade") or 0))
        self.engine.set_fade_ms(int(db.get("fade_ms") or 0))
        self.engine.set_device(db.get("output_device") or "", db.get("output_endpoint") or "")
        self._load_dsp()
        if initial:
            vol = int(db.get("volume") if db.get("volume") is not None else 70)
            self.volume.setValue(vol)
            self.set_volume(vol)
            self.b_mute.setChecked(bool(db.get("muted")))
            self.b_shuffle.blockSignals(True)
            self.b_shuffle.setChecked(self.shuffle)
            self.b_shuffle.blockSignals(False)
            self._update_repeat_button()
            self._show_visualizer_mode(db.get("visualizer") or "bars")
            self.show_panel(db.get("side_panel") or "collection")
        elif self.isVisible():
            self._sync_media_keys()

    def _apply_theme(self, animate: bool = True) -> None:
        app = QApplication.instance()
        key = styles.normalize_theme(self.db.get("theme"))
        if key != styles.theme_key() or not app.styleSheet():
            styles.apply_theme(app, key)
        self.top.themes.set_current(key)
        self.theme_actions[key].setChecked(True)
        self._apply_accent(animate)
        for view in self.views():
            view.pmodel.refresh_all()

    def _apply_accent(self, animate: bool = True) -> None:
        palette = self._cover_palette if self.db.get("adaptive_accent") else None
        styles.accents().set_palette(palette, animate)

    def set_theme(self, key: str) -> None:
        self.db.set("theme", styles.normalize_theme(key))
        self._apply_theme()
        self.show_status(f"Theme: {styles.THEMES[styles.theme_key()]['name']}", 2500)

    def next_theme(self) -> None:
        keys = list(styles.THEMES)
        self.set_theme(keys[(keys.index(styles.theme_key()) + 1) % len(keys)])

    def _retheme_tabs(self) -> None:
        """Tab icons are pixmaps in the colours of the theme they were made in."""
        for view in self.views():
            if view.pmodel.smart_id is not None:
                self.tabs.setTabIcon(self.tabs.indexOf(view), self._smart_icon())

    @staticmethod
    def _smart_icon():
        return styles.make_icon("spark", styles.current()["theme_accent"], 48)

    def _refresh_playing_row(self) -> None:
        if self.play_model is not None and self.play_model.playing is not None:
            self.play_model.refresh_item(self.play_model.playing)

    def set_visualizer(self, mode: str) -> None:
        self.db.set("visualizer", mode)
        self._show_visualizer_mode(mode)
        self.show_status("Visualizer: " + dict(VIS_MODES)[mode], 2500)

    def _show_visualizer_mode(self, mode: str) -> None:
        mode = mode if mode in VIS_ICONS else "bars"
        self.visualizer.set_mode(mode)
        if self.stage is not None:
            self.stage.visualizer.set_mode(mode)
        self.top.b_visual.set_kind(VIS_ICONS[mode])
        manager().describe(self.top.b_visual, f"Visualizer: {dict(VIS_MODES)[mode]}, click for the next style",
                           "visualizer")
        self.visual_actions[mode].setChecked(True)

    def next_visualizer(self) -> None:
        keys = [k for k, _ in VIS_MODES]
        self.set_visualizer(keys[(keys.index(self.visualizer.mode) + 1) % len(keys)])

    def _lazy_set(self, key: str, value) -> None:
        self._prefs[key] = value
        self._prefs_timer.start()

    def _flush_prefs(self) -> None:
        prefs, self._prefs = self._prefs, {}
        self.db.set_many(prefs)

    def _update_play_icon(self) -> None:
        playing = self.engine.state == "playing"
        self.b_play.set_kind("pause" if playing else "play")
        self.tray_play.setText("Pause" if playing else "Play")

    def _update_repeat_button(self) -> None:
        self.b_repeat.set_kind(REPEAT_ICONS[self.repeat_mode], "accent" if self.repeat_mode else "dim")
        manager().describe(self.b_repeat, REPEAT_NAMES[self.repeat_mode] + ", click to change", "repeat")

    # ------------------------------------------------------------- pages
    def show_panel(self, key: str) -> None:
        """Rail navigation: a side panel next to the playlists, or Insights."""
        if key == "insights":
            self.side_card.hide()
            self.pages.setCurrentWidget(self._insights_page())
        else:
            if key not in [entry[0] for entry in self.PANELS]:
                key = "collection"
            self._last_panel = key
            self._lazy_set("side_panel", key)
            self.side.setCurrentWidget(self.panel(key))
            self.side_card.show()
            self._refresh_page(leave_insights=True)
        self.rail.set_current(key)

    def _needs_welcome(self) -> bool:
        return (not self._welcome_dismissed and not self.collection.tracks
                and not any(v.pmodel.items for v in self.views()))

    def _in_insights(self) -> bool:
        return self.insights is not None and self.pages.currentWidget() is self.insights

    def _refresh_page(self, leave_insights: bool = False) -> None:
        if self._in_insights() and not leave_insights:
            return
        self.pages.setCurrentWidget(self.welcome if self._needs_welcome() else self.playlist_page)

    def _show_playlists(self) -> None:
        """Something happened in a playlist: make sure it can be seen."""
        if self._in_insights():
            self.show_panel(self._last_panel)

    def toggle_library_view(self) -> None:
        self.show_panel("collection")
        self.collection.switch.set_current("list" if self.collection.switch.current() == "grid" else "grid")

    def focus_search(self) -> None:
        self.show_panel("collection")
        self.collection.search.setFocus()
        self.collection.search.selectAll()

    def browse_library(self, field: str, name: str) -> None:
        self.show_panel("collection")
        self.collection.search.setText(f'{field}:"{name.split(chr(34))[0]}"')

    def create_playlist(self) -> None:
        self._welcome_dismissed = True
        self.new_playlist_tab()
        self._refresh_page()

    # ------------------------------------------------------------- stage, mini-player, palette
    def _on_screen(self) -> bool:
        return self.isVisible() and not self.isMinimized()

    def _stage_open(self) -> bool:
        return self.stage is not None and self.stage.isVisible()

    def _sync_animations(self) -> None:
        """The analyzer only runs while music plays and somebody can see it."""
        self.visualizer.set_active(self.engine.state == "playing" and self._on_screen() and not self._stage_open())

    def _push_position(self) -> None:
        """Bring a window that was just opened up to date."""
        if self.engine.state != "stopped":
            self._on_position(self.engine.position(), self.engine.duration())

    def toggle_stage(self) -> None:
        if self._stage_open():
            self.stage.close()
            return
        if self.stage is None:
            from ui_stage import StageWindow
            s = self.stage = StageWindow(self.engine, self)
            s.playPause.connect(self.play_pause)
            s.nextTrack.connect(self.next_track)
            s.prevTrack.connect(self.prev_track)
            s.stopRequested.connect(self.stop)
            s.shuffleToggled.connect(self.act_shuffle.toggle)
            s.repeatCycled.connect(self.cycle_repeat)
            s.muteToggled.connect(self.b_mute.toggle)
            s.volumeChanged.connect(self._stage_volume)
            s.seekRequested.connect(self.seek_to)
            s.paletteRequested.connect(lambda: self.command_palette.open_on(self.stage))
            s.visualizer.modeRequested.connect(self.next_visualizer)
            s.closed.connect(self._stage_closed)
        s = self.stage
        s.set_track(self._now)
        s.set_cover(self._cover)
        s.set_state(self.engine.state)
        s.set_muted(self.b_mute.isChecked())
        s.set_volume(self.volume.value())
        s.lyrics.set_lyrics(*self._lyrics)
        s.seek.setPeaks(self._peaks)
        s.visualizer.set_mode(self.visualizer.mode)
        s.open_on(self)
        self._sync_animations()
        self._push_position()

    def _stage_closed(self) -> None:
        self._sync_animations()
        if self._on_screen() and not self._quitting:
            self.activateWindow()
            self._push_position()

    def toggle_mini(self) -> None:
        if self.mini is not None and self.mini.isVisible():
            self.show_window()
            return
        if self.mini is None:
            from ui_miniplayer import MiniPlayer
            m = self.mini = MiniPlayer(bool(self.db.get("mini_pinned")))
            m.setWindowIcon(self.windowIcon())
            m.playPause.connect(self.play_pause)
            m.nextTrack.connect(self.next_track)
            m.prevTrack.connect(self.prev_track)
            m.expandRequested.connect(self.show_window)
            m.pinChanged.connect(lambda on: self.db.set("mini_pinned", on))
            m.moved.connect(lambda pos: self.db.set("mini_pos", [pos.x(), pos.y()]))
        if self._stage_open():
            self.stage.close()
        self.mini.set_track(self._now)
        self.mini.set_cover(self._cover)
        self.mini.set_state(self.engine.state)
        self.mini.place(self.db.get("mini_pos"))
        self.mini.show()
        self.hide()
        self._push_position()

    def open_palette(self) -> None:
        self.command_palette.open_on(self)

    def _palette_entries(self) -> list[dict]:
        def entry(kind, title, sub, icon, run, alt=None) -> dict:
            return {"kind": kind, "title": title, "sub": sub, "icon": icon, "run": run, "alt": alt}

        def main(fn):
            """Commands that need the main window leave the stage first."""
            def go():
                if self._stage_open():
                    self.stage.close()
                if not self._on_screen():
                    self.show_window()
                fn()
            return go

        commands = [
            ("Play / Pause", "play_pause", "play", self.play_pause), ("Next Track", "next_track", "next", self.next_track),
            ("Previous Track", "prev_track", "prev", self.prev_track), ("Stop", "stop", "stop", self.stop),
            ("Toggle Shuffle", "shuffle", "shuffle", self.act_shuffle.toggle),
            ("Stage Mode", "stage", "stage", self.toggle_stage), ("Mini-Player", "mini", "mini", self.toggle_mini),
            ("Insights / Listening Stats", "view_insights", "insights", main(lambda: self.show_panel("insights"))),
            ("Studio Pro Equalizer", "equalizer", "eq", main(self.show_equalizer)),
            ("Audio Output", "output", "output", main(self.show_outputs)),
            ("Library: List / Album Grid", "library_layout", "grid", main(self.toggle_library_view)),
            ("Settings", "settings", "gear", main(self.show_settings)),
            ("Keyboard Shortcuts", "", "gear", main(lambda: self.show_settings("Keyboard Shortcuts"))),
            ("Jump to Playing Track", "jump_to_playing", "note", main(self.jump_to_playing)),
            ("Add Music Folder", "add_library_folder", "folder", main(self.browse_library_folder)),
            ("Add Files to Playlist", "add_files", "plus", main(self.add_files_dialog)),
            ("New Playlist", "new_playlist", "playlist", main(self.create_playlist)),
            ("Rescan Library", "rescan", "library", self.scanner.scan_all),
            ("Album Cover Manager", "cover_manager", "disc", main(self.show_cover_manager)),
            ("Diagnostic Logs", "logs", "list", main(self.show_logs)),
            (f"About {APP_NAME}", "", "spark", main(self.about)),
        ]
        out = [entry("Command", title, manager().text(action) if action else "", icon, run)
               for title, action, icon, run in commands]
        out += [entry("Command", name, "Repeat mode", REPEAT_ICONS[i], lambda i=i: self.set_repeat(i))
                for i, name in enumerate(REPEAT_NAMES)]
        out += [entry("Command", f"Visualizer: {label}", "", VIS_ICONS[key],
                      lambda k=key: self.set_visualizer(k)) for key, label in VIS_MODES]
        out += [entry("Mix", label, tip, icon, main(lambda k=kind: self.start_mix(k)))
                for kind, (label, icon, tip) in automix.MIXES.items()]
        out += [entry("Theme", f"Theme: {t['name']}", "", "swatch", lambda k=key: self.set_theme(k))
                for key, t in styles.THEMES.items()]
        out.append(entry("EQ", "Equalizer: Off", "", "eq", self._eq_off))
        out += [entry("EQ", f"Equalizer: {name}", "Switch on with this preset", "eq",
                      lambda n=name: self._eq_preset(n)) for name in dict.fromkeys([*dsp.EQ_PRESETS, *self.db.eq_presets()])]
        out += [entry("Playlist", p["name"], f"{p['n']} tracks", "playlist",
                      main(lambda pid=p["id"]: self.open_playlist(pid)),
                      main(lambda pid=p["id"]: self._play_playlist(pid))) for p in self.db.playlists()]
        out += [entry("Playlist", s["name"], "Smart playlist", "spark",
                      main(lambda sid=s["id"]: self.open_smart(sid))) for s in self.db.smart_playlists()]

        tracks = self.collection.tracks
        if self._library_entries[0] is not tracks:      # rebuilt only after a library change
            artists: dict[str, list] = {}
            albums: dict[tuple, list] = {}
            songs = []
            for t in tracks:
                path, artist, album = t["path"], t.get("artist") or "", t.get("album") or ""
                if artist:
                    artists.setdefault(artist.lower(), [artist, []])[1].append(path)
                if album:
                    owner = t.get("albumartist") or artist
                    albums.setdefault((album.lower(), owner.lower()), [album, owner, []])[2].append(path)
                songs.append(entry("Track", t.get("title") or os.path.basename(path),
                                   " — ".join(x for x in (artist, album) if x), "note",
                                   lambda p=path: self.play_library_track(p),
                                   lambda p=path: self.add_paths([p], "queue_next")))
            library = [entry("Artist", name, f"{len(paths)} tracks", "user",
                             main(lambda n=name: self.browse_library("artist", n)),
                             main(lambda n=name, ps=paths: self._play_paths(n, ps)))
                       for name, paths in artists.values()]
            library += [entry("Album", album, owner, "disc",
                              main(lambda n=album: self.browse_library("album", n)),
                              main(lambda n=album, ps=paths: self._play_paths(n, ps)))
                        for album, owner, paths in albums.values()]
            self._library_entries = (tracks, library + songs)
        return out + self._library_entries[1]

    # ------------------------------------------------------------- equalizer and DSP
    def _load_dsp(self) -> None:
        """Play with the stored DSP settings; an open panel shows them as well."""
        if self.studio is not None:
            self.studio.load()
        else:
            self.engine.configure_dsp(dsp.load_settings(self.db))
        self._mark_eq(bool(self.db.get("eq_enabled")))

    def _mark_eq(self, on: bool) -> None:
        """The button lights up while the DSP changes the sound, panel open or not."""
        self.b_eq.set_kind("eq", "accent" if on else "text")

    def _eq_off(self) -> None:
        self._flush_dsp()
        self.db.set("eq_enabled", False)
        self._load_dsp()
        self.show_status("Equalizer off", 3000)

    def _eq_preset(self, name: str) -> None:
        self._flush_dsp()
        if dsp.use_preset(self.db, name) is not None:
            self._load_dsp()
            self.show_status(f"Equalizer: {name}", 3000)

    def toggle_dsp(self) -> None:
        if self.db.get("eq_enabled"):
            self._eq_off()
            return
        self._flush_dsp()
        self.db.set("eq_enabled", True)
        self._load_dsp()
        self.show_status("Equalizer on", 3000)

    def _flush_dsp(self) -> None:
        if self.studio is not None:
            self.studio.flush()

    def show_equalizer(self) -> None:
        self._show_studio(True)

    def toggle_equalizer(self) -> None:
        self._show_studio(self.studio is None or self.studio.isHidden())

    def _show_studio(self, on: bool) -> None:
        if on and self.studio is None:
            from ui_equalizer import StudioPanel
            self.studio = StudioPanel(self.engine, self.db)
            self.studio.closed.connect(lambda: self._show_studio(False))
            self.studio.enabledChanged.connect(self._mark_eq)
            self._column.insertWidget(1, self.studio)
        if self.studio is not None:
            if not on and self.studio.isAncestorOf(QApplication.focusWidget() or self):
                self.current_view().setFocus()
            self.studio.setVisible(on)
        self.b_eq.setChecked(on)
        self._lazy_set("studio_open", on)
        self._fit_studio()

    def _fit_studio(self) -> None:
        """Share the height: a window too low for the lists and the panel shows the panel."""
        if self.studio is None or self.studio.isHidden():
            self.body.show()
            return
        area = self._column.contentsRect()
        free = area.height() - self.header.height() - 2 * self._column.spacing()
        self.body.setVisible(self.studio.fit(area.width(), free))

    def play_library_track(self, path: str) -> None:
        """Play a track: in place if the current playlist has it, else append it."""
        view = self.current_view()
        for row, rd in enumerate(view.pmodel.items):
            if rd.get("path") == path:
                self._view_play(view, row)
                return
        self.add_paths([path], "append_play")

    def play_album(self, paths: list[str]) -> None:
        """Put an album into the current playlist and play it.  One that is there already
        is played where it is, instead of adding it a second time."""
        view = self.current_view()
        rows = [rd.get("path") for rd in view.pmodel.items]
        for row, path in enumerate(rows):
            if path == paths[0] and rows[row:row + len(paths)] == paths:
                self._show_playlists()
                self._view_play(view, row)
                view.scrollTo(view.pmodel.index(row, 0), QAbstractItemView.PositionAtTop)
                return
        self.add_paths(paths, "append_play")

    def _play_paths(self, name: str, paths: list[str]) -> None:
        def done(items):
            if items:
                view = self.new_playlist_tab(name, items)
                self._view_play(view, 0)

        run_async(build_items, self.db, list(paths), local=True, on_done=done,
                  on_error=lambda e: self.show_status(f"Could not add files: {e}", 6000))

    def _play_playlist(self, pid: int) -> None:
        self.open_playlist(pid)
        view = self.current_view()
        if view.pmodel.pid == pid:
            self._view_play(view, 0)

    # ------------------------------------------------------------- auto-mix
    def _mix_view(self, kind: str, name: str) -> PlaylistView:
        """The mix reuses its own playlist; the id (not the name) identifies it,
        so a playlist the user happens to call the same is never overwritten."""
        ids = self.db.get("mix_playlists") or {}
        pid = ids.get(kind)
        if pid is not None and self.db.playlist_name(int(pid)) is not None:
            self.open_playlist(int(pid))
            view = self.current_view()
            if view.pmodel.pid == int(pid):
                return view
        view = self.new_playlist_tab(name)
        ids[kind] = view.pmodel.pid
        self.db.set("mix_playlists", ids)
        return view

    def start_mix(self, kind: str) -> None:
        label = automix.MIXES[kind][0]
        tracks = self.db.all_tracks()
        playing = self.engine.state != "stopped" and self.play_item is not None
        if kind == "similar":
            selected = [] if playing else self.current_view().selected_items()
            seed = self.play_item if playing else selected[0] if selected else automix.pick_seed(tracks)
            rows = automix.similar_vibe(tracks, seed) if seed else []
            if len(rows) < 2:
                self.show_status("Similar Vibe: nothing similar in the library (it needs genre or artist tags)", 7000)
                return
        elif kind == "forgotten":
            rows = automix.forgotten_favorites(tracks)
            if not rows:
                self.show_status("Forgotten Favorites: rate tracks with 4+ stars or play them a few times first", 7000)
                return
        else:
            rows = automix.lossless_showcase(tracks)
            if not rows:
                self.show_status("Lossless Showcase: no lossless files (FLAC, ALAC, WAV…) in the library", 7000)
                return
        keep_playing = kind == "similar" and playing
        model = self._mix_view(kind, label).pmodel
        self.user_queue = [(m, r) for m, r in self.user_queue if m is not model]
        self._shuffle_played.pop(model, None)
        model.set_items([{k: v for k, v in r.items() if not k.startswith("_")} for r in rows])
        if keep_playing:
            # The seed is row 0 of the mix: carry on from there without a restart.
            if self.play_model is not None and self.play_model is not model:
                self.play_model.set_playing(None)
            self.play_model, self.play_item = model, model.items[0]
            model.set_playing(self.play_item)
            self._shuffle_played[model] = {id(self.play_item): self.play_item}
        self._model_changed(model)
        self._show_playlists()
        if not keep_playing:
            self._fail_streak = 0
            self.play_row(model, model.items[0])
        self.show_status(f"{label}: {len(rows)} tracks", 5000)

    # ------------------------------------------------------------- tabs
    def views(self) -> list[PlaylistView]:
        return [self.tabs.widget(i) for i in range(self.tabs.count())
                if isinstance(self.tabs.widget(i), PlaylistView)]

    def current_view(self) -> PlaylistView:
        v = self.tabs.currentWidget()
        if not isinstance(v, PlaylistView):
            v = self.new_playlist_tab()
        return v

    def _make_view(self, model: PlaylistModel) -> PlaylistView:
        view = PlaylistView(model)
        widths = self.db.get("column_widths") or {}
        hidden = set(self.db.get("hidden_columns") or [])
        for key, _ in COLUMNS:
            view.setColumnWidth(COL[key], int(widths.get(key, DEFAULT_WIDTHS[key])))
            view.setColumnHidden(COL[key], key in hidden)
        view.horizontalHeader().sectionResized.connect(self._column_resized)
        view.horizontalHeader().customContextMenuRequested.connect(
            lambda pos, v=view: self._header_menu(v, pos))
        view.customContextMenuRequested.connect(lambda pos, v=view: self._row_menu(v, pos))
        view.playRequested.connect(self._view_play)
        view.deleteRequested.connect(self.remove_selected)
        view.pathsDropped.connect(lambda v, paths, row: self.add_paths(paths, "append", v.pmodel, row))
        view.rowsCopied.connect(lambda v, items, row: v.pmodel.insert_items(row, items))
        model.changed.connect(lambda m=model: self._model_changed(m))
        model.ratingChanged.connect(self._rating_changed)
        return view

    def _label_tab(self, view: PlaylistView) -> None:
        index, name = self.tabs.indexOf(view), view.pmodel.name
        self.tabs.setTabText(index, styles.one_line(name).replace("&", "&&"))   # "R&B" is no mnemonic
        self.tabs.setTabToolTip(index, styles.plain_tip(name))

    def new_playlist_tab(self, name: str | None = None, items: list[dict] | None = None,
                         pid: int | None = None, smart_id: int | None = None,
                         activate: bool = True) -> PlaylistView:
        if name is None:
            existing = {v.pmodel.name for v in self.views()}
            n = 1
            while f"Playlist {n}" in existing:
                n += 1
            name = f"Playlist {n}"
        if pid is None and smart_id is None:
            pid = self.db.create_playlist(name)
        model = PlaylistModel(name, pid, smart_id, self)
        if items:
            model.set_items(items)
        view = self._make_view(model)
        self._add_tab(view, activate)
        if pid is not None and items:
            self._mark_dirty(model)
        self._save_open_tabs()
        self.playlists_panel.refresh()
        return view

    def _add_tab(self, view: PlaylistView, activate: bool) -> None:
        idx = self.tabs.addTab(view, "")
        self._label_tab(view)
        if view.pmodel.smart_id is not None:
            self.tabs.setTabIcon(idx, self._smart_icon())
        if activate:
            self.tabs.setCurrentIndex(idx)
            self._show_playlists()
        self._refresh_page()

    def open_playlist(self, pid: int) -> None:
        for v in self.views():
            if v.pmodel.pid == pid:
                self.tabs.setCurrentWidget(v)
                self._show_playlists()
                return
        name = self.db.playlist_name(pid)
        if name is None:
            return
        model = PlaylistModel(name, pid, None, self)
        model.set_items(self.db.load_playlist_items(pid))
        self._add_tab(self._make_view(model), True)
        self._save_open_tabs()

    def open_smart(self, sid: int, activate: bool = True) -> None:
        sp = next((s for s in self.db.smart_playlists() if s["id"] == sid), None)
        if sp is None:
            return
        items = self.db.evaluate_smart(sp["definition"])
        for v in self.views():
            if v.pmodel.smart_id == sid:
                m = v.pmodel
                m.name = sp["name"]
                playing = m.playing
                m.set_items(items)
                if playing is not None:     # the refreshed rows are new dicts: find the track again
                    row = next((r for r in m.items if r.get("path") == playing.get("path")), None)
                    m.set_playing(row)
                    if row is not None and self.play_model is m and self.play_item is playing:
                        self.play_item = row
                    self._requeue_next()
                self._label_tab(v)
                if activate:
                    self.tabs.setCurrentWidget(v)
                    self._show_playlists()
                self._apply_playlist_filter()
                return
        model = PlaylistModel(sp["name"], None, sid, self)
        model.set_items(items)
        self._add_tab(self._make_view(model), activate)
        self._save_open_tabs()

    def close_tab(self, index: int) -> None:
        view = self.tabs.widget(index)
        if isinstance(view, PlaylistView):
            model = view.pmodel
            if model in self._dirty_models:
                self._save_dirty()
            self.tabs.removeTab(index)
            view.deleteLater()
            self._release_model(model)
        if self.tabs.count() == 0:
            self.new_playlist_tab()
        self._save_open_tabs()

    def _release_model(self, model: PlaylistModel) -> None:
        """Let go of a closed tab's model.  A track that is playing from it plays on
        (play_model keeps the model alive until something else starts)."""
        PlaylistView.registry.pop(id(model), None)
        self._dirty_models.discard(model)
        self._saving.pop(model, None)
        self._shuffle_played.pop(model, None)
        self.history = [(m, r) for m, r in self.history if m is not model]
        queued = len(self.user_queue)
        self.user_queue = [(m, r) for m, r in self.user_queue if m is not model]
        for signal in (model.changed, model.ratingChanged):
            try:
                signal.disconnect()
            except (RuntimeError, TypeError):
                pass
        model.setParent(None)
        if queued != len(self.user_queue):
            self._requeue_next()

    def rename_tab(self, index: int) -> None:
        view = self.tabs.widget(index)
        if not isinstance(view, PlaylistView):
            return
        m = view.pmodel
        if m.smart_id is not None:
            self.open_smart(m.smart_id)
            return
        name, ok = QInputDialog.getText(self, "Rename Playlist", "Name:", text=m.name)
        if ok and name.strip():
            m.name = name.strip()
            self._label_tab(view)
            if m.pid is not None:
                self.db.rename_playlist(m.pid, m.name)
            self.playlists_panel.refresh()

    def _playlists_changed(self) -> None:
        existing = {p["id"]: p["name"] for p in self.db.playlists()}
        smart = {s["id"] for s in self.db.smart_playlists()}
        for v in list(self.views()):
            m = v.pmodel
            if m.pid is not None:
                if m.pid not in existing:
                    m.pid = None
                    self.close_tab(self.tabs.indexOf(v))
                else:
                    m.name = existing[m.pid]
                    self._label_tab(v)
            elif m.smart_id is not None and m.smart_id not in smart:
                self.close_tab(self.tabs.indexOf(v))

    def _tab_changed(self, _index: int) -> None:
        self._apply_playlist_filter()
        self._lazy_set("current_tab", self.tabs.currentIndex())

    def _save_open_tabs(self) -> None:
        tabs = []
        for v in self.views():
            if v.pmodel.pid is not None:
                tabs.append({"pid": v.pmodel.pid})
            elif v.pmodel.smart_id is not None:
                tabs.append({"smart": v.pmodel.smart_id})
        self.db.set("open_tabs", tabs)

    def _restore_tabs(self) -> None:
        saved_index = int(self.db.get("current_tab") or 0)
        for t in self.db.get("open_tabs") or []:
            if "pid" in t:
                self.open_playlist(int(t["pid"]))
            elif "smart" in t:
                self.open_smart(int(t["smart"]), activate=False)
        if self.tabs.count() == 0:
            existing = self.db.playlists()
            if existing:
                self.open_playlist(existing[0]["id"])
            else:
                self.new_playlist_tab()
        if 0 <= saved_index < self.tabs.count():
            self.tabs.setCurrentIndex(saved_index)

    def _model_changed(self, model: PlaylistModel) -> None:
        if model.pid is not None:
            self._mark_dirty(model)
        if model is self.play_model and self.engine.state != "stopped":
            self._requeue_next()
        if self.pl_filter.text():
            self._apply_playlist_filter()
        self._refresh_page()

    def _mark_dirty(self, model: PlaylistModel) -> None:
        self._dirty_models.add(model)
        self._saving.pop(model, None)        # what a worker may be writing is out of date
        self._save_timer.start()

    def _autosave(self) -> None:
        """Write changed playlists in a worker; 5,000 rows would stop the window for 70 ms.
        They stay dirty until that is done, so that quitting meanwhile saves them itself."""
        for m in list(self._dirty_models):
            if m.pid is None or m in self._saving:
                continue
            order = self._saving[m] = self.db.save_order()
            run_async(self.db.save_playlist_items, m.pid, [dict(it) for it in m.items], order, local=True,
                      on_done=lambda _r, m=m, order=order: self._autosaved(m, order),
                      on_error=lambda _exc, m=m: self._saving.pop(m, None))

    def _autosaved(self, model: PlaylistModel, order: int) -> None:
        if self._saving.get(model) == order:
            del self._saving[model]
            self._dirty_models.discard(model)
        self.playlists_panel.refresh()

    def _save_dirty(self) -> None:
        """Save now: the tab or the program is being closed."""
        for m in list(self._dirty_models):
            if m.pid is not None:
                self.db.save_playlist_items(m.pid, m.items)
        self._dirty_models.clear()
        self._saving.clear()
        self.playlists_panel.refresh()

    def _apply_playlist_filter(self) -> None:
        view = self.tabs.currentWidget()
        if not isinstance(view, PlaylistView):
            return
        filters, words = parse_query(self.pl_filter.text())
        active = bool(filters or words)
        if not active and not view.filtered:
            return
        view.filtered = active
        for r, item in enumerate(view.pmodel.items):
            view.setRowHidden(r, active and not track_matches(item, filters, words))
        view.viewport().update()        # the "no match" hint

    def _column_resized(self, index: int, _old: int, new: int) -> None:
        if new <= 0:
            return
        widths = self._prefs.get("column_widths") or self.db.get("column_widths") or {}
        widths[COLUMNS[index][0]] = new
        self._lazy_set("column_widths", widths)

    def _header_menu(self, view: PlaylistView, pos) -> None:
        hidden = set(self.db.get("hidden_columns") or [])
        m = Menu(self)
        for key, label in COLUMNS:
            a = m.addAction(label)
            a.setCheckable(True)
            a.setChecked(key not in hidden)
            a.toggled.connect(lambda on, k=key: self._toggle_column(k, on))
        m.run(view.horizontalHeader().mapToGlobal(pos))

    def _toggle_column(self, key: str, visible: bool) -> None:
        hidden = set(self.db.get("hidden_columns") or [])
        if visible:
            hidden.discard(key)
        else:
            hidden.add(key)
        self.db.set("hidden_columns", sorted(hidden))
        for v in self.views():
            v.setColumnHidden(COL[key], not visible)
            if visible and v.columnWidth(COL[key]) < 20:
                v.setColumnWidth(COL[key], DEFAULT_WIDTHS[key])

    # ------------------------------------------------------------- adding
    def add_paths(self, paths: list[str], mode: str = "append", model: PlaylistModel | None = None,
                  row: int = -1) -> None:
        if not paths:
            return
        self.show_status(f"Adding {len(paths)} item(s)…")
        run_async(build_items, self.db, paths,
                  on_done=lambda items: self.add_items(items, mode, model, row),
                  on_error=lambda e: self.show_status(f"Could not add files: {e}", 6000))

    def add_items(self, items: list[dict], mode: str = "append", model: PlaylistModel | None = None,
                  row: int = -1) -> None:
        if not items:
            self.show_status("No playable files found", 4000)
            return
        if mode == "new_tab":
            first = items[0]
            name = first.get("album") or first.get("artist") or "New Playlist"
            self.new_playlist_tab(name, items)
            self.show_status(f"Opened {len(items)} track(s) in a new playlist", 4000)
            return
        if mode != "queue_next":      # queueing in passing must not leave Insights
            self._show_playlists()
        if model is None:
            model = self.current_view().pmodel
        if mode == "replace_play":
            if model is self.play_model:
                self.user_queue = [(m, r) for m, r in self.user_queue if m is not model]
            model.clear()
            row = -1
        if mode == "queue_next":
            # never queue into a playlist whose tab was closed: nobody would see it
            is_open = any(v.pmodel is self.play_model for v in self.views())
            target = self.play_model if is_open else model
            prow = target.row_of(self.play_item)
            last_q = [r for m, r in self.user_queue if m is target]
            if last_q:
                prow = max(prow, max(target.row_of(r) for r in last_q))
            inserted = target.insert_items(prow + 1 if prow >= 0 else -1, items)
            self.user_queue.extend((target, r) for r in inserted)
            self._requeue_next()
            self.show_status(f"Queued {len(inserted)} track(s)", 3000)
            if self.engine.state == "stopped" and inserted and self.play_item is None:
                self.play_row(target, inserted[0])
            return
        inserted = model.insert_items(row, items)
        self.show_status(f"Added {len(inserted)} track(s)", 3000)
        if mode in ("append_play", "replace_play") and inserted:
            self.play_row(model, inserted[0])

    def open_paths(self, paths: list[str], play: bool = True) -> None:
        """Entry point for command-line / file-association / second-instance files."""
        self.add_paths(paths, "append_play" if play else "append")

    def add_files_dialog(self) -> None:
        exts = " ".join(f"*{e}" for e in sorted(AUDIO_EXTS))
        files, _ = QFileDialog.getOpenFileNames(self, "Add Files", "",
                                                f"Audio files ({exts});;Playlists (*.m3u *.m3u8 *.pls *.xspf);;All files (*)")
        if files:
            self.add_paths(files)

    def add_folder_dialog(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, "Add Folder")
        if folder:
            self.add_paths([folder])

    # --- library folders and onboarding
    def browse_library_folder(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, "Choose a Music Folder")
        if folder:
            self.add_library_folders([folder])

    def add_library_folders(self, folders: list[str]) -> None:
        """Add folders to the library and scan them."""
        folders = [os.path.normpath(f) for f in folders if os.path.isdir(f)]
        if not folders:
            return
        known = self.db.get("library_folders") or []
        new = [f for f in folders if not any(is_under(f, k) for k in known)]
        if new:
            self.db.set("library_folders", known + new)
        self._onboarding = self._needs_welcome()
        self.scanner.scan_paths(folders)

    def _welcome_drop(self, paths: list[str]) -> None:
        folders = [p for p in paths if not is_audio_file(p) and os.path.isdir(p)]
        known = set(folders)
        files = [p for p in paths if p not in known]
        if folders:
            self.add_library_folders(folders)
        if files:
            self.add_paths(files)

    def add_url_dialog(self) -> None:
        url, ok = QInputDialog.getText(self, "Add Stream URL", "Stream or playlist URL:")
        if ok and url.strip().startswith(("http://", "https://")):
            name = url.strip()
            run_async(resolve_stream_url, url.strip(),
                      on_done=lambda u: self.add_items([radio_item(name, u)], "append"),
                      on_error=lambda e: self.show_status(f"Stream error: {e}", 6000))

    def import_playlist(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "Import Playlist", "", PLAYLIST_FILTER)
        if not path:
            return
        name = os.path.splitext(os.path.basename(path))[0]

        def done(items):
            self.new_playlist_tab(name, items)
            self.show_status(f"Imported {len(items)} track(s) from {os.path.basename(path)}", 5000)

        run_async(build_items, self.db, [path], on_done=done,
                  on_error=lambda e: QMessageBox.warning(self, "Import", f"Import failed:\n{e}"))

    def _export(self, name: str, items: list[dict]) -> None:
        path, _ = QFileDialog.getSaveFileName(self, "Save Playlist As", f"{name}.m3u8", PLAYLIST_FILTER)
        if not path:
            return
        if not os.path.splitext(path)[1]:
            path += ".m3u8"
        try:
            write_playlist(path, items)
            self.show_status(f"Saved {len(items)} track(s) to {path}", 5000)
        except Exception as exc:
            QMessageBox.warning(self, "Export", f"Could not save playlist:\n{exc}")

    def export_current(self) -> None:
        m = self.current_view().pmodel
        self._export(m.name, m.items)

    def export_playlist_id(self, pid: int) -> None:
        self._export(self.db.playlist_name(pid) or "playlist", self.db.load_playlist_items(pid))

    # ------------------------------------------------------------- playback logic
    def replaygain_db(self, t: dict) -> float:
        mode = self.db.get("replaygain_mode")
        if mode == "off":
            return 0.0
        gain = t.get("rg_album_gain") if mode == "album" else None
        peak = t.get("rg_album_peak") if mode == "album" else None
        if gain is None:
            gain, peak = t.get("rg_track_gain"), t.get("rg_track_peak")
        if gain is None:
            return 0.0
        try:
            gain = float(gain) + float(self.db.get("replaygain_preamp") or 0.0)
        except (TypeError, ValueError):     # unusable tag: play at the normal level
            return 0.0
        if not math.isfinite(gain):
            return 0.0
        if self.db.get("replaygain_noclip") and peak:
            try:
                peak = float(peak)
                if peak > 0:
                    gain = min(gain, -20.0 * math.log10(peak))
            except (TypeError, ValueError):
                pass
        return gain

    def make_item(self, model: PlaylistModel, rd: dict) -> dict:
        item = {k: v for k, v in rd.items() if not k.startswith("_")}
        item["gain_db"] = self.replaygain_db(rd)
        item["_model"] = model
        item["_row"] = rd
        return item

    def play_row(self, model: PlaylistModel, rd: dict, start: float = 0.0) -> None:
        if self.play_model is not None and self.play_model is not model:
            self.play_model.set_playing(None)
        self.play_model = model
        self.play_item = rd
        model.set_playing(rd)
        if not self.engine.play(self.make_item(model, rd), start):
            model.set_playing(None)       # no audio output; the engine reported why
            self._show_now_playing(None)

    def _view_play(self, view: PlaylistView, row: int) -> None:
        if 0 <= row < len(view.pmodel.items):
            self._fail_streak = 0
            rd = view.pmodel.items[row]
            rd.pop("_failed", None)
            self.play_row(view.pmodel, rd)

    def compute_next(self, user: bool = False, base: tuple | None = None):
        live = []
        for m, r in self.user_queue:
            if m.row_of(r) >= 0:
                live.append((m, r))
        self.user_queue = live
        for m, r in self.user_queue:
            if r is not self.play_item and not r.get("_failed"):
                return m, r
        model, cur = base if base else (self.play_model, self.play_item)
        if model is None:
            return None
        if not user and base is None:
            if self.repeat_mode == REPEAT_TRACK and cur is not None and model.row_of(cur) >= 0 \
                    and not cur.get("_failed"):
                return model, cur
            if self.repeat_mode == REPEAT_STOP_AFTER:
                return None
        items = model.items
        if not items:
            return None
        if self.shuffle:
            played = self._shuffle_played.setdefault(model, {})
            cands = [r for r in items if id(r) not in played and r is not cur and not r.get("_failed")]
            if not cands and (self.repeat_mode == REPEAT_PLAYLIST or user):
                played.clear()
                cands = [r for r in items if r is not cur and not r.get("_failed")]
            return (model, random.choice(cands)) if cands else None
        idx = model.row_of(cur)
        n = len(items)
        for step in range(1, n + 1):
            j = idx + step
            if j >= n:
                if self.repeat_mode != REPEAT_PLAYLIST and not (user and self.repeat_mode == REPEAT_TRACK):
                    return None
                j %= n
            if not items[j].get("_failed"):
                return model, items[j]
        return None

    def _on_next_needed(self) -> None:
        nxt = self.compute_next()
        self.engine.queue_next(self.make_item(*nxt) if nxt else None)

    def _requeue_next(self) -> None:
        if self.engine.state != "stopped":
            self._on_next_needed()

    def _on_track_started(self, item: dict) -> None:
        model, rd = item.get("_model"), item.get("_row")
        if model is None or rd is None:
            return
        self.seek.cancel_drag()      # the drag was about the previous track
        self._fail_streak = 0
        log.info("Now playing: %s", log_name(rd.get("path", "")))
        if self.play_model is not None and self.play_model is not model:
            self.play_model.set_playing(None)
        self.play_model, self.play_item = model, rd
        model.set_playing(rd)
        self.user_queue = [(m, r) for m, r in self.user_queue if r is not rd]
        self._shuffle_played.setdefault(model, {})[id(rd)] = rd
        if not self.history or self.history[-1][1] is not rd:
            self.history.append((model, rd))
            del self.history[:-200]
        if item.get("duration") and not rd.get("duration"):
            rd["duration"] = item["duration"]
        if not is_url(rd.get("path", "")):
            self.db.mark_played(rd["path"])
            rd["playcount"] = int(rd.get("playcount") or 0) + 1
            rd["lastplayed"] = int(time.time())
            model.refresh_item(rd)
        self._last_pos = 0.0
        self._record_listen()
        self._listen_track = dict(rd)
        self._started_at = int(time.time())
        self._scrobbled = False
        self._show_now_playing(dict(rd, gain_db=item.get("gain_db", 0.0)))
        self.scrobbler.now_playing(rd)
        if self.db.get("track_notifications") in ("tray", "always"):
            self.notification_timer.start()         # starts again with every skip

    def _record_listen(self) -> None:
        """Write the finished (or interrupted) listen to the play history."""
        track, seconds = self._listen_track, self._listened
        self._listen_track, self._listened = None, 0.0
        if track is None or seconds < 5.0:
            return
        path = track.get("path", "")
        if is_url(path):      # stream URLs carry a fresh login token every time
            song = re.search(r"[?&]id=([^&]+)", path)
            track["path"] = log_name(path) + (f"?id={song.group(1)}" if song else "")
        if track.get("source") == "radio":
            track["artist"] = track["album"] = track["albumartist"] = ""
        self.db.add_history(track, self._started_at, seconds)

    def _show_now_playing(self, t: dict | None) -> None:
        self._now = t
        for window in (self.stage, self.mini):
            if window is not None:
                window.set_track(t)
        self._load_waveform(t)
        if not t:
            self.np_title.setText(APP_NAME)
            self.np_artist.setText("Nothing playing")
            self.np_badge.setVisible(False)
            self.setWindowTitle(APP_NAME)
            self.tray.setToolTip(APP_NAME)
            self.context.set_track(None)
            return
        title = t.get("title") or os.path.basename(t.get("path", ""))
        artist = " — ".join(x for x in (t.get("artist"), t.get("album")) if x)
        self.np_title.setText(title)
        self.np_artist.setText(artist)
        spec = styles.spec_text(t)
        self.np_badge.setText(spec)
        self.np_badge.setVisible(bool(spec))
        self.setWindowTitle(f"{title} — {t.get('artist') or ''} · {APP_NAME}".replace(" —  ·", " ·"))
        self.tray.setToolTip(" — ".join(x for x in (title, t.get("artist")) if x)[:120])      # Windows cuts at 127
        self.context.set_track(t)

    def _cover_changed(self, pm: QPixmap | None, palette: dict | None) -> None:
        """The context panel loads each cover once; everybody else gets it from here."""
        self._cover, self._cover_palette = pm, palette
        self.np_cover.set_image(pm)
        for window in (self.stage, self.mini):
            if window is not None:
                window.set_cover(pm)
        self._apply_accent()

    def _lyrics_changed(self, synced: list, plain: str) -> None:
        self._lyrics = (synced, plain)
        if self.stage is not None:
            self.stage.lyrics.set_lyrics(synced, plain)

    def _set_peaks(self, peaks: bytes | None) -> None:
        self._peaks = peaks
        self.seek.setPeaks(peaks)
        if self.stage is not None:
            self.stage.seek.setPeaks(peaks)

    def _load_waveform(self, t: dict | None) -> None:
        """Waveform for the seek bar: from the cache, else analyzed in a worker."""
        self._wave_token += 1
        token = self._wave_token
        if self._peaks is not None:
            self._set_peaks(None)
        path = (t or {}).get("path", "")
        if not path or is_url(path):
            return

        def stale() -> bool:
            return token != self._wave_token or self._quitting

        def work() -> bytes | None:
            try:
                mtime = int(os.path.getmtime(path))
            except OSError:
                return None
            peaks = self.db.get_waveform(path, mtime)
            if peaks is None:
                time.sleep(0.3)       # tracks that are skipped at once are not worth decoding
                if stale():
                    return None
                peaks = analyze_waveform(path, cancelled=stale)
                if peaks and not stale():
                    self.db.save_waveform(path, mtime, peaks)
            return peaks

        run_async(work, local=True, on_done=lambda peaks: None if stale() or not peaks else self._set_peaks(peaks))

    def _notify(self) -> None:
        """Tell which track plays, SETTLED_MS after it has started: skipping through ten
        tracks must not leave Windows ten messages to show one after the other."""
        t, mode = self._now, self.db.get("track_notifications")
        if t is None or mode not in ("tray", "always") or self.engine.state != "playing" or not self.tray.isVisible():
            return
        visible = any(window is not None and window.isVisible() and not window.isMinimized()
                      for window in (self, self.stage, self.mini))
        if mode == "tray" and visible:
            return
        title = t.get("title") or os.path.basename(t.get("path", ""))
        body = " — ".join(x for x in (t.get("artist"), t.get("album")) if x) or APP_NAME
        self.tray.showMessage(title, body, self.windowIcon(), 4000)

    def _on_position(self, pos: float, dur: float) -> None:
        if self._on_screen() and not self._stage_open():      # hidden windows cost nothing
            self.header.set_time_span(max(pos, dur))
            if not self._seeking:
                self.seek.setRange(0, int(dur * 1000) if dur > 0 else 0)
                self.seek.setValue(int(pos * 1000))
                self.t_elapsed.setText(styles.fmt_time(pos))
            self.t_remaining.setText("-" + styles.fmt_time(max(0.0, dur - pos)) if dur > 0 else "LIVE")
            self.t_total.setText("/ " + styles.fmt_time(dur) if dur > 0 else "")
            self.context.update_position(pos)
        for window in (self.stage, self.mini):
            if window is not None:
                window.set_position(pos, dur)
        delta = pos - self._last_pos
        if 0 < delta < 2.0:
            self._listened += delta
        self._last_pos = pos
        t = self.play_item
        scrobblable = t is not None and (not is_url(t.get("path", "")) or t.get("source") == "subsonic")
        if scrobblable and not self._scrobbled and dur > 30:
            if self._listened >= min(dur / 2.0, 240.0):
                self._scrobbled = True
                self.scrobbler.scrobble(t, self._started_at)

    def _on_state(self, state: str) -> None:
        self._update_play_icon()
        if state == "stopped":
            self.notification_timer.stop()
            self._record_listen()
            self.seek.setRange(0, 0)
            self.header.set_time_span(0.0)
            self.t_elapsed.setText("00:00")
            self.t_remaining.setText("-00:00")
            self.t_total.setText("/ 00:00")
        for window in (self.stage, self.mini):
            if window is not None:
                window.set_state(state)
                if state == "stopped":
                    window.set_position(0.0, 0.0)
        self._sync_animations()

    def _on_finished(self) -> None:
        if self.play_model is not None:
            self.play_model.set_playing(None)
        self._show_now_playing(None)
        self.play_item = None
        if self.repeat_mode == REPEAT_STOP_AFTER:
            self.show_status("Stopped after current track", 4000)

    def _on_play_failed(self, item: dict, msg: str) -> None:
        model, rd = item.get("_model"), item.get("_row")
        name = os.path.basename(item.get("path", "")) if not is_url(item.get("path", "")) else item.get("title")
        self.show_status(f"Cannot play {name}: {msg}", 8000)
        if model is None or rd is None:
            return
        rd["_failed"] = True
        model.refresh_item(rd)
        self.user_queue = [(m, r) for m, r in self.user_queue if r is not rd]
        self._fail_streak += 1
        if self._fail_streak > 15:
            self.show_status("Too many unplayable tracks in a row — stopped.", 8000)
            self.stop()
            return
        if self.engine.current_item is None and self.play_item is rd:
            nxt = self.compute_next(base=(model, rd))
            if nxt:
                self.play_row(*nxt)
            else:             # nothing playable is left: do not pretend it plays
                self.engine.stop()
                model.set_playing(None)
                self._show_now_playing(None)
                self.play_item = None
        else:
            self._requeue_next()

    # ------------------------------------------------------------- transport
    def play_pause(self) -> None:
        state = self.engine.state
        if state == "playing":
            self.engine.pause()
        elif state == "paused":
            self.engine.resume()
        else:
            view = self.current_view()
            rows = view.selected_rows()
            model = view.pmodel
            if rows:
                self._view_play(view, rows[0])
            elif self.play_model is not None and self.play_item is not None and \
                    self.play_model.row_of(self.play_item) >= 0:
                self.play_row(self.play_model, self.play_item)
            elif model.items:
                if self.shuffle:
                    self._fail_streak = 0
                    self._shuffle_played[model] = {}
                    self.play_row(model, random.choice(model.items))
                else:
                    self._view_play(view, 0)

    def stop(self) -> None:
        self.engine.stop()
        if self.play_model is not None:
            self.play_model.set_playing(None)
        self._show_now_playing(None)

    def next_track(self) -> None:
        nxt = self.compute_next(user=True)
        if nxt:
            self._fail_streak = 0
            self.play_row(*nxt)
        else:
            self.stop()

    def prev_track(self) -> None:
        if self.engine.state != "stopped" and self.engine.position() > 3.0:
            self.engine.seek(0.0)
            return
        model, cur = self.play_model, self.play_item
        if model is None:
            return
        if self.shuffle and len(self.history) > 1:
            self.history.pop()
            m, r = self.history.pop()
            if m.row_of(r) >= 0:
                self.play_row(m, r)
                return
        idx = model.row_of(cur)
        if idx > 0:
            self.play_row(model, model.items[idx - 1])
        elif idx == 0 and self.repeat_mode == REPEAT_PLAYLIST and model.items:
            self.play_row(model, model.items[-1])
        elif idx == 0:
            self.engine.seek(0.0)

    def set_shuffle(self, on: bool) -> None:
        self.shuffle = bool(on)
        self.db.set("shuffle", self.shuffle)
        self.show_status(f"Shuffle: {'On' if on else 'Off'}", 2500)
        for w in (self.b_shuffle, self.act_shuffle):
            w.blockSignals(True)
            w.setChecked(self.shuffle)
            w.blockSignals(False)
        if self.play_model is not None:
            item = self.play_item
            self._shuffle_played[self.play_model] = {id(item): item} if item is not None else {}
        self._requeue_next()

    def cycle_repeat(self) -> None:
        self.set_repeat((self.repeat_mode + 1) % len(REPEAT_NAMES))

    def set_repeat(self, mode: int) -> None:
        self.repeat_mode = mode
        self.db.set("repeat", mode)
        self.repeat_actions[mode].setChecked(True)
        self._update_repeat_button()
        self.show_status(REPEAT_NAMES[mode], 2500)
        self._requeue_next()

    def set_volume(self, value: int) -> None:
        """The one place that sets it: every slider and key ends up here."""
        self.engine.set_volume(value)
        self.header.set_volume_text(value)
        if self.stage is not None:
            self.stage.set_volume(value)
        self._lazy_set("volume", int(value))

    def _stage_volume(self, value: int) -> None:
        if value > self.volume.value() and self.b_mute.isChecked():
            self.b_mute.setChecked(False)          # turning it up means: I want to hear it
        self.volume.setValue(value)

    def set_muted(self, muted: bool) -> None:
        self.engine.set_muted(muted)
        self.db.set("muted", bool(muted))
        self.b_mute.set_kind("mute" if muted else "volume")
        if self.stage is not None:
            self.stage.set_muted(muted)

    def _seek_moved(self, value: int) -> None:
        self.t_elapsed.setText(styles.fmt_time(value / 1000.0))

    def _seek_released(self) -> None:
        self._seeking = False
        if self.seek.maximum() > 0:
            self.seek_to(self.seek.value() / 1000.0)

    def seek_to(self, seconds: float) -> None:
        """Seek, but never onto the very end: releasing the mouse to the right of the
        seek bar would skip to the next track."""
        dur = self.engine.duration()
        if dur > 0:
            seconds = min(seconds, max(0.0, dur - 0.5))
        self.engine.seek(max(0.0, seconds))

    def seek_by(self, seconds: int) -> None:
        if self.seek.maximum() > 0 and not self._seeking:
            self.seek.setValue(self.seek.value() + seconds * 1000)      # a quick second press goes on from here
            self._seek_moved(self.seek.value())
            self.seek_to(self.seek.value() / 1000.0)

    def volume_by(self, step: int) -> None:
        self.volume.setValue(self.volume.value() + step)

    # ------------------------------------------------------------- audio output
    def show_outputs(self) -> None:
        """Menu below the button next to the volume: follow Windows or pick an output."""
        menu, group = Menu(self), QActionGroup(self)
        found, chosen, playing = self.engine.outputs(), self.engine.chosen_output(), self.engine.output_name()

        def add(text: str, checked: bool, slot) -> QAction:
            action = menu.addAction(text.replace("&", "&&"), slot)
            action.setCheckable(True)
            action.setChecked(checked)
            group.addAction(action)
            return action

        add("System Default (Auto-Follow Windows)", not self.engine.device_name, self.set_output)
        menu.addSeparator()
        for output, name in zip(found, audio_devices.names(found)):
            name = menu.fontMetrics().elidedText(name, Qt.ElideRight, 320)
            add(name + ("\tin use" if output.name == playing else ""), output == chosen,
                lambda o=output: self.set_output(o.label, o.endpoint))
        if not found:
            menu.addAction("No audio output found").setEnabled(False)
        if self.engine.device_name and chosen is None:
            missing = add(f"{self.engine.device_name.split(' [')[0]} (not connected)", True, lambda: None)
            missing.setEnabled(False)
        menu.addSeparator()
        menu.addAction("Refresh Devices", self._refresh_outputs)
        button = self.header.b_output
        corner = button.mapToGlobal(QPoint(button.width(), button.height() + 4))
        menu.run(corner - QPoint(menu.sizeHint().width(), 0))
        group.deleteLater()

    def _refresh_outputs(self) -> None:
        self.engine.refresh_outputs()
        QTimer.singleShot(0, self.show_outputs)         # with the list as it is now

    def set_output(self, label: str = "", endpoint: str = "") -> None:
        """Use an output (audio_devices.Output); "" follows Windows.  Settings ends up here too."""
        self.db.set_many({"output_device": label, "output_endpoint": endpoint})
        self.engine.set_device(label, endpoint)

    def _outputs_changed(self) -> None:
        name = self.engine.output_name()
        self.header.b_output.setToolTip(f"Audio output: {name or 'none'}")
        if name != self._output_name and self._output_name:
            self.show_status(f"Audio output: {name}" if name else "There is no audio output", 4000)
        self._output_name = name

    def jump_to_playing(self) -> None:
        if self.play_model is None or self.play_item is None:
            return
        for v in self.views():
            if v.pmodel is self.play_model:
                self._show_playlists()
                self.tabs.setCurrentWidget(v)
                r = v.pmodel.row_of(self.play_item)
                if r >= 0:
                    v.selectRow(r)
                    v.scrollTo(v.pmodel.index(r, 0), QAbstractItemView.PositionAtCenter)

    def _media_key(self, action: str) -> None:
        {"playpause": self.play_pause, "next": self.next_track,
         "prev": self.prev_track, "stop": self.stop}[action]()

    # ------------------------------------------------------------- context menu
    def _row_menu(self, view: PlaylistView, pos) -> None:
        idx = view.indexAt(pos)
        if idx.isValid() and idx.row() not in view.selected_rows():
            view.selectRow(idx.row())
        items = view.selected_items()
        if not items:
            return
        local = [i for i in items if not is_url(i.get("path", "")) and os.path.isfile(i["path"])]
        m = Menu(self)
        m.addAction("Play Now", lambda: self._view_play(view, view.pmodel.row_of(items[0])))
        m.addAction("Queue Next", lambda: self._queue_existing(view.pmodel, items))
        m.addSeparator()
        m.addAction("Remove from Playlist", lambda: self.remove_selected(view))
        rate = m.add_submenu("Rating")
        for n in range(6):
            rate.addAction("No rating" if n == 0 else "★" * n,
                           lambda n=n: self._rate_items(view.pmodel, items, n))
        m.addSeparator()
        a = m.addAction("Edit Tags…", lambda: self.edit_tags([i["path"] for i in local]))
        a.setEnabled(bool(local))
        a = m.addAction("Auto-Tag via MusicBrainz…", lambda: self.auto_tag(local))
        a.setEnabled(bool(local))
        a = m.addAction("Fetch Cover Art", lambda: self.fetch_covers(local))
        a.setEnabled(bool(local))
        m.addSeparator()
        m.addAction("Open in File Explorer", lambda: open_in_explorer(items[0]["path"]))
        a = m.addAction("Delete from Disk…", lambda: self.delete_from_disk(local))
        a.setEnabled(bool(local))
        m.run(view.viewport().mapToGlobal(pos))

    def _queue_existing(self, model: PlaylistModel, items: list[dict]) -> None:
        for it in items:
            self.user_queue.append((model, it))
        self._requeue_next()
        self.show_status(f"Queued {len(items)} track(s)", 3000)
        if self.engine.state == "stopped":
            self.play_row(model, items[0])

    def _rate_items(self, model: PlaylistModel, items: list[dict], n: int) -> None:
        for it in items:
            it["rating"] = n
            self.db.set_rating(it["path"], n)
            model.refresh_item(it)
        self._mark_dirty(model)

    def _rating_changed(self, path: str, rating: int) -> None:
        self.db.set_rating(path, rating)

    def remove_selected(self, view: PlaylistView) -> None:
        rows = view.selected_rows()
        if not rows:
            return
        removed = {id(view.pmodel.items[r]) for r in rows}
        self.user_queue = [(m, r) for m, r in self.user_queue if id(r) not in removed]
        view.pmodel.remove_rows(rows)

    def clear_playlist(self) -> None:
        view = self.current_view()
        model, count = view.pmodel, len(view.pmodel.items)
        if model.smart_id is not None:
            self.show_status("A smart playlist fills itself and cannot be cleared", 4000)
            return
        if not count or QMessageBox.question(
                self, "Clear Playlist", f"Remove all {count:,} track(s) from \"{model.name}\"?\n\n"
                "The music files stay where they are.",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
            return
        self.user_queue = [(m, r) for m, r in self.user_queue if m is not model]
        model.remove_rows(range(count))

    def edit_selected_tags(self) -> None:
        """The tracks that are selected in the library if that has the focus, else in the playlist."""
        focus = QApplication.focusWidget()
        if focus is not None and self.collection.isAncestorOf(focus):
            paths = self.collection.selected_paths()
        else:
            paths = [it["path"] for it in self.current_view().selected_items()]
        if paths:
            self.edit_tags(paths)
        else:
            self.show_status("Select the tracks to edit first", 4000)

    def edit_tags(self, paths: list[str]) -> None:
        from ui_tag_editor import TagEditorDialog
        paths = [p for p in paths if not is_url(p) and os.path.isfile(p)]
        if not paths:
            return
        QApplication.setOverrideCursor(Qt.WaitCursor)      # reads every file once
        try:
            dlg = TagEditorDialog(paths, self)
        finally:
            QApplication.restoreOverrideCursor()
        if not dlg.paths:
            dlg.deleteLater()
            QMessageBox.warning(self, "Edit Tags", "None of the selected files have editable tags.")
            return
        dlg.tagsSaved.connect(self.on_tags_saved)
        self._run_dialog(dlg)

    def auto_tag(self, items: list[dict]) -> None:
        from ui_tag_editor import AutoTagDialog
        if not items:
            return
        dlg = AutoTagDialog(items, self)
        dlg.tagsSaved.connect(self.on_tags_saved)
        self._run_dialog(dlg)

    def on_tags_saved(self, paths: list[str], changes: dict) -> None:
        if not paths:
            return
        library = self.db.get_tracks(paths)
        rows = []
        fresh: dict[str, dict] = {}
        for p in paths:
            row = read_file(p)
            row.pop("_rating_tag", None)
            fresh[p] = row
            if p in library:
                rows.append(row)
        self.db.upsert_tracks(rows)
        if "rating" in changes:
            for p in paths:
                self.db.set_rating(p, int(changes["rating"]))
        for v in self.views():
            for it in v.pmodel.items:
                if it.get("path") in fresh:
                    it.update(fresh[it["path"]])
                    if "rating" in changes:
                        it["rating"] = int(changes["rating"])
                    it.pop("_failed", None)
            v.pmodel.refresh_all()
            if v.pmodel.pid is not None:
                self._mark_dirty(v.pmodel)
        self.collection.reload()
        self.context.covers.clear()
        if self._now and self.play_item and self.play_item.get("path") in fresh:
            self._show_now_playing(self.play_item)
            self._push_position()
        self.show_status(f"Updated tags in {len(paths)} file(s)", 4000)

    def fetch_covers(self, items: list[dict]) -> None:
        from ui_cover_manager import apply_cover_to_paths
        groups: dict[tuple[str, str], list[str]] = {}
        for it in items:
            album = it.get("album") or ""
            artist = it.get("albumartist") or it.get("artist") or ""
            if album:
                groups.setdefault((artist, album), []).append(it["path"])
        if not groups:
            QMessageBox.information(self, "Fetch Cover Art", "The selected tracks have no album tag.")
            return
        queue = list(groups.items())
        found = [0]

        def step():
            if not queue:
                self.show_status(f"Cover art: found {found[0]} of {len(groups)} album(s)", 6000)
                self.context.refresh_cover()
                return
            (artist, album), paths = queue.pop(0)
            self.show_status(f"Fetching cover for {artist} — {album}…")

            def work():       # download and write files in the worker thread
                data = fetch_cover_art(artist, album)
                if not data:
                    return None
                return apply_cover_to_paths(self.db, sorted({*self.db.album_tracks(artist, album), *paths}), data)

            def done(errors):
                if errors is not None:
                    found[0] += 1
                    self.collection.refresh_covers()
                    if errors:
                        self.show_status(errors[0], 6000)
                step()

            run_async(work, on_done=done, on_error=lambda _e: step())

        step()

    def delete_from_disk(self, items: list[dict]) -> None:
        if not items:
            return
        names = "\n".join(os.path.basename(i["path"]) for i in items[:10])
        more = f"\n… and {len(items) - 10} more" if len(items) > 10 else ""
        if QMessageBox.warning(self, "Delete from Disk",
                               f"Move {len(items)} file(s) to the Recycle Bin?\n\n{names}{more}",
                               QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
            return
        paths = list(dict.fromkeys(i["path"] for i in items))
        # Windows cannot move a file that is still open: close it in the player first.
        self._wave_token += 1
        if self._now is not None and self._now.get("path") in paths:
            self.stop()
            self.engine.release_files()
        else:
            self.engine.queue_next(None)      # may have been opened ahead of time
        deleted, kept, errors = [], [], []
        patience = 10
        for p in paths:
            ok = self._move_to_trash(p)
            while not ok and patience > 0:    # a reader may need a moment to let go
                patience -= 1
                time.sleep(0.1)
                ok = self._move_to_trash(p)
            (deleted if ok else kept).append(p)
        if kept:
            names = "\n".join(os.path.basename(p) for p in kept[:10])
            more = f"\n… and {len(kept) - 10} more" if len(kept) > 10 else ""
            answer = QMessageBox.warning(
                self, "Delete from Disk",
                f"{len(kept)} file(s) could not be moved to the Recycle Bin (network and removable drives "
                f"often have none).\n\nDelete them permanently? This cannot be undone.\n\n{names}{more}",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
            if answer == QMessageBox.Yes:
                for p in kept:
                    try:
                        os.remove(p)
                        deleted.append(p)
                    except OSError as exc:
                        errors.append(f"{os.path.basename(p)}: {exc}")
        gone = set(deleted)
        self.db.remove_paths(deleted)
        for v in self.views():
            rows = [r for r, it in enumerate(v.pmodel.items) if it.get("path") in gone]
            if rows:
                v.pmodel.remove_rows(rows)
        self.collection.reload()
        self._update_lib_count()
        self._requeue_next()
        if errors:
            QMessageBox.warning(self, "Delete from Disk", "\n".join(errors[:15]))
        self.show_status(f"Deleted {len(deleted)} file(s)", 4000)

    @staticmethod
    def _move_to_trash(path: str) -> bool:
        result = QFile.moveToTrash(path)
        return bool(result[0]) if isinstance(result, tuple) else bool(result)

    # ------------------------------------------------------------- dialogs
    @staticmethod
    def _run_dialog(dlg: QDialog) -> None:
        styles.tint_dialog(dlg)
        dlg.exec()
        dlg.deleteLater()

    def show_cover_manager(self) -> None:
        from ui_cover_manager import CoverManagerDialog
        dlg = CoverManagerDialog(self.db, self)
        dlg.coversChanged.connect(self.context.refresh_cover)
        dlg.coversChanged.connect(self.collection.refresh_covers)
        self._run_dialog(dlg)

    def show_settings(self, tab: str = "") -> None:
        from ui_settings import SettingsDialog
        self._flush_dsp()
        dialog = SettingsDialog(self.db, self.engine, self.scanner, self.scrobbler, self)
        if tab:
            dialog.show_tab(tab)
        self._run_dialog(dialog)

    def show_logs(self) -> None:
        from ui_logs import LogDialog
        self._run_dialog(LogDialog(self))

    def about(self) -> None:
        from ui_about import AboutDialog
        self._run_dialog(AboutDialog(self.engine, self))

    # ------------------------------------------------------------- library
    def _scan_started(self) -> None:
        self.scan_progress.setRange(0, 0)
        self.scan_progress.setVisible(True)
        if self._needs_welcome():
            self.welcome.set_progress(0, 0)

    def _scan_progress(self, done: int, total: int, path: str) -> None:
        if self._needs_welcome():
            self.welcome.set_progress(done, total)
        self.scan_progress.setVisible(True)
        self.scan_progress.setRange(0, max(1, total))
        self.scan_progress.setValue(done)
        self.scan_progress.setFormat(f"Scanning {done}/{total}")

    def _scan_finished(self, updated: int, removed: int) -> None:
        self.scan_progress.setVisible(False)
        log.info("Library scan finished: %d new or changed, %d removed, %d tracks in the library",
                 updated, removed, self.db.track_count())
        if updated or removed:
            self.show_status(f"Library updated: {updated} new/changed, {removed} removed", 5000)
        self._update_lib_count()
        folders = self.db.get("library_folders") or []
        self.welcome.set_note("No audio files found in " + ", ".join(folders[:3]) + ".\nTry another folder."
                              if folders and not updated else "")

    def _library_changed(self) -> None:
        self.collection.reload()
        self.context.covers.clear()
        self._update_lib_count()
        if self._onboarding and self.collection.tracks:
            # first scan: fill the empty playlist so that Play works right away
            self._onboarding = False
            view = self.current_view()
            if view.pmodel.pid is not None and not view.pmodel.items:
                view.pmodel.insert_items(-1, self.collection.tracks)
                keys = manager().text("play_pause")
                self.show_status(f"{len(self.collection.tracks):,} tracks ready."
                                 + (f" Press {keys} to play." if keys else ""), 8000)
        self._refresh_page()

    def _update_lib_count(self) -> None:
        self.lib_count.setText(f"{self.db.track_count():,} tracks in library")

    def show_status(self, text: str, timeout: int = 0) -> None:
        self.status_msg.setText(text)
        if timeout:
            QTimer.singleShot(timeout, lambda t=text: self.status_msg.text() == t and self.status_msg.setText(""))

    # ------------------------------------------------------------- window
    def _restore_window(self) -> None:
        geo = self.db.get("window_geometry")
        if not geo or not self.restoreGeometry(QByteArray.fromBase64(geo.encode())):
            # A 1080p display at 150 % has only 1280 x 720 logical pixels.
            screen = self.screen() or QApplication.primaryScreen()
            area = screen.availableGeometry()
            self.resize(min(1360, int(area.width() * 0.94)), min(860, int(area.height() * 0.92)))
            self.move(area.x() + (area.width() - self.width()) // 2,
                      area.y() + max(0, (area.height() - self.height()) // 2 - 12))
        state = self.db.get("splitter_state")
        if state:
            self.splitter.restoreState(QByteArray.fromBase64(state.encode()))
        self._update_lib_count()

    def _sync_media_keys(self) -> None:
        """Register or release the global media keys according to the setting."""
        if sys.platform != "win32":
            return
        if not self.db.get("media_keys"):
            self.media_keys.unregister()
        elif not self.media_keys.installed:
            failed = self.media_keys.register(int(self.winId()))
            if failed:
                self.show_status("Some media keys are in use by another app: " + ", ".join(failed), 6000)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        styles.apply_window_chrome(self)
        self._sync_media_keys()
        self._sync_animations()
        self._push_position()

    def hideEvent(self, event) -> None:
        super().hideEvent(event)
        self._sync_animations()

    def changeEvent(self, event) -> None:
        super().changeEvent(event)
        if event.type() == QEvent.WindowStateChange and hasattr(self, "visualizer"):
            self._sync_animations()
            self._push_position()

    def show_window(self) -> None:
        """Bring the main window back from tray, taskbar or mini-player; a
        maximized window stays maximized."""
        if self._stage_open():       # e.g. a file opened in Explorer: do not cover the stage
            self.stage.setWindowState(self.stage.windowState() & ~Qt.WindowMinimized)
            self.stage.raise_()
            self.stage.activateWindow()
            return
        if self.mini is not None:
            self.mini.hide()
        self.setWindowState(self.windowState() & ~Qt.WindowMinimized)
        self.show()
        self.raise_()
        self.activateWindow()

    def toggle_visible(self) -> None:
        if self._on_screen():
            self._to_tray()
        else:
            self.show_window()

    def _to_tray(self) -> None:
        if self._stage_open():       # a stage without its window could not be left properly
            self.stage.close()
        self.hide()

    def _tray_activated(self, reason) -> None:
        # a double click also delivers Trigger first: handling both would
        # show the window and hide it again
        if reason == QSystemTrayIcon.Trigger:
            self.toggle_visible()
        elif reason == QSystemTrayIcon.MiddleClick:
            self.play_pause()

    # --- drops anywhere on the window (the playlist and the welcome card handle their own)
    def _drop_hint(self, on: bool) -> None:
        if self.pages.currentWidget() is self.welcome:
            self.welcome.set_hot(on)
            return
        view = self.tabs.currentWidget()
        if isinstance(view, PlaylistView):
            view.set_drop_hint(on)
            self.show_status(f"Drop to add to {view.pmodel.name}" if on else "")

    def dragEnterEvent(self, event) -> None:
        # rows that are dragged out of a playlist and dropped beside it are not copied
        if not event.mimeData().hasFormat(MIME_ROWS) and is_droppable(event.mimeData()):
            accept_copy(event)
            self._drop_hint(True)
        else:
            event.ignore()

    def dragMoveEvent(self, event) -> None:
        accept_copy(event)           # only arrives after an accepted dragEnterEvent

    def dragLeaveEvent(self, event) -> None:
        self._drop_hint(False)

    def dropEvent(self, event) -> None:
        self._drop_hint(False)
        paths = dropped_paths(event.mimeData())
        accept_copy(event)
        if self.pages.currentWidget() is self.welcome:
            self._welcome_drop(paths)
        else:
            self.add_paths(paths)

    def closeEvent(self, event) -> None:
        if (not self._quitting and self.db.get("minimize_to_tray") and self.tray.isVisible()):
            self._to_tray()
            if not self._tray_hint_shown:
                self._tray_hint_shown = True
                self.tray.showMessage(APP_NAME, "Still running in the system tray. "
                                      "Right-click the tray icon to quit.", self.windowIcon(), 3000)
            event.ignore()
            return
        event.accept()
        self.quit_app()

    def quit_app(self) -> None:
        """Clean exit from any state (tray, mini-player, stage, open dialog).

        exit() instead of quit(): quit() first sends every window a close event
        and gives up when one of them refuses."""
        self._quitting = True
        self._shutdown()
        QApplication.exit(0)

    def _shutdown(self) -> None:
        """The windows disappear first and the sound stops; then everything is saved.
        Nothing in here waits for a thread, a server or a fade."""
        if self._shut_down:
            return
        self._shut_down = True
        state = {"window_geometry": bytes(self.saveGeometry().toBase64()).decode(),
                 "splitter_state": bytes(self.splitter.saveState().toBase64()).decode()}
        self.hide()
        for window in QApplication.topLevelWidgets():       # stage, mini-player, open dialogs
            window.hide()
        self.tray.hide()
        QApplication.processEvents(QEventLoop.ExcludeUserInputEvents)
        for parent in (self, self.mini, styles.accents()):
            for timer in parent.findChildren(QTimer) if parent is not None else ():
                timer.stop()
            for animation in parent.findChildren(QAbstractAnimation) if parent is not None else ():
                animation.stop()
        self.engine.shutdown()
        self.scanner.stop()
        self.media_keys.unregister()
        self._record_listen()
        self._flush_dsp()
        self._flush_prefs()
        self._save_dirty()
        self._save_open_tabs()
        self.db.set_many(state)
