"""Album grid of the library panel: cards with cover, title, artist and year.

    group_albums()   tracks -> albums
    AlbumGrid        QListView in icon mode.  Only the cards on the screen are painted, and
                     only their covers are loaded (three workers, newest request first)
    AlbumPreview     the tracks of the album that was clicked

Covers come from cover_art.load_thumb() at exactly the size they are drawn in and stay
in an LRU cache; the big pictures of the stage are never touched from here.
"""
from __future__ import annotations

import os
from collections import Counter, OrderedDict

from PySide6.QtCore import (QAbstractListModel, QEvent, QMimeData, QModelIndex, QPoint, QRect, QRectF, QSize, Qt,
                            QTimer, QUrl, Signal)
from PySide6.QtGui import QColor, QCursor, QDrag, QFontMetrics, QPainter, QPen, QPixmap
from PySide6.QtWidgets import (QAbstractItemView, QFrame, QHBoxLayout, QListView, QListWidget, QListWidgetItem,
                               QStyle, QStyledItemDelegate, QVBoxLayout)

import styles
from cover_art import load_thumb
from lyrics_and_meta import run_async
from ui_widgets import ElidedLabel, IconButton, hide_tip, rounded_pixmap, scroll_smoothly, show_tip

COVER = 140             # logical pixels
PAD = 7                 # between the edge of a card and its cover
GAP = 3                 # between a card and its cell
TEXT = 40               # height of the two lines of text
RADIUS = 6
UNKNOWN = "Unknown Album"


class Album:
    __slots__ = ("key", "title", "artist", "year", "tracks")

    def __init__(self, key: tuple, title: str, artist: str, tracks: list[dict]):
        self.key, self.title, self.artist = key, title, artist
        self.tracks = sorted(tracks, key=lambda t: (int(t.get("disc") or 0), int(t.get("track") or 0),
                                                    (t.get("title") or "").lower()))
        years = Counter(int(t.get("year") or 0) for t in tracks if t.get("year"))
        self.year = years.most_common(1)[0][0] if years else 0

    def paths(self) -> list[str]:
        return [t["path"] for t in self.tracks]


def group_albums(tracks: list[dict]) -> list[Album]:
    """Albums in the order artist, year, title.

    Without an album artist, the tracks of one folder belong together: a compilation is
    one card and not one per artist, while "Greatest Hits" of two artists stays two."""
    owners: dict[tuple, Counter] = {}
    for t in tracks:
        if not t.get("albumartist"):
            place = (t.get("album") or "", os.path.dirname(t["path"]))
            owners.setdefault(place, Counter())[t.get("artist") or ""] += 1
    owner_of = {}
    for place, artists in owners.items():
        name, count = artists.most_common(1)[0]
        owner_of[place] = name if not place[0] or count * 2 > sum(artists.values()) else "Various Artists"
    groups: dict[tuple, list] = {}
    for t in tracks:
        album = t.get("album") or ""
        owner = t.get("albumartist") or (owner_of[(album, os.path.dirname(t["path"]))] if album
                                         else t.get("artist") or "")
        groups.setdefault((album.casefold(), owner.casefold()), [album, owner, []])[2].append(t)
    albums = [Album(key, styles.one_line(album) or UNKNOWN, styles.one_line(owner) or "Unknown Artist", rows)
              for key, (album, owner, rows) in groups.items()]
    albums.sort(key=lambda a: (a.artist.casefold(), a.year, a.title.casefold()))
    return albums


def drag_files(widget, paths: list[str]) -> None:
    """Start a drag of music files: copies only, Explorer must never move them."""
    if paths:
        mime = QMimeData()
        mime.setUrls([QUrl.fromLocalFile(p) for p in paths])
        drag = QDrag(widget)
        drag.setMimeData(mime)
        drag.exec(Qt.CopyAction)


