"""Diagnostic log: %LOCALAPPDATA%\\AuraAudio\\logs\\aura_audio.log, three older files behind it.

The program has no console, so everything that goes wrong has to end up here: uncaught
exceptions of every thread, Qt's own warnings and what the modules report.  INFO is for
things that happen once (start, scan, another audio output), never for frames or scrolling.

Nothing waits for the disk: a message goes into a queue, and one thread writes it.  stop()
empties the queue; main.py ends the process with os._exit(), so it has to call it.

Help > View Logs shows the file and has a button to copy it, for sending to somebody else.
Login tokens and keys in addresses are therefore masked before they are written.
"""
from __future__ import annotations

import logging
import os
import queue
import re
import sys
import threading
import traceback
from logging.handlers import QueueHandler, QueueListener, RotatingFileHandler

from brand import APP_NAME

MAX_BYTES, BACKUPS = 2_000_000, 3
SECRETS = re.compile(r"([?&](?:t|s|p|sk|u|api_key|api_sig|apikey|token|password|auth)=)[^&\s'\"<>)]+", re.IGNORECASE)
log = logging.getLogger("crash")

_listener: QueueListener | None = None
_handlers: list[logging.Handler] = []


def log_dir() -> str:
    return os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), "AuraAudio", "logs")


def log_file() -> str:
    return os.path.join(log_dir(), "aura_audio.log")


class _Formatter(logging.Formatter):
    def __init__(self):
        super().__init__("%(asctime)s %(levelname)s [%(threadName)s] %(name)s: %(message)s")

    def format(self, record: logging.LogRecord) -> str:
        return SECRETS.sub(r"\1***", super().format(record))


class _File(RotatingFileHandler):
    def doRollover(self) -> None:
        """Windows does not rename a file that a second instance has open for a moment.
        Then this one simply grows a little more."""
        try:
            super().doRollover()
        except OSError:
            if self.stream is None:
                self.stream = self._open()


def start() -> str:
    """Log from now on.  Returns the file, or "" if there is no place to write to; that is
    no reason not to play music."""
    global _listener
    path = log_file()
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        # backslashreplace: a file name with broken Unicode must not break logging
        _handlers.append(_File(path, maxBytes=MAX_BYTES, backupCount=BACKUPS, encoding="utf-8",
                               errors="backslashreplace"))
    except OSError:
        path = ""
    if sys.stderr is not None:
        console = logging.StreamHandler()
        console.setLevel(logging.WARNING)
        _handlers.append(console)
    for handler in _handlers:
        handler.setFormatter(_Formatter())
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    if _handlers:
        waiting: queue.SimpleQueue = queue.SimpleQueue()
        root.addHandler(QueueHandler(waiting))
        _listener = QueueListener(waiting, *_handlers, respect_handler_level=True)
        _listener.start()
    return path


def stop() -> None:
    """Write what is still waiting and close the file."""
    global _listener
    if _listener is not None:
        _listener.stop()
        _listener = None
    while _handlers:
        _handlers.pop().close()


# ------------------------------------------------------------------- hooks
def install_hooks() -> None:
    """Uncaught exceptions of the main thread and of all others end up in the log."""
    shown = 0

    def hook(exc_type, exc, tb) -> None:
        nonlocal shown
        if issubclass(exc_type, KeyboardInterrupt):
            sys.__excepthook__(exc_type, exc, tb)
            return
        text = "".join(traceback.format_exception(exc_type, exc, tb))
        log.error("Unhandled exception:\n%s", text.rstrip())
        if shown < 3 and threading.current_thread() is threading.main_thread():
            shown += 1
            _show_error(exc_type, exc, text)

    def thread_hook(args) -> None:
        if args.exc_type is SystemExit:
            return
        log.error("Unhandled exception in thread %s:\n%s", getattr(args.thread, "name", "?"), "".join(
            traceback.format_exception(args.exc_type, args.exc_value, args.exc_traceback)).rstrip())

    sys.excepthook = hook
    threading.excepthook = thread_hook


def _show_error(exc_type, exc, text: str) -> None:
    try:
        from PySide6.QtWidgets import QApplication, QMessageBox
        if QApplication.instance() is None:
            return
        box = QMessageBox(QMessageBox.Critical, APP_NAME, f"An unexpected error occurred:\n\n{exc_type.__name__}: {exc}\n\n"
                          f"Details were written to:\n{log_file()}")
        box.setDetailedText(text)
        box.exec()
    except Exception:
        log.exception("The error could not be shown")


_qt_count: dict[str, int] = {}


def _qt_message(kind, context, text: str) -> None:
    from PySide6.QtCore import QtMsgType
    level = {QtMsgType.QtDebugMsg: logging.DEBUG, QtMsgType.QtInfoMsg: logging.INFO,
             QtMsgType.QtWarningMsg: logging.WARNING, QtMsgType.QtCriticalMsg: logging.ERROR}.get(kind, logging.CRITICAL)
    if len(_qt_count) > 500:
        _qt_count.clear()
    count = _qt_count[text] = _qt_count.get(text, 0) + 1
    if count <= 3 or count in (10, 100, 1000, 10000):       # a warning per frame would fill the disk
        category = getattr(context, "category", None) or "default"
        logging.getLogger("qt" if category == "default" else category).log(
            level, "%s%s", text, f"  ({count} times)" if count > 3 else "")
    if kind == QtMsgType.QtFatalMsg:
        stop()              # Qt ends the process as soon as this returns


def watch_qt() -> None:
    from PySide6.QtCore import qInstallMessageHandler
    qInstallMessageHandler(_qt_message)
