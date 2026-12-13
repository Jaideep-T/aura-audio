"""Context ("Now Playing") panel: cover, technical details, artist info and lyrics."""
from __future__ import annotations

import bisect
import os
import re
from collections import OrderedDict
from html import escape

from PySide6.QtCore import QEvent, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QBrush, QColor, QImage, QPixmap
from PySide6.QtWidgets import (QFormLayout, QFrame, QHBoxLayout, QLabel, QListView, QListWidget,
                               QListWidgetItem, QMessageBox, QPlainTextEdit, QPushButton,
                               QScrollArea, QSizePolicy, QStackedWidget, QTabWidget, QTextBrowser,
                               QVBoxLayout, QWidget)

import styles
from color_engine import cover_digest, palette_for
from cover_art import album_of, best_cover, decode_image, may_upgrade, upgrade_cover
from database import Database
from lyrics_and_meta import (download_image, fetch_artist_info, fetch_lrclib, lrc_sidecar,
                             parse_lrc, read_sidecar_lyrics, run_async)
from playlist_io import is_url
from tagging import read_lyrics, write_tags
from ui_widgets import ElidedLabel, Menu, WrapLabel, rounded_pixmap, scroll_smoothly

MAX_COVER = 1200        # for the panels and the mini-player; the stage reads the original itself


def load_cover(track: dict, known: str = "") -> tuple[str, QImage | None, dict | None, bool] | None:
    """Worker thread: (digest, picture, palette, large enough), None without a cover.  The
    picture is None if it is the one with the digest *known*, which is on screen already."""
    url = track.get("cover_url") or ""
    data, good = (download_image(url), True) if url else best_cover(track)
    if not data:
        return None
    digest = cover_digest(data)
    if digest == known:
        return digest, None, None, good
    image = decode_image(data, MAX_COVER)
    if image.isNull():
        return None
    return digest, image, palette_for(data, digest), good


class Cover:
    __slots__ = ("digest", "pixmap", "palette", "paths")

    def __init__(self, digest: str, pixmap: QPixmap, palette: dict | None):
        self.digest, self.pixmap, self.palette = digest, pixmap, palette
        self.paths: set[str] = set()      # files known to carry exactly this cover


class CoverCache:
    """Recently used covers by album, so that the next track of the album needs no
    disk, no decoding and no colour analysis.  Used from the GUI thread only."""
    MAX_ITEMS, MAX_BYTES = 100, 96 * 1024 * 1024

    def __init__(self):
        self._items: OrderedDict[tuple, Cover] = OrderedDict()
        self.generation = 0

    @staticmethod
    def keys(track: dict) -> list[tuple]:
        """Most specific first: a track with a picture of its own, then its album."""
        path, url = track.get("path", ""), track.get("cover_url") or ""
        if url:       # the address carries a fresh login token for every song
            return [("url", re.sub(r"([?&])(t|s|p)=[^&]*", r"\1", url))]
        album = track.get("album")
        return [("file", path)] + ([("album", os.path.dirname(path), album)] if album else [])

    def get(self, track: dict) -> Cover | None:
        for key in self.keys(track):
            if key in self._items:
                self._items.move_to_end(key)
                return self._items[key]
        return None

    def put(self, key: tuple, cover: Cover) -> None:
        self._items[key] = cover
        self._items.move_to_end(key)
        size = sum(c.pixmap.width() * c.pixmap.height() * 4 for c in self._items.values())
        while len(self._items) > 1 and (len(self._items) > self.MAX_ITEMS or size > self.MAX_BYTES):
            _, old = self._items.popitem(last=False)
            size -= old.pixmap.width() * old.pixmap.height() * 4

    def clear(self) -> None:
        """Files have changed.  Answers to questions asked before this are out of date too."""
        self._items.clear()
        self.generation += 1


def load_lyrics(path: str) -> tuple[str, str]:
    """Worker thread: (text, source) from the .lrc file or the embedded tag."""
    text = read_sidecar_lyrics(path)
    if text:
        return text, ".lrc file"
    text = read_lyrics(path)
    return text, "embedded tag" if text else ""


