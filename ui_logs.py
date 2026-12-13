"""Help > View Logs: the diagnostic log, filtered and kept up to date."""
from __future__ import annotations

import os
import re

from PySide6.QtCore import QTimer, QUrl
from PySide6.QtGui import QColor, QDesktopServices, QGuiApplication, QTextCharFormat, QTextCursor
from PySide6.QtWidgets import QDialog, QHBoxLayout, QLabel, QPlainTextEdit, QPushButton, QVBoxLayout

import logger
import styles
from ui_widgets import Segmented

REFRESH_MS = 1000
READ_BYTES = 600_000            # what is shown of the end of the log; the folder has all of it
START = re.compile(r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d+ (DEBUG|INFO|WARNING|ERROR|CRITICAL) ")
LEVELS = {"all": {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}, "warnings": {"WARNING", "ERROR", "CRITICAL"},
          "errors": {"ERROR", "CRITICAL"}}


def records(text: str) -> list[tuple[str, str]]:
    """(level, text) of every entry.  Lines without a date, such as those of a traceback,
    belong to the entry above them."""
    out: list[tuple[str, str]] = []
    for line in text.splitlines():
        start = START.match(line)
        if start:
            out.append((start.group(1), line))
        elif out:
            out[-1] = (out[-1][0], out[-1][1] + "\n" + line)
    return out


class LogReader:
    """Reads the end of the log once and after that only what is new."""

    def __init__(self, path: str):
        self.path = path
        self._at = 0
        self._rest = b""

    def start(self) -> str:
        """The last READ_BYTES, also from the file before if this one has just been begun."""
        self._at, self._rest = 0, b""
        data = self._read()
        if len(data) < READ_BYTES:
            data = self._tail(self.path + ".1", READ_BYTES - len(data)) + data
        return data.decode("utf-8", "replace")

    def more(self) -> str | None:
        """New lines; None if the file has been replaced and start() has to be called."""
        try:
            if os.path.getsize(self.path) < self._at:
                return None
        except OSError:
            return ""
        return self._read().decode("utf-8", "replace")

    @staticmethod
    def _tail(path: str, size: int) -> bytes:
        try:
            with open(path, "rb") as f:
                f.seek(max(0, os.path.getsize(path) - size))
                return f.read()
        except OSError:
            return b""

    def _read(self) -> bytes:
        try:
            with open(self.path, "rb") as f:
                end = f.seek(0, os.SEEK_END)
                f.seek(max(self._at, end - READ_BYTES))
                data = self._rest + f.read()
                self._at = f.tell()
        except OSError:
            return b""
        cut = data.rfind(b"\n") + 1             # a line that is still being written waits for its end
        data, self._rest = data[:cut], data[cut:]
        return data


class LogDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Diagnostic Logs")
        self.resize(940, 620)
        root = QVBoxLayout(self)
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(10)

        top = QHBoxLayout()
        self.filter = Segmented([("all", "list", "All"), ("warnings", "bars", "Warnings & Errors"),
                                 ("errors", "close", "Errors Only")])
        self.filter.setFixedSize(480, 30)           # three equal parts, the longest text fits
        self.count = QLabel("")
        self.count.setObjectName("Dim")
        top.addWidget(self.filter)
        top.addStretch(1)
        top.addWidget(self.count)
        root.addLayout(top)

        self.view = QPlainTextEdit()
        self.view.setReadOnly(True)
        self.view.setLineWrapMode(QPlainTextEdit.NoWrap)
        self.view.setObjectName("Log")
        self.view.setAccessibleName("Log entries")
        self.view.setPlaceholderText("Nothing to show: the log has no entries of this kind.")
        root.addWidget(self.view, 1)

        bottom = QHBoxLayout()
        folder, self.copy = QPushButton("Open Log Folder"), QPushButton("Copy to Clipboard")
        folder.clicked.connect(lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(logger.log_dir())))
        self.copy.clicked.connect(self._copy)
        close = QPushButton("Close")
        close.setDefault(True)
        close.clicked.connect(self.reject)
        bottom.addWidget(folder)
        bottom.addWidget(self.copy)
        bottom.addStretch(1)
        bottom.addWidget(close)
        root.addLayout(bottom)

        self.reader = LogReader(logger.log_file())
        self.entries = records(self.reader.start())
        self.filter.set_current("all")
        self.filter.changed.connect(lambda _key: self._fill())
        styles.accents().themeChanged.connect(self._fill)
        self._timer = QTimer(self)
        self._timer.setInterval(REFRESH_MS)
        self._timer.timeout.connect(self.refresh)
        self._timer.start()
        self._fill()

    # --- content
    def _wanted(self) -> list[tuple[str, str]]:
        levels = LEVELS[self.filter.current()]
        return [entry for entry in self.entries if entry[0] in levels]

    def _fill(self) -> None:
        self.view.clear()
        self._append(self._wanted())
        bar = self.view.verticalScrollBar()
        bar.setValue(bar.maximum())
        self.view.horizontalScrollBar().setValue(0)

    def _append(self, entries: list[tuple[str, str]]) -> None:
        c = styles.current()
        colors = {"WARNING": "#f5b301" if c["dark"] else "#8a5a00", "ERROR": "#ff6b6b" if c["dark"] else "#b3261e"}
        colors["CRITICAL"] = colors["ERROR"]
        cursor = QTextCursor(self.view.document())
        cursor.movePosition(QTextCursor.End)
        cursor.beginEditBlock()
        empty = self.view.document().isEmpty()
        run: list[str] = []
        before = None

        def flush() -> None:
            look = QTextCharFormat()
            look.setForeground(QColor(colors.get(before, c["text"] if before != "DEBUG" else c["dim"])))
            cursor.insertText("\n".join(run), look)

        for level, text in entries:             # neighbours in the same colour go in together
            if level != before and run:
                flush()
                cursor.insertText("\n")
                run = []
            elif not run and not empty:
                cursor.insertText("\n")
            before, empty = level, False
            run.append(text)
        if run:
            flush()
        cursor.endEditBlock()
        self.count.setText(f"{len(self._wanted()):,} of {len(self.entries):,} entries")

    def refresh(self) -> None:
        """Add what has been logged since the last time.  The view follows only if it is at the end."""
        text = self.reader.more()
        if text is None:
            self.entries = records(self.reader.start())
            self._fill()
            return
        new = records(text)
        if not new:
            return
        self.entries += new
        bar = self.view.verticalScrollBar()
        at_end = bar.value() >= bar.maximum() - 1
        levels = LEVELS[self.filter.current()]
        self._append([entry for entry in new if entry[0] in levels])
        if at_end:
            bar.setValue(bar.maximum())

    def _copy(self) -> None:
        QGuiApplication.clipboard().setText("\n".join(text for _level, text in self._wanted()))
        self.copy.setText("Copied")
        QTimer.singleShot(1500, self, lambda: self.copy.setText("Copy to Clipboard"))

    def done(self, result: int) -> None:
        self._timer.stop()
        super().done(result)