class AlbumModel(QAbstractListModel):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.albums: list[Album] = []
        self.rows: dict[tuple, int] = {}

    def set_albums(self, albums: list[Album]) -> None:
        self.beginResetModel()
        self.albums = albums
        self.rows = {a.key: i for i, a in enumerate(albums)}
        self.endResetModel()

    def rowCount(self, parent=QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self.albums)

    def flags(self, index):
        return Qt.ItemIsEnabled | Qt.ItemIsSelectable | Qt.ItemIsDragEnabled if index.isValid() else Qt.NoItemFlags

    def data(self, index, role=Qt.DisplayRole):
        # no ToolTipRole: the view shows one only for text that does not fit
        if not index.isValid():
            return None
        album = self.albums[index.row()]
        if role == Qt.DisplayRole:
            return album.title
        if role == Qt.AccessibleTextRole:
            return f"{album.title}, {album.artist}" + (f", {album.year}" if album.year else "")
        if role == Qt.UserRole:
            return album
        return None


class Thumbs:
    """Rounded covers by album: LRU cache and the queue of what is still to be loaded.
    Used from the GUI thread only; the workers get the file names and return a picture."""
    MAX_BYTES, WORKERS = 64 * 1024 * 1024, 3

    def __init__(self, grid: "AlbumGrid"):
        self._grid = grid
        self._items: OrderedDict[tuple, tuple[QPixmap | None, int, int]] = OrderedDict()  # -> picture, px, version
        self._bytes = 0
        self._version = 0                   # of all covers, see outdate()
        self._extra: dict[tuple, int] = {}  # on top of that, for single albums
        self._wanted: OrderedDict[tuple, None] = OrderedDict()
        self._running: set[tuple] = set()
        self._timer = QTimer(grid)          # after the paint event that asked
        self._timer.setSingleShot(True)
        self._timer.setInterval(10)
        self._timer.timeout.connect(self._pump)

    def _version_of(self, key: tuple) -> int:
        return self._version + self._extra.get(key, 0)

    def get(self, key: tuple, px: int) -> QPixmap | None:
        """The cover, for now perhaps in another size or an older one; None: no cover (yet)."""
        item = self._items.get(key)
        if item is not None:
            self._items.move_to_end(key)
        if item is None or item[1] != px or item[2] != self._version_of(key):
            self._wanted[key] = None
            self._wanted.move_to_end(key)
            if not self._timer.isActive():
                self._timer.start()
        return item[0] if item else None

    def outdate(self, key: tuple | None = None) -> None:
        """Covers have changed.  The old ones stay on screen until the new ones are there."""
        if key is None:
            self._version += 1
        else:
            self._extra[key] = self._extra.get(key, 0) + 1
        self._grid.viewport().update()

    def _pump(self) -> None:
        grid, px = self._grid, self._grid.cover_px()
        near = grid.rows_near()
        while len(self._running) < self.WORKERS and self._wanted:
            key, _ = self._wanted.popitem(last=True)
            row = grid.amodel.rows.get(key)
            if row is not None and row in near and key not in self._running:     # else scrolled away
                self._load(grid.amodel.albums[row], px)
        if not self._running and not self._wanted:
            for row in near:              # idle: get the next screen ready
                key = grid.amodel.albums[row].key
                if key not in self._items:
                    self._load(grid.amodel.albums[row], px)
                    if len(self._running) >= self.WORKERS:
                        break

    def _load(self, album: Album, px: int) -> None:
        key, version = album.key, self._version_of(album.key)
        self._running.add(key)

        def done(image) -> None:
            self._running.discard(key)
            old = self._items.pop(key, None)
            if old is not None and old[0] is not None:
                self._bytes -= old[1] * old[1] * 4
            pm = None
            if image is not None:
                dpr = self._grid.devicePixelRatioF()
                pm = rounded_pixmap(QPixmap.fromImage(image), px / dpr, RADIUS, dpr)
                self._bytes += px * px * 4
            self._items[key] = (pm, px, version)
            while self._bytes > self.MAX_BYTES and len(self._items) > 1:
                _, (gone, size, _v) = self._items.popitem(last=False)
                self._bytes -= size * size * 4 if gone is not None else 0
            self._grid.repaint_album(key)
            self._timer.start()

        run_async(load_thumb, [dict(t) for t in album.tracks[:3]], px, local=True, on_done=done,
                  on_error=lambda _exc: done(None))


