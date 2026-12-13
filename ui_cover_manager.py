"""Album cover manager: browse albums, spot missing art, fetch/apply covers."""
from __future__ import annotations

import logging
import os

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtGui import QIcon, QImage, QPixmap
from PySide6.QtWidgets import (QApplication, QCheckBox, QComboBox, QDialog, QFileDialog, QHBoxLayout, QLabel,
                               QLineEdit, QListView, QListWidget, QListWidgetItem, QMessageBox,
                               QProgressBar, QPushButton, QVBoxLayout)

import styles
from cover_art import decode_image
from database import Database
from lyrics_and_meta import fetch_cover_art, run_async
from tagging import read_cover, save_folder_cover, write_cover

log = logging.getLogger(__name__)
THUMB = 128


def apply_cover_to_paths(db: Database, paths: list[str], data: bytes | None,
                         embed: bool = True, folder: bool = True) -> list[str]:
    """Write (or remove when data is None) a cover for the given tracks."""
    errors = []
    done_dirs = set()
    for p in paths:
        if embed:
            try:
                write_cover(p, data)
            except Exception as exc:
                errors.append(f"{os.path.basename(p)}: {exc}")
        d = os.path.dirname(p)
        if folder and data and d not in done_dirs:
            done_dirs.add(d)
            try:
                save_folder_cover(p, data)
            except OSError as exc:
                errors.append(f"{d}: {exc}")
    db.set_has_cover(paths, bool(data) or any(read_cover(p) for p in paths[:1]))
    return errors


def read_image_file(path: str) -> tuple[bytes | None, str]:
    """(data, error) of an image the user picked; rejects files that are no image."""
    try:
        with open(path, "rb") as fh:
            data = fh.read()
    except OSError as exc:
        return None, str(exc)
    if decode_image(data).isNull():
        return None, f"{os.path.basename(path)} is not a readable image."
    return data, ""


def _thumbnail(path: str, dpr: float = 1.0) -> QImage | None:
    data = read_cover(path)
    if not data:
        return None
    img = decode_image(data, 800)
    if img.isNull():
        return None
    return _scaled(img, dpr)


def _scaled(img: QImage, dpr: float) -> QImage:
    """THUMB logical pixels, rendered in device pixels: sharp at 125 % to 200 %."""
    px = round(THUMB * dpr)
    img = img.scaled(px, px, Qt.KeepAspectRatio, Qt.SmoothTransformation)
    img.setDevicePixelRatio(dpr)
    return img


