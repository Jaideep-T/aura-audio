"""Batch tag editor, MusicBrainz candidate picker and auto-tagger."""
from __future__ import annotations

import os

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (QAbstractItemView, QApplication, QCheckBox, QComboBox, QDialog,
                               QDialogButtonBox, QFileDialog, QFormLayout, QHBoxLayout,
                               QHeaderView, QLabel, QLineEdit, QListWidget, QListWidgetItem,
                               QMessageBox, QPlainTextEdit, QProgressDialog, QPushButton,
                               QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget)

import styles
from lyrics_and_meta import fetch_cover_art, musicbrainz_search, run_async
from tagging import TagError, read_cover, read_tags, write_cover, write_tags
from ui_cover_manager import read_image_file
from cover_art import decode_image
from ui_widgets import ElidedLabel, rounded_pixmap, scroll_page

TEXT_FIELDS = [("title", "Title"), ("artist", "Artist"), ("album", "Album"),
               ("albumartist", "Album Artist"), ("year", "Year"), ("track", "Track #"),
               ("disc", "Disc #"), ("genre", "Genre")]
ALBUM_FIELDS = {"album", "albumartist", "year", "genre"}
MULTI = "(multiple values)"


class CandidateDialog(QDialog):
    """Let the user choose one MusicBrainz match."""

    def __init__(self, candidates: list[dict], parent=None):
        super().__init__(parent)
        self.setWindowTitle("MusicBrainz Results")
        self.resize(720, 380)
        v = QVBoxLayout(self)
        self.list = QListWidget()
        for c in candidates:
            text = (f"[{c['score']}]  {c['artist']} — {c['title']}   |   {c['album']}"
                    f" ({c['year'] or '?'})  track {c['track'] or '?'}")
            item = QListWidgetItem(styles.one_line(text))
            item.setToolTip(styles.plain_tip(text))
            item.setData(Qt.UserRole, c)
            self.list.addItem(item)
        if self.list.count():
            self.list.setCurrentRow(0)
        self.list.itemDoubleClicked.connect(lambda _: self.accept())
        v.addWidget(self.list)
        b = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        b.accepted.connect(self.accept)
        b.rejected.connect(self.reject)
        v.addWidget(b)

    def selected(self) -> dict | None:
        item = self.list.currentItem()
        return item.data(Qt.UserRole) if item else None