class _CardDelegate(QStyledItemDelegate):
    def __init__(self, grid: "AlbumGrid"):
        super().__init__(grid)
        self.grid = grid
        self._short: dict[tuple, str] = {}
        self._for: tuple = ()

    def sizeHint(self, option, index) -> QSize:
        return self.grid.gridSize()

    def short(self, kind: int, text: str, width: int) -> str:
        key = (kind, text, width)
        out = self._short.get(key)
        if out is None:
            metrics = QFontMetrics(self.grid.fonts[kind])
            out = self._short[key] = metrics.elidedText(text, Qt.ElideRight, width)
        return out

    def lines(self, album: Album, width: int) -> tuple[str, str]:
        """Both lines as they fit: the year stays, the artist's name gives way."""
        dpr = self.grid.devicePixelRatioF()
        if self._for != (dpr,) or len(self._short) > 8000:
            self._short, self._for = {}, (dpr,)
        tail = f" • {album.year}" if album.year else ""
        room = width - QFontMetrics(self.grid.fonts[1]).horizontalAdvance(tail)
        return self.short(0, album.title, width), self.short(1, album.artist, room) + tail

    def paint(self, p: QPainter, option, index) -> None:
        grid, c = self.grid, styles.current()
        album = grid.amodel.albums[index.row()]
        hot, chosen = index.row() == grid.hover_row, bool(option.state & QStyle.State_Selected)
        card = QRectF(option.rect).adjusted(GAP, GAP, -GAP, -GAP)
        p.save()
        p.setRenderHints(QPainter.Antialiasing | QPainter.SmoothPixmapTransform)
        if hot:
            p.setPen(QPen(styles.rgba(c["accent"], 0.22), 3))
            p.setBrush(Qt.NoBrush)
            p.drawRoundedRect(card, RADIUS + 1, RADIUS + 1)
        p.setPen(QPen(QColor(c["accent"] if hot else c["spec_hi"] if chosen else c["spec"]), 1))
        p.setBrush(QColor(c["sel"] if chosen else c["raised"]))
        p.drawRoundedRect(card.adjusted(0.5, 0.5, -0.5, -0.5), RADIUS, RADIUS)
        side = grid.cover
        x = option.rect.x() + (option.rect.width() - side) // 2
        y = option.rect.y() + GAP + PAD
        pm = grid.thumbs.get(album.key, grid.cover_px()) or grid.blank()
        if pm.width() == grid.cover_px():
            p.drawPixmap(QPoint(x, y), pm)
        else:                           # in another size until the right one has been loaded
            p.drawPixmap(QRectF(x, y, side, side), pm, QRectF(pm.rect()))
        width = int(card.width()) - 2 * PAD
        title, artist = self.lines(album, width)
        text = QRect(int(card.x()) + PAD, y + side + 5, width, 17)
        p.setFont(grid.fonts[0])
        p.setPen(QColor(c["text"]))
        p.drawText(text, Qt.AlignLeft | Qt.AlignVCenter | Qt.TextSingleLine, title)
        p.setFont(grid.fonts[1])
        p.setPen(QColor(c["dim"]))
        p.drawText(text.translated(0, 16), Qt.AlignLeft | Qt.AlignVCenter | Qt.TextSingleLine, artist)
        p.restore()