class CoverManagerDialog(QDialog):
    coversChanged = Signal()

    def __init__(self, db: Database, parent=None):
        super().__init__(parent)
        self.db = db
        self.setWindowTitle("Album Cover Manager")
        self.resize(980, 660)
        self._busy = False
        self._closed = False
        self._fetch_queue: list[QListWidgetItem] = []

        v = QVBoxLayout(self)
        top = QHBoxLayout()
        self.filter = QComboBox()
        self.filter.addItems(["All albums", "Albums without cover", "Albums with cover"])
        self.search = QLineEdit()
        self.search.setPlaceholderText("Filter albums…")
        self.search.setClearButtonEnabled(True)
        top.addWidget(self.filter)
        top.addWidget(self.search, 1)
        self.count = QLabel()
        self.count.setObjectName("Dim")
        top.addWidget(self.count)
        v.addLayout(top)

        self.list = QListWidget()
        self.list.setViewMode(QListView.IconMode)
        self.list.setIconSize(QSize(THUMB, THUMB))
        self.list.setGridSize(QSize(THUMB + 40, THUMB + 56))
        self.list.setResizeMode(QListView.Adjust)
        self.list.setMovement(QListView.Static)
        self.list.setWordWrap(True)
        self.list.setUniformItemSizes(True)
        self.list.setTextElideMode(Qt.ElideRight)
        self.list.setVerticalScrollMode(QListView.ScrollPerPixel)
        self.list.verticalScrollBar().setSingleStep(28)
        self.list.setSelectionMode(QListWidget.ExtendedSelection)
        v.addWidget(self.list, 1)

        opts = QHBoxLayout()
        self.embed = QCheckBox("Embed into audio files")
        self.embed.setChecked(True)
        self.folder = QCheckBox("Save cover.jpg in album folder")
        self.folder.setChecked(True)
        opts.addWidget(self.embed)
        opts.addWidget(self.folder)
        opts.addStretch(1)
        v.addLayout(opts)

        bottom = QHBoxLayout()
        self.fetch_missing = QPushButton("Fetch All Missing")
        self.fetch_sel = QPushButton("Fetch Selected")
        self.from_file = QPushButton("Set from File…")
        self.remove = QPushButton("Remove Cover")
        self.progress = QProgressBar()
        self.progress.setVisible(False)
        close = QPushButton("Close")
        self.fetch_missing.setObjectName("Primary")
        for w in (self.fetch_missing, self.fetch_sel, self.from_file, self.remove, close):
            w.setAutoDefault(False)      # Enter in the filter box must not start a download
        for w in (self.fetch_missing, self.fetch_sel, self.from_file, self.remove):
            bottom.addWidget(w)
        bottom.addWidget(self.progress, 2)
        bottom.addStretch(1)
        bottom.addWidget(close)
        v.addLayout(bottom)

        self._dpr = self.devicePixelRatioF()
        blank = styles.placeholder_cover(round(THUMB * self._dpr))
        blank.setDevicePixelRatio(self._dpr)
        self.placeholder = QIcon(blank)
        self.filter.currentIndexChanged.connect(self._apply_filter)
        self.search.textChanged.connect(self._apply_filter)
        self.fetch_missing.clicked.connect(self._fetch_all_missing)
        self.fetch_sel.clicked.connect(self._fetch_selected)
        self.from_file.clicked.connect(self._set_from_file)
        self.remove.clicked.connect(self._remove)
        close.clicked.connect(self.accept)
        self.list.itemDoubleClicked.connect(lambda it: self._fetch_items([it]))
        self._load()

    def _load(self) -> None:
        self.list.clear()
        albums = self.db.albums()
        for a in albums:
            item = QListWidgetItem(self.placeholder,
                                   f"{styles.one_line(a['album'])}\n{styles.one_line(a['artist'])}")
            item.setData(Qt.UserRole, a)
            item.setToolTip(styles.plain_tip(
                f"{a['artist']} — {a['album']} ({a['year'] or '?'})\n{a['count']} track(s)"))
            self.list.addItem(item)
        self._apply_filter()
        self._load_thumbs([self.list.item(i) for i in range(self.list.count())])

    def _load_thumbs(self, items: list[QListWidgetItem]) -> None:
        for item in items:
            album = item.data(Qt.UserRole)
            if not album["has_cover"]:
                continue

            def done(img, it=item):
                try:
                    if img is not None:
                        it.setIcon(QIcon(QPixmap.fromImage(img)))
                except RuntimeError:
                    pass

            run_async(self._thumb_job, album["sample"], local=True, on_done=done)

    def _thumb_job(self, path: str) -> QImage | None:
        return None if self._closed else _thumbnail(path, self._dpr)

    def done(self, result: int) -> None:
        self._closed = True
        self._fetch_queue.clear()
        super().done(result)

    def _apply_filter(self) -> None:
        mode = self.filter.currentIndex()
        text = self.search.text().lower().strip()
        shown = missing = 0
        for i in range(self.list.count()):
            item = self.list.item(i)
            a = item.data(Qt.UserRole)
            if not a["has_cover"]:
                missing += 1
            hide = (mode == 1 and a["has_cover"]) or (mode == 2 and not a["has_cover"])
            if text and text not in f"{a['album']} {a['artist']}".lower():
                hide = True
            item.setHidden(hide)
            shown += 0 if hide else 1
        self.count.setText(f"{shown} shown • {missing} missing of {self.list.count()}")

    def _set_cover(self, item: QListWidgetItem, data: bytes | None) -> list[str]:
        a = item.data(Qt.UserRole)
        paths = self.db.album_tracks(a["artist"], a["album"])
        errors = apply_cover_to_paths(self.db, paths, data, self.embed.isChecked(),
                                      self.folder.isChecked())
        self._show_cover(item, data)
        return errors

    def _show_cover(self, item: QListWidgetItem, data: bytes | None) -> None:
        a = dict(item.data(Qt.UserRole), has_cover=bool(data))
        item.setData(Qt.UserRole, a)
        img = decode_image(data, 800) if data else QImage()
        if not img.isNull():
            item.setIcon(QIcon(QPixmap.fromImage(_scaled(img, self._dpr))))
        else:
            item.setIcon(self.placeholder)
        self.coversChanged.emit()

    def _set_busy(self, busy: bool) -> None:
        self._busy = busy
        self.progress.setVisible(busy)
        for b in (self.fetch_missing, self.fetch_sel, self.from_file, self.remove):
            b.setEnabled(not busy)

    def _fetch_all_missing(self) -> None:
        items = [self.list.item(i) for i in range(self.list.count())
                 if not self.list.item(i).data(Qt.UserRole)["has_cover"]]
        self._fetch_items(items)

    def _fetch_selected(self) -> None:
        self._fetch_items(self.list.selectedItems())

    def _fetch_items(self, items: list[QListWidgetItem]) -> None:
        if self._busy:
            return
        if not items:
            QMessageBox.information(self, "Cover Manager", "Nothing to fetch.")
            return
        self._set_busy(True)
        self._fetch_queue = list(items)
        self._found = 0
        self.progress.setRange(0, len(items))
        self.progress.setValue(0)
        self._fetch_next()

    def _fetch_next(self) -> None:
        if not self._fetch_queue or not self.isVisible():
            self._set_busy(False)
            self._apply_filter()
            if self.isVisible():
                QMessageBox.information(self, "Cover Manager", f"Found {self._found} cover(s).")
            return
        item = self._fetch_queue.pop(0)
        a = item.data(Qt.UserRole)
        embed, folder = self.embed.isChecked(), self.folder.isChecked()

        def work():      # download and write in the worker, the window stays responsive
            data = fetch_cover_art(a["artist"], a["album"])
            errors = []
            if data:
                errors = apply_cover_to_paths(self.db, self.db.album_tracks(a["artist"], a["album"]),
                                              data, embed, folder)
            return data, errors

        def done(result):
            if self._closed:
                return
            data, errors = result
            if data:
                self._found += 1
                self._show_cover(item, data)
            for e in errors[:3]:
                log.warning("Cover not written: %s", e)
            self.progress.setValue(self.progress.value() + 1)
            self._fetch_next()

        def fail(_exc):
            if not self._closed:
                self.progress.setValue(self.progress.value() + 1)
                self._fetch_next()

        run_async(work, on_done=done, on_error=fail)

    def _set_from_file(self) -> None:
        items = self.list.selectedItems()
        if not items:
            QMessageBox.information(self, "Cover Manager", "Select one or more albums first.")
            return
        path, _ = QFileDialog.getOpenFileName(self, "Choose Cover Image", "",
                                              "Images (*.jpg *.jpeg *.png *.webp *.bmp)")
        if not path:
            return
        data, problem = read_image_file(path)
        if data is None:
            QMessageBox.warning(self, "Cover Manager", problem)
            return
        errors = []
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            for item in items:
                errors += self._set_cover(item, data)
        finally:
            QApplication.restoreOverrideCursor()
        self._apply_filter()
        if errors:
            QMessageBox.warning(self, "Cover Manager", "\n".join(errors[:15]))

    def _remove(self) -> None:
        items = self.list.selectedItems()
        if not items:
            return
        if QMessageBox.question(self, "Remove Cover",
                                f"Remove embedded covers from {len(items)} album(s)?") != QMessageBox.Yes:
            return
        folder = self.folder.isChecked()
        self.folder.setChecked(False)
        errors = []
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            for item in items:
                errors += self._set_cover(item, None)
        finally:
            QApplication.restoreOverrideCursor()
            self.folder.setChecked(folder)
        self._apply_filter()
        if errors:
            QMessageBox.warning(self, "Cover Manager", "\n".join(errors[:15]))