class TagEditorDialog(QDialog):
    tagsSaved = Signal(list, dict)   # written paths, changed fields

    def __init__(self, paths: list[str], parent=None):
        super().__init__(parent)
        self.paths = [p for p in paths if os.path.isfile(p)]
        self.setWindowTitle(f"Edit Tags — {len(self.paths)} file(s)")
        self.resize(760, 600)
        self._dirty: set[str] = set()
        self._cover_action: tuple[str, bytes | None] | None = None
        self._loading = True

        self.originals: dict[str, dict] = {}
        for p in self.paths:
            try:
                self.originals[p] = read_tags(p)
            except TagError:
                continue
        self.paths = [p for p in self.paths if p in self.originals]

        outer = QVBoxLayout(self)
        page = QWidget()
        root = QHBoxLayout(page)
        root.setContentsMargins(0, 0, 6, 0)
        left = QVBoxLayout()
        form = QFormLayout()
        self.edits: dict[str, QLineEdit] = {}
        for key, label in TEXT_FIELDS:
            e = QLineEdit()
            e.textEdited.connect(lambda _t, k=key: self._dirty.add(k))
            self.edits[key] = e
            form.addRow(label + ":", e)
        self.rating = QComboBox()
        self.rating.addItems(["(unchanged)", "No rating", "★", "★★", "★★★", "★★★★", "★★★★★"])
        self.rating.activated.connect(lambda _i: self._dirty.add("rating"))
        form.addRow("Rating:", self.rating)
        left.addLayout(form)
        left.addWidget(QLabel("Lyrics:"))
        self.lyrics = QPlainTextEdit()
        self.lyrics.setMinimumHeight(90)
        self.lyrics.textChanged.connect(self._lyrics_changed)
        left.addWidget(self.lyrics, 1)
        mb = QPushButton("Look up on MusicBrainz…")
        mb.clicked.connect(self._lookup)
        left.addWidget(mb)
        root.addLayout(left, 3)

        root.addSpacing(10)
        right = QVBoxLayout()
        self.cover = QLabel()
        self.cover.setFixedSize(220, 220)
        self.cover.setAlignment(Qt.AlignCenter)
        right.addWidget(self.cover)
        for text, slot in (("Load Image…", self._cover_from_file),
                           ("Fetch from Cover Art Archive", self._cover_online),
                           ("Remove Embedded Cover", self._cover_remove)):
            b = QPushButton(text)
            b.clicked.connect(slot)
            right.addWidget(b)
        right.addSpacing(6)
        self.files_box = QVBoxLayout()       # one elided line per file
        self.files_box.setSpacing(2)
        right.addLayout(self.files_box)
        right.addStretch(1)
        root.addLayout(right, 2)
        buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.save)
        buttons.rejected.connect(self.reject)

        self._populate()
        self._loading = False
        outer.addWidget(scroll_page(page), 1)
        outer.addWidget(buttons)             # below the scrolling part: always visible

    def _populate(self) -> None:
        values = list(self.originals.values())
        for key, _ in TEXT_FIELDS:
            vals = {str(v.get(key) or "") for v in values}
            e = self.edits[key]
            if len(vals) == 1:
                e.setText(vals.pop())
            else:
                e.setText("")
                e.setPlaceholderText(MULTI + " — type to overwrite all")
        ratings = {int(v.get("rating") or 0) for v in values}
        self.rating.setCurrentIndex(ratings.pop() + 1 if len(ratings) == 1 else 0)
        lyrics = {v.get("lyrics") or "" for v in values}
        if len(lyrics) == 1:
            self.lyrics.setPlainText(lyrics.pop())
        else:
            self.lyrics.setPlaceholderText(MULTI)
        names = [os.path.basename(p) for p in self.paths]
        shown = names[:8] + ([f"… and {len(names) - 8} more"] if len(names) > 8 else [])
        for name in shown:
            lbl = ElidedLabel(name)
            lbl.setObjectName("Dim")
            self.files_box.addWidget(lbl)
        if len(names) > 8:
            lbl.setToolTip(styles.plain_tip("\n".join(names[8:40]) + ("\n…" if len(names) > 40 else "")))
        data = read_cover(self.paths[0]) if self.paths else None
        self._show_cover(data)

    def _lyrics_changed(self) -> None:
        if not self._loading:
            self._dirty.add("lyrics")

    def _show_cover(self, data: bytes | None) -> None:
        pm = QPixmap.fromImage(decode_image(data, 880)) if data else QPixmap()
        if pm.isNull():
            pm = styles.placeholder_cover(220)
        self.cover.setPixmap(rounded_pixmap(pm, 220, 12, self.devicePixelRatioF()))

    # ---------------------------------------------------------------- cover
    def _cover_from_file(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "Choose Cover Image", "",
                                              "Images (*.jpg *.jpeg *.png *.webp *.bmp)")
        if path:
            data, problem = read_image_file(path)
            if data is None:
                QMessageBox.warning(self, "Cover Art", problem)
                return
            self._cover_action = ("set", data)
            self._show_cover(data)

    def _cover_online(self) -> None:
        artist = self.edits["albumartist"].text() or self.edits["artist"].text()
        album = self.edits["album"].text()
        if not album:
            QMessageBox.information(self, "Cover Art", "Enter an album name first.")
            return
        self.setCursor(Qt.WaitCursor)

        def done(data):
            self.unsetCursor()
            if not self.isVisible():      # the editor was closed meanwhile
                return
            if not data:
                QMessageBox.information(self, "Cover Art", "No cover found on Cover Art Archive.")
                return
            self._cover_action = ("set", data)
            self._show_cover(data)

        def fail(exc):
            self.unsetCursor()
            if not self.isVisible():
                return
            QMessageBox.warning(self, "Cover Art", f"Lookup failed: {exc}")

        run_async(fetch_cover_art, artist, album, on_done=done, on_error=fail)

    def _cover_remove(self) -> None:
        self._cover_action = ("remove", None)
        self._show_cover(None)

    # ---------------------------------------------------------- MusicBrainz
    def _lookup(self) -> None:
        artist, title, album = (self.edits["artist"].text(), self.edits["title"].text(),
                                self.edits["album"].text())
        if not (artist or title or album):
            QMessageBox.information(self, "MusicBrainz", "Enter at least an artist, title or album.")
            return
        multi = len(self.paths) > 1
        self.setCursor(Qt.WaitCursor)

        def done(cands):
            self.unsetCursor()
            if not self.isVisible():
                return
            if not cands:
                QMessageBox.information(self, "MusicBrainz", "No matches found.")
                return
            dlg = CandidateDialog(cands, self)
            styles.tint_dialog(dlg)
            if dlg.exec() != QDialog.Accepted or not dlg.selected():
                return
            c = dlg.selected()
            for key, _ in TEXT_FIELDS:
                if multi and key not in ALBUM_FIELDS:
                    continue
                if c.get(key):
                    self.edits[key].setText(str(c[key]))
                    self._dirty.add(key)

        def fail(exc):
            self.unsetCursor()
            if not self.isVisible():
                return
            QMessageBox.warning(self, "MusicBrainz", f"Lookup failed: {exc}")

        run_async(musicbrainz_search, artist, "" if multi else title, album,
                  on_done=done, on_error=fail)

    # ------------------------------------------------------------------ save
    def changes(self) -> dict:
        out = {}
        for key in self._dirty:
            if key in self.edits:
                out[key] = self.edits[key].text().strip()
            elif key == "rating" and self.rating.currentIndex() > 0:
                out["rating"] = self.rating.currentIndex() - 1
            elif key == "lyrics":
                out["lyrics"] = self.lyrics.toPlainText()
        return out

    def save(self) -> None:
        changes = self.changes()
        if not changes and self._cover_action is None:
            self.reject()
            return
        progress = QProgressDialog("Writing tags…", "Cancel", 0, len(self.paths), self)
        progress.setWindowModality(Qt.WindowModal)
        errors, written = [], []
        for i, path in enumerate(self.paths):
            if progress.wasCanceled():
                break
            progress.setValue(i)
            QApplication.processEvents()
            try:
                if changes:
                    write_tags(path, changes)
                if self._cover_action is not None:
                    write_cover(path, self._cover_action[1])
                written.append(path)
            except Exception as exc:
                errors.append(f"{os.path.basename(path)}: {exc}")
        progress.setValue(len(self.paths))
        if errors:
            QMessageBox.warning(self, "Edit Tags", "Some files could not be written:\n\n" +
                                "\n".join(errors[:15]))
        self.tagsSaved.emit(written, changes)
        self.accept()