class AlbumGrid(QListView):
    picked = Signal(object)         # Album, by a single click or with the arrow keys
    opened = Signal(object)         # Album, by a double click or Enter

    def __init__(self, parent=None):
        super().__init__(parent)
        self.fonts = (styles.ui_font(9, 600), styles.ui_font(8.5))
        self.cover = COVER
        self.columns = 1
        self.hover_row = -1
        self._blank: QPixmap | None = None
        self.amodel = AlbumModel(self)
        self.thumbs = Thumbs(self)
        self.setModel(self.amodel)
        self.setItemDelegate(_CardDelegate(self))
        self.setViewMode(QListView.IconMode)
        self.setMovement(QListView.Static)
        self.setResizeMode(QListView.Adjust)
        self.setUniformItemSizes(True)
        self.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setContextMenuPolicy(Qt.CustomContextMenu)
        self.setDragEnabled(True)
        self.setDragDropMode(QAbstractItemView.DragOnly)
        self.setAccessibleName("Albums")
        self.viewport().setAttribute(Qt.WA_OpaquePaintEvent)     # see PlaylistView: scrolling moves pixels
        self.viewport().setAttribute(Qt.WA_Hover)
        self.viewport().setMouseTracking(True)
        self.viewport().setCursor(Qt.CursorShape.ArrowCursor)
        scroll_smoothly(self)
        self.verticalScrollBar().valueChanged.connect(self._scrolled)
        self.doubleClicked.connect(lambda index: self.opened.emit(index.data(Qt.UserRole)))
        self.clicked.connect(self._clicked)
        styles.accents().themeChanged.connect(self._retheme)
        self._fit()

    # --- geometry
    def _fit(self) -> None:
        """As many columns as fit; on a narrow panel two with slightly smaller covers."""
        bar = self.style().pixelMetric(QStyle.PM_ScrollBarExtent, None, self.verticalScrollBar())
        usable = max(80, self.maximumViewportSize().width() - bar - 1)      # what Qt fills, see QListView
        frame = 2 * (PAD + GAP)
        self.columns = max(1, usable // (COVER + frame))
        if self.columns == 1 and usable >= 2 * (96 + frame):
            self.columns = 2
        cell = usable // self.columns
        self.cover = min(COVER, cell - frame)
        size = QSize(cell, self.cover + TEXT + frame)
        if size != self.gridSize():
            self._blank = None
            self.setGridSize(size)
            self.verticalScrollBar().setSingleStep(max(20, size.height() // 6))

    def resizeEvent(self, event) -> None:
        self._fit()
        super().resizeEvent(event)

    def cover_px(self) -> int:
        return int(self.cover * self.devicePixelRatioF())

    def rows_near(self) -> range:
        """Albums on the screen and one screen further."""
        height = max(1, self.gridSize().height())
        first = max(0, self.verticalScrollBar().value()) // height
        lines = self.viewport().height() // height + 2
        count = len(self.amodel.albums)
        return range(min(count, first * self.columns), min(count, (first + 2 * lines) * self.columns))

    def blank(self) -> QPixmap:
        if self._blank is None or self._blank.width() != self.cover_px():
            dpr = self.devicePixelRatioF()
            self._blank = rounded_pixmap(styles.placeholder_cover(self.cover_px()), self.cover_px() / dpr, RADIUS, dpr)
        return self._blank

    def _retheme(self) -> None:
        self._blank = None
        self.viewport().update()

    def repaint_album(self, key: tuple) -> None:
        row = self.amodel.rows.get(key)
        if row is not None:
            self.viewport().update(self.visualRect(self.amodel.index(row)))

    # --- content
    def set_albums(self, albums: list[Album], keep: bool) -> None:
        """*keep*: the same view after a rescan, so do not scroll or drop the selection."""
        chosen = {a.key for a in self.selected()} if keep else set()
        scroll = self.verticalScrollBar().value() if keep else 0
        hide_tip()
        self.hover_row = -1
        self.amodel.set_albums(albums)
        if chosen:
            selection = self.selectionModel()
            for key in chosen & self.amodel.rows.keys():
                selection.select(self.amodel.index(self.amodel.rows[key]), selection.SelectionFlag.Select)
        self.doItemsLayout()
        self.verticalScrollBar().setValue(scroll)

    def selected(self) -> list[Album]:
        rows = sorted(i.row() for i in self.selectionModel().selectedIndexes())
        return [self.amodel.albums[r] for r in rows]

    # --- mouse and keyboard
    def _clicked(self, index: QModelIndex) -> None:
        if len(self.selectionModel().selectedIndexes()) == 1:
            self.picked.emit(index.data(Qt.UserRole))

    def keyPressEvent(self, event) -> None:
        if event.key() in (Qt.Key_Return, Qt.Key_Enter):
            if self.currentIndex().isValid():
                self.opened.emit(self.currentIndex().data(Qt.UserRole))
            return
        before = self.currentIndex()
        super().keyPressEvent(event)
        if self.currentIndex() != before and self.currentIndex().isValid():
            self._clicked(self.currentIndex())

    def startDrag(self, _actions) -> None:
        drag_files(self, [p for album in self.selected() for p in album.paths()])

    def _set_hover(self, row: int) -> None:
        if row != self.hover_row:
            old, self.hover_row = self.hover_row, row
            for r in (old, row):
                if 0 <= r < len(self.amodel.albums):
                    self.viewport().update(self.visualRect(self.amodel.index(r)))

    def _scrolled(self, _value: int) -> None:
        """The cards moved on below the mouse."""
        hide_tip()
        pos = self.viewport().mapFromGlobal(QCursor.pos())
        under = self.viewport().underMouse() and self.viewport().rect().contains(pos)
        self._set_hover(self.indexAt(pos).row() if under else -1)

    def viewportEvent(self, event) -> bool:
        kind = event.type()
        if kind in (QEvent.HoverMove, QEvent.HoverEnter):
            self._set_hover(self.indexAt(event.position().toPoint()).row())
        elif kind in (QEvent.HoverLeave, QEvent.Leave):
            self._set_hover(-1)
        elif kind == QEvent.ToolTip:
            index, text = self.indexAt(event.pos()), None
            if index.isValid():
                album = self.amodel.albums[index.row()]
                shown = self.itemDelegate().lines(album, self.gridSize().width() - 2 * (GAP + PAD))
                full = (album.title, album.artist + (f" • {album.year}" if album.year else ""))
                text = "\n".join(full) if shown != full else None
            return show_tip(event, self.viewport(), text, self.visualRect(index))
        return super().viewportEvent(event)

    def paintEvent(self, event) -> None:
        c = styles.current()
        p = QPainter(self.viewport())
        for area in event.region():
            p.fillRect(area, QColor(c["panel"]))
        if not self.amodel.albums:
            p.setPen(QColor(c["dim"]))
            p.setFont(styles.ui_font(10))
            p.drawText(self.viewport().rect().adjusted(16, 0, -16, 0), int(Qt.AlignCenter | Qt.TextWordWrap),
                       "No albums to show")
        p.end()
        super().paintEvent(event)


# ------------------------------------------------------------------- tracks of one album
class _TrackDelegate(QStyledItemDelegate):
    HEIGHT = 26

    def sizeHint(self, option, index) -> QSize:
        return QSize(80, self.HEIGHT)

    @staticmethod
    def parts(t: dict) -> tuple[str, str, str]:
        number = str(t["track"]) if t.get("track") else ""
        return number, styles.one_line(t.get("title") or os.path.basename(t["path"])), \
            styles.fmt_time(t.get("duration")) if t.get("duration") else ""

    @staticmethod
    def room(rect: QRect) -> int:
        return rect.width() - 30 - 50

    def paint(self, p: QPainter, option, index) -> None:
        c, r = styles.current(), option.rect
        number, title, length = self.parts(index.data(Qt.UserRole))
        p.save()
        if option.state & (QStyle.State_Selected | QStyle.State_MouseOver):
            p.setRenderHint(QPainter.Antialiasing)
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(c["sel" if option.state & QStyle.State_Selected else "hover"]))
            p.drawRoundedRect(QRectF(r).adjusted(1, 0, -1, 0), 4, 4)
        p.setFont(styles.ui_font(8.5))
        p.setPen(QColor(c["dim"]))
        p.drawText(QRect(r.x(), r.y(), 24, r.height()), Qt.AlignRight | Qt.AlignVCenter, number)
        p.drawText(QRect(r.right() - 48, r.y(), 43, r.height()), Qt.AlignRight | Qt.AlignVCenter, length)
        p.setFont(styles.ui_font(9))
        p.setPen(QColor(c["text"]))
        short = p.fontMetrics().elidedText(title, Qt.ElideRight, self.room(r))
        p.drawText(QRect(r.x() + 32, r.y(), self.room(r), r.height()), Qt.AlignLeft | Qt.AlignVCenter, short)
        p.restore()


class _TrackList(QListWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setItemDelegate(_TrackDelegate(self))
        self.setUniformItemSizes(True)
        self.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setContextMenuPolicy(Qt.CustomContextMenu)
        self.setDragEnabled(True)
        self.setDragDropMode(QAbstractItemView.DragOnly)
        self.viewport().setAttribute(Qt.WA_Hover)
        self.viewport().setCursor(Qt.CursorShape.ArrowCursor)
        scroll_smoothly(self)
        self.verticalScrollBar().valueChanged.connect(lambda _v: hide_tip())

    def selected_paths(self) -> list[str]:
        rows = sorted(i.row() for i in self.selectionModel().selectedIndexes())
        return [self.item(r).data(Qt.UserRole)["path"] for r in rows]

    def startDrag(self, _actions) -> None:
        drag_files(self, self.selected_paths())

    def viewportEvent(self, event) -> bool:
        if event.type() == QEvent.ToolTip:
            index, text = self.indexAt(event.pos()), None
            rect = self.visualRect(index)
            if index.isValid():
                title = _TrackDelegate.parts(index.data(Qt.UserRole))[1]
                if QFontMetrics(styles.ui_font(9)).horizontalAdvance(title) > _TrackDelegate.room(rect):
                    text = title
            return show_tip(event, self.viewport(), text, rect)
        return super().viewportEvent(event)


class AlbumPreview(QFrame):
    """Tracks of the album that was clicked in the grid."""
    playAlbum = Signal(object)
    playTrack = Signal(str)
    closed = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("Tile")
        self.album: Album | None = None
        v = QVBoxLayout(self)
        v.setContentsMargins(10, 7, 6, 6)
        v.setSpacing(4)
        head = QHBoxLayout()
        head.setSpacing(2)
        names = QVBoxLayout()
        names.setSpacing(0)
        self.title = ElidedLabel("")
        self.title.setFont(styles.ui_font(9.5, 600))
        self.sub = ElidedLabel("")
        self.sub.setObjectName("Dim")
        names.addWidget(self.title)
        names.addWidget(self.sub)
        head.addLayout(names, 1)
        play = IconButton("play", "Play this album", size=28)
        close = IconButton("close", "Close (Esc)", size=28)
        for b in (play, close):
            b.setFocusPolicy(Qt.TabFocus)
            head.addWidget(b)
        v.addLayout(head)
        self.list = _TrackList()
        v.addWidget(self.list, 1)
        play.clicked.connect(lambda: self.playAlbum.emit(self.album))
        close.clicked.connect(self.closed)
        self.list.itemDoubleClicked.connect(lambda it: self.playTrack.emit(it.data(Qt.UserRole)["path"]))

    def show_album(self, album: Album, found: set[str]) -> None:
        """*found*: the paths that match the search; they are selected."""
        self.album = album
        seconds = sum(float(t.get("duration") or 0) for t in album.tracks)
        n = len(album.tracks)
        self.title.setText(album.title)
        self.sub.setText(" • ".join(x for x in (album.artist, str(album.year or ""),
                                                f"{n} track{'' if n == 1 else 's'}", styles.fmt_time(seconds)) if x))
        self.list.clear()
        for t in album.tracks:
            item = QListWidgetItem()
            item.setData(Qt.UserRole, t)
            item.setData(Qt.AccessibleTextRole, t.get("title") or os.path.basename(t["path"]))
            self.list.addItem(item)
        hits = [r for r, t in enumerate(album.tracks) if t["path"] in found]
        for r in hits:
            self.list.item(r).setSelected(True)
        if hits:
            self.list.scrollToItem(self.list.item(hits[0]))

    @staticmethod
    def wanted_height(album: Album) -> int:
        return 62 + len(album.tracks) * _TrackDelegate.HEIGHT

    def keyPressEvent(self, event) -> None:
        if event.key() == Qt.Key_Escape:
            self.closed.emit()
        elif event.key() in (Qt.Key_Return, Qt.Key_Enter) and self.list.currentItem() is not None:
            self.playTrack.emit(self.list.currentItem().data(Qt.UserRole)["path"])
        else:
            super().keyPressEvent(event)