class CoverLabel(QLabel):
    """Square cover with rounded corners that follows the panel width."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._pm: QPixmap | None = None
        self._limit = 360
        self.setAlignment(Qt.AlignCenter)
        self.setMinimumSize(72, 72)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        styles.accents().themeChanged.connect(self._rescale)     # the placeholder is themed

    def set_image(self, pm: QPixmap | None) -> None:
        self._pm = pm if pm is not None and not pm.isNull() else None
        self._rescale()

    def minimumSizeHint(self) -> QSize:      # QLabel's own answer is the current pixmap
        return QSize(72, 72)

    def hasHeightForWidth(self) -> bool:
        return True

    def heightForWidth(self, w: int) -> int:
        return min(w, self._limit)

    def set_limit(self, side: int) -> None:
        """Largest side the panel can spare: the lyrics need room on low windows."""
        side = max(72, min(360, side))
        if side != self._limit:
            self._limit = side
            self.updateGeometry()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._rescale()

    def event(self, event) -> bool:
        if event.type() == QEvent.DevicePixelRatioChange:      # moved to a screen with another scale
            self._rescale()
        return super().event(event)

    def _rescale(self) -> None:
        side = max(72, min(self.width(), self.height(), self._limit))
        dpr = self.devicePixelRatioF()
        self.setPixmap(rounded_pixmap(self._pm or styles.placeholder_cover(400), side, 14, dpr))


class ContextPanel(QWidget):
    lyricsSaved = Signal(str)
    seekRequested = Signal(float)
    coverChanged = Signal(object, object)     # QPixmap | None, palette | None
    coverFound = Signal(dict)                 # a better cover for the album of this track was downloaded
    lyricsChanged = Signal(object, str)       # [(seconds, line)], plain text

    def __init__(self, db: Database, parent=None):
        super().__init__(parent)
        self.db = db
        self.track: dict | None = None
        self._token = 0
        self._cover_token = 0
        self._editing = False
        self._edit_track: dict | None = None      # the track whose lyrics are being edited
        self._edit_original = ""
        self._artist_html = ""
        # Keep the previous cover while the next one loads; fall back to the
        # placeholder only if that takes noticeably long.
        self._cover_wait = QTimer(self)
        self._cover_wait.setSingleShot(True)
        self._cover_wait.setInterval(400)
        self._cover_wait.timeout.connect(lambda: self._apply_cover(None, None))
        self.covers = CoverCache()
        self._asked: set[tuple] = set()           # albums a better cover was looked for
        self._shown: QPixmap | None = None
        self._synced: list[tuple[float, str]] = []
        self._times: list[float] = []
        self._current_line = -1
        self._lyrics_text = ""
        self._lyrics_source = ""

        root = QVBoxLayout(self)
        root.setContentsMargins(12, 12, 12, 10)
        root.setSpacing(6)
        self.cover = CoverLabel()
        root.addWidget(self.cover)
        self.title = WrapLabel("Nothing playing", 3)
        self.title.setObjectName("NowTitle")
        self.subtitle = WrapLabel("", 3)
        self.subtitle.setObjectName("NowArtist")
        self.badge = QLabel("")
        self.badge.setObjectName("SpecBadge")
        self.badge.setVisible(False)
        root.addWidget(self.title)
        root.addWidget(self.subtitle)
        root.addWidget(self.badge, 0, Qt.AlignLeft)

        self.tabs = QTabWidget()
        root.addWidget(self.tabs, 1)

        # --- lyrics tab
        lyr = QWidget()
        lv = QVBoxLayout(lyr)
        lv.setContentsMargins(4, 4, 4, 4)
        bar = QHBoxLayout()
        self.lyrics_src = ElidedLabel("")
        self.lyrics_src.setObjectName("Dim")
        self.btn_fetch = QPushButton("Fetch")
        self.btn_fetch.setToolTip("Look the lyrics up online (LRCLIB)")
        self.btn_edit = QPushButton("Edit")
        self.btn_save = QPushButton("Save…")
        self.btn_cancel = QPushButton("Cancel")
        bar.addWidget(self.lyrics_src, 1)
        for b in (self.btn_fetch, self.btn_edit, self.btn_save, self.btn_cancel):
            bar.addWidget(b)
        lv.addLayout(bar)
        self.stack = QStackedWidget()
        self.synced_view = QListWidget()
        self.synced_view.setWordWrap(True)
        self.synced_view.setSelectionMode(QListWidget.NoSelection)
        self.synced_view.setFocusPolicy(Qt.NoFocus)
        scroll_smoothly(self.synced_view)
        self.synced_view.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.synced_view.setResizeMode(QListView.Adjust)      # wrap again when the panel is resized
        self.synced_view.itemDoubleClicked.connect(self._seek_line)
        self.plain_view = QTextBrowser()
        self.editor = QPlainTextEdit()
        self.editor.setPlaceholderText("Paste or type lyrics here. LRC timestamps like [01:23.45] "
                                       "enable synchronized highlighting.")
        self.stack.addWidget(self.synced_view)
        self.stack.addWidget(self.plain_view)
        self.stack.addWidget(self.editor)
        lv.addWidget(self.stack, 1)
        self.tabs.addTab(lyr, "Lyrics")

        # --- artist tab
        self.artist_view = QTextBrowser()
        self.artist_view.setOpenExternalLinks(True)
        self.tabs.addTab(self.artist_view, "Artist")

        # --- technical tab
        tech = QWidget()
        tech_scroll = QScrollArea()
        tech_scroll.setWidgetResizable(True)
        tech_scroll.setFrameShape(QFrame.NoFrame)
        tech_scroll.setWidget(tech)
        self.tech_form = QFormLayout(tech)
        self.tech_labels: dict[str, QLabel] = {}
        for key, label in (("format", "Format"), ("bitdepth", "Bit depth"), ("samplerate", "Sample rate"),
                           ("bitrate", "Bitrate"), ("channels", "Channels"), ("duration", "Duration"),
                           ("filesize", "File size"), ("rg", "ReplayGain"), ("playcount", "Play count"),
                           ("path", "Location")):
            if key == "path":      # paths have no spaces to wrap at
                lbl = WrapLabel("—", 8)
            else:
                lbl = QLabel("—")
                lbl.setTextFormat(Qt.PlainText)
                lbl.setWordWrap(True)
                lbl.setTextInteractionFlags(Qt.TextSelectableByMouse)
            self.tech_labels[key] = lbl
            self.tech_form.addRow(label + ":", lbl)
        self.tabs.addTab(tech_scroll, "Details")

        save_menu = Menu(self)
        save_menu.addAction("Embed in audio file tags", lambda: self._save("tag"))
        save_menu.addAction("Save as .lrc file next to track", lambda: self._save("lrc"))
        self.btn_save.setMenu(save_menu)
        self.btn_save.setProperty("hasMenu", True)      # the style sheet keeps room for the arrow
        self.btn_fetch.clicked.connect(lambda: self._fetch_online(manual=True))
        self.btn_edit.clicked.connect(self._edit)
        self.btn_cancel.clicked.connect(self._cancel_edit)
        styles.accents().settled.connect(self._tint_line)
        styles.accents().themeChanged.connect(self._retheme_artist)
        self._set_editing(False)
        self._show_lyrics("", "")

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        h = self.height()
        share, lines = (0.42, 3) if h >= 600 else (0.34, 2) if h >= 450 else (0.2, 1)
        self.cover.set_limit(int(h * share))
        self.cover.setVisible(h >= 370)          # the transport bar still shows the cover
        self.title.set_max_lines(lines)
        self.subtitle.set_max_lines(lines)

    # -------------------------------------------------------------- track
    def set_track(self, track: dict | None) -> None:
        self._token += 1
        if self._editing:
            if track and track.get("path") == (self._edit_track or {}).get("path"):
                self._edit_track = track               # same file, refreshed tags
            elif self.editor.toPlainText() == self._edit_original:
                self._set_editing(False)
            # else: the next track started while somebody is typing.  The text stays
            # open, bound to its own track, until it is saved or cancelled.
        self.track = track
        self._sync_edit_bar()
        if not track:
            self.title.setText("Nothing playing")
            self.subtitle.setText("")
            self.badge.setVisible(False)
            self._cover_token += 1
            self._apply_cover(None, None)
            self._show_lyrics("", "")
            self._set_artist("")
            for lbl in self.tech_labels.values():
                lbl.setText("—")
            return
        self.title.setText(track.get("title") or os.path.basename(track.get("path", "")))
        parts = [track.get("artist") or "", track.get("album") or ""]
        if track.get("year"):
            parts.append(str(track["year"]))
        self.subtitle.setText(" • ".join(p for p in parts if p))
        spec = styles.spec_text(track)
        self.badge.setText(spec)
        self.badge.setVisible(bool(spec))
        self._fill_tech(track)
        self._load_cover(track)
        self._load_lyrics(track)
        self._load_artist(track)

    def refresh_cover(self) -> None:
        """Covers were changed on disk."""
        self.covers.clear()
        if self.track:
            self._load_cover(self.track)

    def _fill_tech(self, t: dict) -> None:
        L = self.tech_labels
        L["format"].setText(t.get("format") or "—")
        L["bitdepth"].setText(f"{t['bitdepth']}-bit" if t.get("bitdepth") else "—")
        L["samplerate"].setText(f"{int(t['samplerate']):,} Hz" if t.get("samplerate") else "—")
        L["bitrate"].setText(f"{t['bitrate']} kbps" if t.get("bitrate") else "—")
        ch = int(t.get("channels") or 0)
        L["channels"].setText({0: "—", 1: "Mono", 2: "Stereo"}.get(ch, f"{ch} channels"))
        L["duration"].setText(styles.fmt_time(t.get("duration") or 0))
        size = int(t.get("filesize") or 0)
        L["filesize"].setText(f"{size / 1048576:.1f} MB" if size else "—")
        rg = []
        if t.get("rg_track_gain") is not None:
            rg.append(f"track {t['rg_track_gain']:+.2f} dB")
        if t.get("rg_album_gain") is not None:
            rg.append(f"album {t['rg_album_gain']:+.2f} dB")
        if t.get("gain_db"):
            rg.append(f"applied {t['gain_db']:+.2f} dB")
        L["rg"].setText(", ".join(rg) or "—")
        L["playcount"].setText(str(t.get("playcount") or 0))
        L["path"].setText("Network stream" if is_url(str(t.get("path", ""))) else t.get("path", ""))

    def _apply_cover(self, pm: QPixmap | None, palette: dict | None) -> None:
        self._cover_wait.stop()
        if pm is not None and pm is self._shown:       # the next track of the same album
            return
        self._shown = pm
        self.cover.set_image(pm)
        self.coverChanged.emit(pm, palette)

    def _load_cover(self, track: dict) -> None:
        self._cover_token += 1
        token = self._cover_token
        path, url = track.get("path", ""), track.get("cover_url") or ""

        cover, generation = self.covers.get(track), self.covers.generation

        def done(result):
            if result is None or not result[3]:
                self._find_better(track)
            if result is None:
                if cover is not None:
                    cover.paths.add(path)       # no picture of its own: the album's will do
                elif token == self._cover_token:
                    self._apply_cover(None, None)
                return
            digest, image, palette, _good = result
            if image is None:             # it has the cover of its album
                cover.paths.add(path)
                return
            own = Cover(digest, QPixmap.fromImage(image), palette)
            own.paths.add(path)
            # a picture that differs from the album's belongs to this file alone
            if generation == self.covers.generation:
                self.covers.put(self.covers.keys(track)[-1 if cover is None else 0], own)
            if token == self._cover_token:
                self._apply_cover(own.pixmap, palette)

        def fail(_exc):
            if cover is None and token == self._cover_token:
                self._apply_cover(None, None)

        if not url and is_url(path):
            self._apply_cover(None, None)
            return
        if cover is not None:
            self._apply_cover(cover.pixmap, cover.palette)
            if url or path in cover.paths:
                return
            # shown at once; whether this file really has the same picture is checked once
        else:
            self._cover_wait.start()
        run_async(load_cover, dict(track), cover.digest if cover else "", local=not url,
                  on_done=done, on_error=fail)

    def _find_better(self, track: dict) -> None:
        """No cover, or one that is too small to look good: ask the Cover Art Archive in
        the background and swap the picture when there is a better one."""
        album = album_of(track)
        if is_url(track.get("path", "")) or not self.db.get("covers_autofetch") \
                or album in self._asked or not may_upgrade(track):
            return
        self._asked.add(album)

        def done(found):
            if not found:
                return
            self.covers.clear()
            if self.track and album_of(self.track) == album:
                self._load_cover(self.track)
            self.coverFound.emit(track)

        run_async(upgrade_cover, dict(track), on_done=done,
                  on_error=lambda _exc: self._asked.discard(album))       # offline: try again later

    # -------------------------------------------------------------- artist
    def _set_artist(self, html: str) -> None:
        self._artist_html = html
        self.artist_view.setHtml(html)

    def _retheme_artist(self) -> None:
        """Link colours are baked in when the text is set."""
        bar = self.artist_view.verticalScrollBar()
        pos = bar.value()
        self.artist_view.setHtml(self._artist_html)
        bar.setValue(pos)

    def _load_artist(self, track: dict) -> None:
        artist = track.get("albumartist") or track.get("artist") or ""
        if track.get("artist") and track.get("artist") != artist:
            artist = track["artist"]
        name = escape(str(artist))
        if not artist or not self.db.get("artist_info_autofetch"):
            self._set_artist(f"<h3>{name}</h3>" if artist else "")
            return
        token = self._token
        self._set_artist(f"<h3>{name}</h3><p><i>Loading artist information…</i></p>")

        def done(info):
            if token != self._token:
                return
            if not info:
                self._set_artist(f"<h3>{name}</h3><p><i>No biography found.</i></p>")
                return
            html = f"<h3>{escape(info['title'])}</h3>"
            if info.get("description"):
                html += f"<p><i>{escape(info['description'])}</i></p>"
            html += "".join(f"<p>{escape(para)}</p>" for para in info.get("extract", "").split("\n") if para)
            if str(info.get("url") or "").startswith("https://"):
                html += f'<p><a href="{escape(info["url"])}">Read more on Wikipedia</a></p>'
            self._set_artist(html)

        def fail(_exc):
            if token == self._token:
                self._set_artist(f"<h3>{name}</h3><p><i>Artist information unavailable (offline?).</i></p>")

        run_async(fetch_artist_info, artist, on_done=done, on_error=fail)

    # -------------------------------------------------------------- lyrics
    def _load_lyrics(self, track: dict) -> None:
        if self._editing_current():      # same file, shown again after a tag change
            return
        token = self._token
        self._show_lyrics("", "")

        def done(result):
            if token != self._token or self._editing_current():
                return
            text, source = result
            if text:
                self._show_lyrics(text, source)
            elif self.db.get("lyrics_autofetch") and track.get("source") != "radio":
                self._fetch_online(manual=False)

        if is_url(track.get("path", "")):
            done(("", ""))
        else:
            run_async(load_lyrics, track.get("path", ""), local=True, on_done=done,
                      on_error=lambda _exc: done(("", "")))

    def _fetch_online(self, manual: bool) -> None:
        t = self.track
        if not t:
            return
        token = self._token
        self.lyrics_src.setText("Searching LRCLIB…")

        def done(res):
            if token != self._token or self._editing_current():     # never overwrite what is being typed
                return
            text = res.get("synced") or res.get("plain") or ""
            if res.get("instrumental") and not text:
                self._show_lyrics("[Instrumental]", "LRCLIB")
            elif text:
                self._show_lyrics(text, "LRCLIB" + (" (synced)" if res.get("synced") else ""))
            else:
                self._show_lyrics(self._lyrics_text, self._lyrics_source)
                self.lyrics_src.setText("No lyrics found online")

        def fail(exc):
            if token != self._token or self._editing_current():
                return
            self._show_lyrics(self._lyrics_text, self._lyrics_source)
            self.lyrics_src.setText("Online lookup failed")
            if manual:
                QMessageBox.warning(self, "Lyrics", f"LRCLIB lookup failed:\n{exc}")

        run_async(fetch_lrclib, t.get("artist") or "", t.get("title") or "", t.get("album") or "",
                  float(t.get("duration") or 0), on_done=done, on_error=fail)

    def _show_lyrics(self, text: str, source: str) -> None:
        self._lyrics_text = text or ""
        self._lyrics_source = source
        self._synced = parse_lrc(self._lyrics_text)
        self._times = [t for t, _ in self._synced]
        self._current_line = -1
        self.synced_view.clear()
        if self._synced:
            font = self.synced_view.font()
            for t, line in self._synced:
                item = QListWidgetItem(line or "♪")
                item.setTextAlignment(Qt.AlignHCenter)
                item.setData(Qt.UserRole, t)
                item.setFont(font)
                self.synced_view.addItem(item)
            self.stack.setCurrentWidget(self.synced_view)
        else:
            if self._lyrics_text:
                self.plain_view.setPlainText(self._lyrics_text)
            else:
                self.plain_view.setHtml("<p align='center'><i>No lyrics available.</i></p>")
            self.stack.setCurrentWidget(self.plain_view)
        self.lyrics_src.setText(f"Source: {source}" if source else "")
        self.btn_save.setEnabled(bool(self._lyrics_text) and self._is_local(self.track))
        self._sync_edit_bar()
        self.lyricsChanged.emit(self._synced, self._lyrics_text)

    @staticmethod
    def _is_local(track: dict | None) -> bool:
        return bool(track) and not is_url(str(track.get("path", "")))

    def _tint_line(self) -> None:
        """The highlighted line follows the adaptive accent."""
        item = self.synced_view.item(self._current_line) if self._current_line >= 0 else None
        if item is not None:
            item.setForeground(QColor(styles.current()["accent2"]))

    def update_position(self, seconds: float) -> None:
        if not self._synced or self.stack.currentWidget() is not self.synced_view:
            return
        idx = bisect.bisect_right(self._times, seconds + 0.15) - 1
        if idx == self._current_line:
            return
        if 0 <= self._current_line < self.synced_view.count():
            old = self.synced_view.item(self._current_line)
            f = old.font()
            f.setBold(False)
            old.setFont(f)
            old.setForeground(QBrush())
        self._current_line = idx
        if idx >= 0:
            item = self.synced_view.item(idx)
            f = item.font()
            f.setBold(True)
            item.setFont(f)
            self._tint_line()
            self.synced_view.scrollToItem(item, QListWidget.PositionAtCenter)

    def _seek_line(self, item: QListWidgetItem) -> None:
        t = item.data(Qt.UserRole)
        if t is not None:
            self.seekRequested.emit(float(t))

    # -------------------------------------------------------------- editing
    def _editing_current(self) -> bool:
        return self._editing and self._edit_track is self.track

    def _set_editing(self, on: bool) -> None:
        self._editing = on
        self._edit_track = self.track if on else None
        self._sync_edit_bar()

    def _sync_edit_bar(self) -> None:
        on = self._editing
        other = on and self._edit_track is not self.track      # the player has moved on
        self.btn_cancel.setVisible(on)
        self.btn_fetch.setVisible(not on)
        self.btn_edit.setVisible(not other)
        self.btn_edit.setText("Done" if on else "Edit")
        if on:
            self.stack.setCurrentWidget(self.editor)
            self.btn_save.setEnabled(self._is_local(self._edit_track))
            name = self._edit_track.get("title") or os.path.basename(self._edit_track.get("path", ""))
            self.lyrics_src.setText(f"Editing: {name}")

    def _edit(self) -> None:
        if not self.track:
            return
        if self.stack.currentWidget() is self.editor:
            text = self.editor.toPlainText()
            self._set_editing(False)
            self._show_lyrics(text, "edited (unsaved)")
        else:
            self.editor.setPlainText(self._lyrics_text)
            self._edit_original = self.editor.toPlainText()
            self._set_editing(True)
            self.editor.setFocus()

    def _cancel_edit(self) -> None:
        self._set_editing(False)
        self._show_lyrics(self._lyrics_text, self._lyrics_source)

    def _save(self, target: str) -> None:
        track = self._edit_track if self._editing else self.track
        if not self._is_local(track):
            return
        current = track is self.track
        if self._editing and current:
            self._edit()                  # "Done", then save what is shown
        path = track["path"]
        text = self._lyrics_text if current else self.editor.toPlainText()
        try:
            if target == "tag":
                write_tags(path, {"lyrics": text})
                where = "embedded in the file tags"
            else:
                with open(lrc_sidecar(path), "w", encoding="utf-8") as fh:
                    fh.write(text)
                where = f"saved to {os.path.basename(lrc_sidecar(path))}"
        except Exception as exc:
            QMessageBox.warning(self, "Lyrics", f"Could not save lyrics:\n{exc}")
            return
        if current:
            self._lyrics_source = "embedded tag" if target == "tag" else ".lrc file"
        else:                             # back to the lyrics of the track that plays now
            self._cancel_edit()
        self.lyrics_src.setText(f"Lyrics {where}")
        self.lyricsSaved.emit(path)