class AutoTagDialog(QDialog):
    """Look up every selected track on MusicBrainz and fill in missing tags."""
    tagsSaved = Signal(list, dict)
    COLS = ["Apply", "File", "Artist", "Title", "Album", "Album Artist", "Year", "Track", "Genre", "Score"]
    KEYS = ["artist", "title", "album", "albumartist", "year", "track", "genre"]

    def __init__(self, tracks: list[dict], parent=None):
        super().__init__(parent)
        self.setWindowTitle("Auto-Tag via MusicBrainz")
        self.resize(1000, 520)
        self.tracks = [t for t in tracks if os.path.isfile(t.get("path", ""))]
        self.results: dict[int, dict] = {}
        self._index = 0
        self._cancelled = False

        v = QVBoxLayout(self)
        info = QLabel("Matches are looked up one per second (MusicBrainz rate limit). "
                      "Review the proposals, untick rows you don't want, then Apply.")
        info.setWordWrap(True)
        v.addWidget(info)
        self.table = QTableWidget(len(self.tracks), len(self.COLS))
        self.table.setHorizontalHeaderLabels(self.COLS)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)     # edits were never applied
        self.table.setVerticalScrollMode(QAbstractItemView.ScrollPerPixel)
        self.table.setHorizontalScrollMode(QAbstractItemView.ScrollPerPixel)
        self.table.verticalHeader().setVisible(False)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.Interactive)
        self.table.horizontalHeader().setStretchLastSection(True)
        for row, t in enumerate(self.tracks):
            chk = QTableWidgetItem()
            chk.setFlags(Qt.ItemIsUserCheckable | Qt.ItemIsEnabled)
            chk.setCheckState(Qt.Unchecked)
            self.table.setItem(row, 0, chk)
            self.table.setItem(row, 1, QTableWidgetItem(os.path.basename(t["path"])))
            for c in range(2, len(self.COLS)):
                self.table.setItem(row, c, QTableWidgetItem("…"))
        for col, width in enumerate((58, 200, 130, 170, 160, 130, 60, 56, 90)):
            self.table.setColumnWidth(col, width)
        v.addWidget(self.table, 1)
        opts = QHBoxLayout()
        self.overwrite = QCheckBox("Overwrite existing values (otherwise only fill empty fields)")
        self.status = QLabel("")
        opts.addWidget(self.overwrite)
        opts.addStretch(1)
        opts.addWidget(self.status)
        v.addLayout(opts)
        buttons = QDialogButtonBox()
        self.apply_btn = buttons.addButton("Apply", QDialogButtonBox.AcceptRole)
        buttons.addButton(QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.apply)
        buttons.rejected.connect(self.reject)
        v.addWidget(buttons)
        self._lookup_next()

    def reject(self) -> None:
        self._cancelled = True
        super().reject()

    def _lookup_next(self) -> None:
        if self._cancelled:
            return
        if self._index >= len(self.tracks):
            self.status.setText("Lookup finished.")
            return
        row = self._index
        t = self.tracks[row]
        self.status.setText(f"Looking up {row + 1}/{len(self.tracks)}…")
        artist, title = t.get("artist") or "", t.get("title") or ""
        if not title:
            title = os.path.splitext(os.path.basename(t["path"]))[0]

        def done(cands):
            if self._cancelled:
                return
            self._fill(row, cands[0] if cands else None)
            self._index += 1
            self._lookup_next()

        def fail(exc):
            if self._cancelled:
                return
            self.table.item(row, 9).setText(f"error: {exc}")
            self._index += 1
            self._lookup_next()

        run_async(musicbrainz_search, artist, title, t.get("album") or "", 5,
                  on_done=done, on_error=fail)

    def _fill(self, row: int, cand: dict | None) -> None:
        if cand is None:
            for c in range(2, len(self.COLS)):
                self.table.item(row, c).setText("")
            self.table.item(row, 9).setText("no match")
            return
        self.results[row] = cand
        for i, key in enumerate(self.KEYS):
            self.table.item(row, i + 2).setText(str(cand.get(key) or ""))
        self.table.item(row, 9).setText(str(cand["score"]))
        if cand["score"] >= 90:
            self.table.item(row, 0).setCheckState(Qt.Checked)

    def apply(self) -> None:
        written, errors = [], []
        self._cancelled = True       # no more lookups
        progress = QProgressDialog("Writing tags…", "Cancel", 0, len(self.tracks), self)
        progress.setWindowModality(Qt.WindowModal)
        for row, t in enumerate(self.tracks):
            if progress.wasCanceled():
                break
            progress.setValue(row)
            QApplication.processEvents()
            if self.table.item(row, 0).checkState() != Qt.Checked or row not in self.results:
                continue
            cand = self.results[row]
            changes = {}
            for key in self.KEYS:
                new = str(cand.get(key) or "")
                if not new:
                    continue
                current = str(t.get(key) or "")
                if current in ("0",):
                    current = ""
                if self.overwrite.isChecked() or not current:
                    changes[key] = new
            if not changes:
                continue
            try:
                write_tags(t["path"], changes)
                written.append(t["path"])
            except Exception as exc:
                errors.append(f"{os.path.basename(t['path'])}: {exc}")
        progress.setValue(len(self.tracks))
        if errors:
            QMessageBox.warning(self, "Auto-Tag", "Some files could not be written:\n\n" + "\n".join(errors[:15]))
        self.tagsSaved.emit(written, {})
        self.accept()
