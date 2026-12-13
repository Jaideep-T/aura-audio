"""Help > About: version, formats, audio engine and the most used keys."""
from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QDialog, QDialogButtonBox, QGridLayout, QHBoxLayout, QLabel, QVBoxLayout, QWidget

import icon_generator
from audio_engine import AudioEngine
from brand import APP_NAME, AUTHOR, VERSION
from shortcuts import BY_ID, manager
from ui_widgets import scroll_page

KEYS = ("play_pause", "next_track", "prev_track", "seek_forward", "seek_back", "volume_up", "volume_down", "mute",
        "palette", "stage", "mini", "equalizer", "search", "add_library_folder", "settings")
FORMATS = "MP3, FLAC, WAV, OGG, Opus, M4A (AAC and ALAC), AIFF, WavPack, APE, WMA; web radio and Subsonic"
LOGO = 88


class AboutDialog(QDialog):
    def __init__(self, engine: AudioEngine, parent=None):
        super().__init__(parent)
        self.setWindowTitle(f"About {APP_NAME}")
        self.resize(560, 620)
        root = QVBoxLayout(self)
        root.setContentsMargins(24, 22, 24, 16)
        root.setSpacing(14)

        head = QHBoxLayout()
        head.setSpacing(18)
        self.logo = QLabel()
        self.logo.setPixmap(icon_generator.logo(LOGO, self.devicePixelRatioF()))
        self.logo.setFixedSize(LOGO, LOGO)
        head.addWidget(self.logo)
        text = QVBoxLayout()
        text.setSpacing(3)
        name = QLabel(APP_NAME)
        name.setObjectName("HeroTitle")
        self.version = QLabel(f"Version {VERSION}")
        self.version.setObjectName("Dim")
        self.author = QLabel(f"Made by {AUTHOR}")
        self.author.setStyleSheet("font-size: 12.5pt; font-weight: 600;")
        text.addStretch(1)
        for label in (name, self.version, self.author):
            text.addWidget(label)
        text.addStretch(1)
        head.addLayout(text, 1)
        root.addLayout(head)

        page = QWidget()
        body = QVBoxLayout(page)
        body.setContentsMargins(0, 0, 8, 0)
        body.setSpacing(6)
        output = engine.output_name()
        facts = [("Formats", FORMATS),
                 ("Playback", "Gapless or up to 10 s crossfade, 32-bit float, ReplayGain, 11-band equalizer and DSP"),
                 ("Audio output", f"{output}, {engine.rate / 1000:g} kHz" if output else "None found"),
                 ("Built with", "Python, Qt 6 (PySide6), FFmpeg (PyAV), PortAudio (WASAPI), mutagen"),
                 ("Online sources", "LRCLIB, MusicBrainz, Cover Art Archive, Wikipedia")]
        self._section(body, "Audio engine", facts, 0)
        body.addSpacing(8)
        keys = [(BY_ID[a].name, manager().text(a)) for a in KEYS if manager().text(a)]
        self._section(body, "Keyboard shortcuts", keys, 2)
        hint = QLabel("All shortcuts can be changed in Settings > Keyboard Shortcuts.")
        hint.setObjectName("Dim")
        hint.setTextFormat(Qt.PlainText)
        hint.setWordWrap(True)
        body.addWidget(hint)
        body.addStretch(1)
        root.addWidget(scroll_page(page), 1)

        buttons = QDialogButtonBox(QDialogButtonBox.Close)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)

    @staticmethod
    def _section(body: QVBoxLayout, title: str, rows: list[tuple[str, str]], columns: int) -> None:
        """Pairs of texts below a heading, in two columns of pairs if *columns* is 2."""
        heading = QLabel(title)
        heading.setObjectName("SectionTitle")
        heading.setStyleSheet("padding-left: 0;")
        body.addWidget(heading)
        grid = QGridLayout()
        grid.setHorizontalSpacing(14)
        grid.setVerticalSpacing(7)
        half = (len(rows) + 1) // 2 if columns == 2 else len(rows)
        for i, (left, right) in enumerate(rows):
            row, side = i % half, i // half * 2
            what, value = QLabel(left), QLabel(right)
            (what if columns != 2 else value).setObjectName("Dim")
            for label in (what, value):
                label.setTextFormat(Qt.PlainText)
            value.setWordWrap(columns != 2)
            grid.addWidget(what, row, side, Qt.AlignTop)
            grid.addWidget(value, row, side + 1, Qt.AlignTop)
            grid.setColumnStretch(side + 1, 1)
        body.addLayout(grid)
