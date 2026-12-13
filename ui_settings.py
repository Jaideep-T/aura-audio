"""Settings dialog: general, library, playback/output, shortcuts, lyrics, scrobbling."""
from __future__ import annotations

import os

from PySide6.QtWidgets import (QCheckBox, QComboBox, QDialog, QDialogButtonBox, QDoubleSpinBox,
                               QFileDialog, QFormLayout, QGroupBox, QHBoxLayout, QLabel,
                               QLineEdit, QListWidget, QMessageBox, QPushButton, QSpinBox,
                               QTabWidget, QVBoxLayout, QWidget)

import audio_devices
import styles
from audio_engine import AudioEngine
from database import Database
from lyrics_and_meta import lastfm_get_session, run_async
from scanner import LibraryScanner
from shortcuts import manager
from ui_shortcuts import ShortcutsPage
from ui_widgets import scroll_page

NOTIFICATIONS = [("off", "Off"), ("tray", "Only When Minimized to Tray"), ("always", "Always")]


class SettingsDialog(QDialog):
    def __init__(self, db: Database, engine: AudioEngine, scanner: LibraryScanner,
                 scrobbler=None, parent=None):
        super().__init__(parent)
        self.db, self.engine, self.scanner, self.scrobbler = db, engine, scanner, scrobbler
        self.setWindowTitle("Settings")
        self.resize(760, 640)
        root = QVBoxLayout(self)
        tabs = self.tabs = QTabWidget()
        root.addWidget(tabs, 1)
        self._links: list[QLabel] = []
        self.shortcuts: ShortcutsPage | None = None
        for make, label in ((self._general_tab, "General"), (self._library_tab, "Library"),
                            (self._playback_tab, "Playback"), (self._shortcuts_tab, "Keyboard Shortcuts"),
                            (self._lyrics_tab, "Lyrics && Info"), (self._scrobble_tab, "Scrobbling")):
            page = make()
            tabs.addTab(page if page is self.shortcuts else scroll_page(page), label)    # its table scrolls itself
        styles.accents().themeChanged.connect(self._retheme_links)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel | QDialogButtonBox.Apply)
        buttons.accepted.connect(self._ok)
        buttons.rejected.connect(self.reject)
        buttons.button(QDialogButtonBox.Apply).clicked.connect(self.save)
        root.addWidget(buttons)

    def show_tab(self, title: str) -> None:
        for i in range(self.tabs.count()):
            if self.tabs.tabText(i) == title:
                self.tabs.setCurrentIndex(i)

    def _retheme_links(self) -> None:
        """"Apply" can switch the theme under the open dialog; link colours are
        baked in when the text is set."""
        for label in self._links:
            text = label.text()
            label.setText("")
            label.setText(text)

    # ---------------------------------------------------------------- tabs
    def _general_tab(self) -> QWidget:
        w = QWidget()
        f = QFormLayout(w)
        self.theme = QComboBox()
        for key, theme in styles.THEMES.items():
            self.theme.addItem(theme["name"], key)
        self.theme.setCurrentIndex(self.theme.findData(styles.normalize_theme(self.db.get("theme"))))
        self.adaptive = QCheckBox("Match accent colors to the album art")
        self.adaptive.setChecked(bool(self.db.get("adaptive_accent")))
        self.tray = QCheckBox("Minimize to system tray when the window is closed")
        self.tray.setChecked(bool(self.db.get("minimize_to_tray")))
        self.notify = QComboBox()
        for key, label in NOTIFICATIONS:
            self.notify.addItem(label, key)
        self.notify.setCurrentIndex(max(0, self.notify.findData(self.db.get("track_notifications"))))
        self.notify.setToolTip("A Windows message with the title, once a track has played for 1.5 seconds")
        f.addRow("Theme:", self.theme)
        f.addRow("Track Change Notifications:", self.notify)
        f.addRow(self.adaptive)
        f.addRow(self.tray)
        return w

    def _shortcuts_tab(self) -> QWidget:
        self.shortcuts = ShortcutsPage(bool(self.db.get("media_keys")))
        return self.shortcuts

    def _library_tab(self) -> QWidget:
        w = QWidget()
        v = QVBoxLayout(w)
        v.addWidget(QLabel("Music folders:"))
        self.folders = QListWidget()
        self.folders.addItems(self.db.get("library_folders") or [])
        v.addWidget(self.folders, 1)
        row = QHBoxLayout()
        add = QPushButton("Add Folder…")
        rem = QPushButton("Remove")
        rescan = QPushButton("Rescan Library")
        row.addWidget(add)
        row.addWidget(rem)
        row.addStretch(1)
        row.addWidget(rescan)
        v.addLayout(row)
        self.watch = QCheckBox("Watch folders for new and modified files")
        self.watch.setChecked(bool(self.db.get("watch_folders")))
        v.addWidget(self.watch)
        add.clicked.connect(self._add_folder)
        rem.clicked.connect(self._remove_folder)
        rescan.clicked.connect(self._rescan)
        return w

    def _playback_tab(self) -> QWidget:
        w = QWidget()
        v = QVBoxLayout(w)
        out = QGroupBox("Output")
        of = QFormLayout(out)
        self.device = QComboBox()
        self.device.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.device.setMinimumContentsLength(24)     # device names can be very long
        self._device = (self.db.get("output_device") or "", self.db.get("output_endpoint") or "")
        self._list_devices()
        self.device.activated.connect(lambda _i: setattr(self, "_device", tuple(self.device.currentData())))
        self.engine.outputsChanged.connect(self._list_devices)      # plugged in while the dialog is open
        refresh = QPushButton("Refresh")
        refresh.clicked.connect(self.engine.refresh_outputs)
        row = QHBoxLayout()
        row.addWidget(self.device, 1)
        row.addWidget(refresh)
        of.addRow("Device:", row)
        v.addWidget(out)

        fade = QGroupBox("Gapless && crossfade")
        ff = QFormLayout(fade)
        self.crossfade = QDoubleSpinBox()
        self.crossfade.setRange(0.0, 10.0)
        self.crossfade.setSingleStep(0.5)
        self.crossfade.setSuffix(" s")
        self.crossfade.setValue(float(self.db.get("crossfade") or 0.0))
        self.fade_ms = QSpinBox()
        self.fade_ms.setRange(0, 3000)
        self.fade_ms.setSingleStep(50)
        self.fade_ms.setSuffix(" ms")
        self.fade_ms.setValue(int(self.db.get("fade_ms") or 0))
        ff.addRow("Crossfade between tracks:", self.crossfade)
        ff.addRow("Fade out on pause / stop:", self.fade_ms)
        hint = QLabel("A crossfade of 0 s gives sample-accurate gapless playback.")
        hint.setObjectName("Dim")
        ff.addRow(hint)
        v.addWidget(fade)

        rg = QGroupBox("ReplayGain")
        rf = QFormLayout(rg)
        self.rg_mode = QComboBox()
        self.rg_mode.addItem("Off", "off")
        self.rg_mode.addItem("Track gain", "track")
        self.rg_mode.addItem("Album gain", "album")
        self.rg_mode.setCurrentIndex(max(0, self.rg_mode.findData(self.db.get("replaygain_mode"))))
        self.rg_pre = QDoubleSpinBox()
        self.rg_pre.setRange(-15.0, 15.0)
        self.rg_pre.setSingleStep(0.5)
        self.rg_pre.setSuffix(" dB")
        self.rg_pre.setValue(float(self.db.get("replaygain_preamp") or 0.0))
        self.rg_noclip = QCheckBox("Prevent clipping using peak values")
        self.rg_noclip.setChecked(bool(self.db.get("replaygain_noclip")))
        rf.addRow("Mode:", self.rg_mode)
        rf.addRow("Preamp:", self.rg_pre)
        rf.addRow(self.rg_noclip)
        v.addWidget(rg)
        v.addStretch(1)
        return w

    def _list_devices(self) -> None:
        """Every output that is connected.  The chosen one stays in the list when it is not,
        so that OK does not replace it."""
        label, endpoint = self._device
        found = self.engine.outputs()
        self.device.clear()
        self.device.addItem("System Default (Auto-Follow Windows)", ("", ""))
        current = 0
        for output, name in zip(found, audio_devices.names(found)):
            self.device.addItem(name, (output.label, output.endpoint))
            if label and (output.endpoint == endpoint or (not current and output.label == label)):
                current = self.device.count() - 1
        if label and not current:
            self.device.addItem(f"{label.split(' [')[0]} (not connected)", (label, endpoint))
            current = self.device.count() - 1
        self.device.setCurrentIndex(current)

    def _lyrics_tab(self) -> QWidget:
        w = QWidget()
        f = QFormLayout(w)
        self.lyrics_auto = QCheckBox("Fetch lyrics from LRCLIB when none are embedded")
        self.lyrics_auto.setChecked(bool(self.db.get("lyrics_autofetch")))
        self.artist_auto = QCheckBox("Fetch artist biography from Wikipedia")
        self.artist_auto.setChecked(bool(self.db.get("artist_info_autofetch")))
        self.covers_auto = QCheckBox("Find a larger cover online when a file has none or only a tiny one")
        self.covers_auto.setToolTip("Sends the artist and album of the playing track to MusicBrainz.\n"
                                    "Pictures are kept in the program's cache; music files are not changed.")
        self.covers_auto.setChecked(bool(self.db.get("covers_autofetch")))
        f.addRow(self.lyrics_auto)
        f.addRow(self.artist_auto)
        f.addRow(self.covers_auto)
        return w

    def _scrobble_tab(self) -> QWidget:
        w = QWidget()
        v = QVBoxLayout(w)
        lf = QGroupBox("Last.fm")
        lff = QFormLayout(lf)
        self.lf_enabled = QCheckBox("Scrobble to Last.fm")
        self.lf_enabled.setChecked(bool(self.db.get("lastfm_enabled")))
        self.lf_key = QLineEdit(self.db.get("lastfm_api_key") or "")
        self.lf_secret = QLineEdit(self.db.get("lastfm_secret") or "")
        self.lf_secret.setEchoMode(QLineEdit.Password)
        self.lf_user = QLineEdit(self.db.get("lastfm_user") or "")
        self.lf_pass = QLineEdit()
        self.lf_pass.setEchoMode(QLineEdit.Password)
        self.lf_pass.setPlaceholderText("Only used once to obtain a session key; never stored")
        self.lf_session = QLineEdit(self.db.get("lastfm_session") or "")
        self.lf_session.setReadOnly(True)
        auth = QPushButton("Authenticate")
        auth.clicked.connect(self._lastfm_auth)
        lff.addRow(self.lf_enabled)
        lff.addRow("API key:", self.lf_key)
        lff.addRow("Shared secret:", self.lf_secret)
        lff.addRow("Username:", self.lf_user)
        lff.addRow("Password:", self.lf_pass)
        row = QHBoxLayout()
        row.addWidget(self.lf_session, 1)
        row.addWidget(auth)
        lff.addRow("Session key:", row)
        link = QLabel('Create an API account at <a href="https://www.last.fm/api/account/create">'
                      'last.fm/api/account/create</a>.')
        link.setOpenExternalLinks(True)
        link.setWordWrap(True)
        self._links.append(link)
        lff.addRow(link)
        v.addWidget(lf)

        lb = QGroupBox("ListenBrainz")
        lbf = QFormLayout(lb)
        self.lb_enabled = QCheckBox("Submit listens to ListenBrainz")
        self.lb_enabled.setChecked(bool(self.db.get("listenbrainz_enabled")))
        self.lb_token = QLineEdit(self.db.get("listenbrainz_token") or "")
        self.lb_token.setEchoMode(QLineEdit.Password)
        lbf.addRow(self.lb_enabled)
        lbf.addRow("User token:", self.lb_token)
        lbl = QLabel('Find your token at <a href="https://listenbrainz.org/settings/">listenbrainz.org/settings</a>.')
        lbl.setOpenExternalLinks(True)
        lbl.setWordWrap(True)
        self._links.append(lbl)
        lbf.addRow(lbl)
        v.addWidget(lb)

        q = QHBoxLayout()
        self.queue_label = QLabel(f"Offline queue: {self.db.pending_scrobble_count()} pending")
        retry = QPushButton("Retry Now")
        retry.clicked.connect(self._retry)
        q.addWidget(self.queue_label, 1)
        q.addWidget(retry)
        v.addLayout(q)
        v.addStretch(1)
        return w

    # ------------------------------------------------------------- actions
    def _add_folder(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, "Add Music Folder")
        if folder:
            folder = os.path.normpath(folder)
            existing = [self.folders.item(i).text() for i in range(self.folders.count())]
            if folder not in existing:
                self.folders.addItem(folder)

    def _remove_folder(self) -> None:
        # only the list changes here: the library follows in save(), so that
        # Cancel really cancels
        for item in self.folders.selectedItems():
            self.folders.takeItem(self.folders.row(item))

    def _rescan(self) -> None:
        self.save()
        self.scanner.scan_all()

    def _lastfm_auth(self) -> None:
        key, secret = self.lf_key.text().strip(), self.lf_secret.text().strip()
        user, pw = self.lf_user.text().strip(), self.lf_pass.text()
        if not all((key, secret, user, pw)):
            QMessageBox.warning(self, "Last.fm", "Enter API key, shared secret, username and password.")
            return

        def done(session_key):
            self.lf_session.setText(session_key)
            self.lf_pass.clear()
            QMessageBox.information(self, "Last.fm", "Authenticated successfully.")

        def fail(exc):
            QMessageBox.warning(self, "Last.fm", f"Authentication failed:\n{exc}")

        run_async(lastfm_get_session, key, secret, user, pw, on_done=done, on_error=fail)

    def _retry(self) -> None:
        self.save()
        if self.scrobbler is not None:
            self.scrobbler.flush_queue()
        self.queue_label.setText(f"Offline queue: {self.db.pending_scrobble_count()} pending")

    def save(self) -> None:
        db = self.db
        folders = [self.folders.item(i).text() for i in range(self.folders.count())]
        old = db.get("library_folders") or []
        watch_changed = bool(db.get("watch_folders")) != self.watch.isChecked()
        db.set_many({
            "theme": self.theme.currentData(),
            "adaptive_accent": self.adaptive.isChecked(),
            "minimize_to_tray": self.tray.isChecked(),
            "track_notifications": self.notify.currentData(),
            "media_keys": self.shortcuts.media_keys.isChecked(),
            "library_folders": folders,
            "watch_folders": self.watch.isChecked(),
            "output_device": self._device[0],
            "output_endpoint": self._device[1],
            "crossfade": self.crossfade.value(),
            "fade_ms": self.fade_ms.value(),
            "replaygain_mode": self.rg_mode.currentData(),
            "replaygain_preamp": self.rg_pre.value(),
            "replaygain_noclip": self.rg_noclip.isChecked(),
            "lyrics_autofetch": self.lyrics_auto.isChecked(),
            "artist_info_autofetch": self.artist_auto.isChecked(),
            "covers_autofetch": self.covers_auto.isChecked(),
            "lastfm_enabled": self.lf_enabled.isChecked(),
            "lastfm_api_key": self.lf_key.text().strip(),
            "lastfm_secret": self.lf_secret.text().strip(),
            "lastfm_user": self.lf_user.text().strip(),
            "lastfm_session": self.lf_session.text().strip(),
            "listenbrainz_enabled": self.lb_enabled.isChecked(),
            "listenbrainz_token": self.lb_token.text().strip(),
        })
        self.shortcuts.cancel()
        manager().save(db, self.shortcuts.keys)
        for folder in old:
            if folder not in folders:
                self.scanner.remove_folder(folder)
        new_folders = [f for f in folders if f not in old]
        if watch_changed:
            if self.watch.isChecked():
                self.scanner.scan_all()
            else:
                self.scanner.refresh_watch([])
        elif new_folders:
            self.scanner.scan_paths(new_folders, True)
        if self.parent() is not None and hasattr(self.parent(), "apply_settings"):
            self.parent().apply_settings()

    def _ok(self) -> None:
        self.save()
        self.accept()
