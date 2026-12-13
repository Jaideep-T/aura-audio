"""AURA AUDIO entry point.

* single-instance lock (QLocalServer); files opened while the program is running are
  forwarded to the existing window (used by Explorer file associations)
* diagnostic log and hooks for uncaught exceptions: logger.py

The lock and the data folder %APPDATA%\\AuraPlay keep the name from before version 3.0,
when the program was called AuraPlay: the library stays where it is, and an old and a new
version never write to it at the same time.
"""
from __future__ import annotations

import getpass
import hashlib
import json
import logging
import os
import sys
import time

import logger
from brand import APP_ID, APP_NAME, VERSION

STARTED = time.perf_counter()
log = logging.getLogger(__name__)
LOCK_NAME = "AuraPlay"          # see above
_alive: list = []               # what must not be destroyed before the process ends


def server_name() -> str:
    try:
        user = getpass.getuser()
    except Exception:
        user = "user"
    return f"{LOCK_NAME}-{hashlib.md5(user.encode('utf-8')).hexdigest()[:10]}"


_instance_mutex = None


def claim_primary_instance() -> bool:
    """Atomically claim the single-instance lock (Windows named mutex).

    Returns False when another process already holds it, even if that process is
    still starting up and not yet listening for forwarded files."""
    global _instance_mutex
    if sys.platform != "win32":
        return True
    import ctypes
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.restype = ctypes.c_void_p
    _instance_mutex = kernel32.CreateMutexW(None, False, "Local\\" + server_name())
    return ctypes.get_last_error() != 183  # ERROR_ALREADY_EXISTS


def forward_to_running_instance(paths: list[str], wait_seconds: float) -> bool:
    """Send paths to the running instance, retrying while it finishes starting.  With
    nobody listening a single attempt (0 seconds) fails at once."""
    from PySide6.QtNetwork import QLocalSocket

    deadline = time.monotonic() + wait_seconds
    while True:
        sock = QLocalSocket()
        sock.connectToServer(server_name())
        if sock.waitForConnected(400):
            break
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.25)
    payload = json.dumps({"paths": paths}).encode("utf-8") + b"\n"
    sock.write(payload)
    sock.flush()
    sock.waitForBytesWritten(1500)
    # Stay connected until the primary acknowledges; disconnecting early can
    # discard unread pipe data while the primary is still busy starting up.
    acked = False
    deadline = time.monotonic() + 30.0
    while time.monotonic() < deadline:
        if sock.bytesAvailable() or sock.waitForReadyRead(500):
            acked = b"ok" in bytes(sock.readAll())
            break
        if sock.state() != QLocalSocket.ConnectedState:
            break
    if not acked:
        log.warning("Running instance did not acknowledge forwarded paths")
    sock.disconnectFromServer()
    return True


def main() -> int:
    args = sys.argv[1:]
    # Workers (waveforms, saving, tags) hand the interpreter over after 1 ms instead of 5,
    # so that they cannot delay a frame or the audio callback noticeably.
    sys.setswitchinterval(0.001)
    logger.start()
    logger.install_hooks()
    system = sys.getwindowsversion() if sys.platform == "win32" else None
    log.info("Starting %s %s (%s, Python %s)", APP_NAME, VERSION,
             f"Windows {10 if system.build < 22000 else 11} build {system.build}" if system else sys.platform,
             sys.version.split()[0])

    if sys.platform == "win32":
        try:
            import ctypes
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_ID)
        except Exception:
            pass

    from PySide6.QtCore import Qt, qVersion
    from PySide6.QtGui import QSurfaceFormat
    from PySide6.QtNetwork import QLocalServer
    from PySide6.QtWidgets import QApplication

    logger.watch_qt()
    paths = [os.path.abspath(a) if not a.startswith(("http://", "https://")) else a
             for a in args if not a.startswith("--")]

    QApplication.setHighDpiScaleFactorRoundingPolicy(Qt.HighDpiScaleFactorRoundingPolicy.PassThrough)
    # Only OpenGL surfaces use this.  The window itself is drawn by QPainter, where
    # every widget asks for anti-aliasing itself.
    surface = QSurfaceFormat.defaultFormat()
    surface.setSamples(4)
    QSurfaceFormat.setDefaultFormat(surface)
    app = QApplication(sys.argv)
    app.setApplicationName(APP_NAME)
    app.setOrganizationName(APP_NAME)
    app.setQuitOnLastWindowClosed(False)

    primary = claim_primary_instance()
    # A secondary instance waits up to 30 s for the primary to finish starting.  The primary
    # itself looks once (the mutex does not see another session of the same user): every
    # retry would delay the window.
    if forward_to_running_instance(paths, 0.0 if primary else 30.0):
        log.info("Forwarded %d path(s) to the running instance", len(paths))
        return 0

    # Listen before the heavy UI imports so simultaneous launches find us quickly;
    # paths that arrive before the window exists are queued.
    server = QLocalServer()
    server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)   # only this user may connect
    QLocalServer.removeServer(server_name())
    if not server.listen(server_name()):
        log.warning("Single-instance server failed: %s", server.errorString())
    window = None
    early_paths: list[str] = []

    def on_connection():
        while server.hasPendingConnections():
            conn = server.nextPendingConnection()
            buffer = bytearray()

            def ready(c=conn, buf=buffer):
                buf.extend(bytes(c.readAll()))
                if b"\n" not in buf:
                    return
                try:
                    data = json.loads(buf.split(b"\n", 1)[0].decode("utf-8"))
                except ValueError:
                    data = {}
                received = data.get("paths") if isinstance(data, dict) else None
                received = [p for p in received if isinstance(p, str)] if isinstance(received, list) else []
                log.info("Received %d forwarded path(s)", len(received))
                c.write(b"ok\n")
                c.flush()
                c.waitForBytesWritten(1000)
                if window is None:
                    early_paths.extend(received)
                    c.disconnectFromServer()
                    return
                window.show_window()
                if received:
                    window.open_paths(received, play=True)
                c.disconnectFromServer()

            conn.readyRead.connect(ready)
            conn.disconnected.connect(conn.deleteLater)
            if conn.bytesAvailable():
                # data that arrived while we were busy starting up: readyRead
                # will not fire again for bytes already buffered
                ready()

    server.newConnection.connect(on_connection)

    import styles
    from database import Database
    from icon_generator import app_icon
    from lyrics_and_meta import shutdown_workers
    from tagging import writes
    from ui_main import MainWindow

    db = Database()
    styles.apply_theme(app, db.get("theme"))
    app.setWindowIcon(app_icon())

    window = MainWindow(db)
    window.show()
    app.processEvents()
    screens = ", ".join(f"{s.size().width()}x{s.size().height()} at {s.devicePixelRatio() * 100:.0f} %"
                        for s in app.screens())
    log.info("Window shown after %.0f ms; Qt %s, %s, %d tracks in the library",
             (time.perf_counter() - STARTED) * 1000, qVersion(), screens, db.track_count())
    pending = paths + early_paths
    if pending:
        window.open_paths(pending, play=bool(paths))

    code = app.exec()           # the windows are gone and everything is saved when it returns
    _alive.extend((app, window, server, db))
    server.close()
    shutdown_workers()
    db.close()
    if not writes.finish(10.0):         # returns at once unless a music file is being written
        log.warning("A music file was still being written")
    log.info("Exited with code %s", code)
    return code


if __name__ == "__main__":
    exit_code = main()
    logger.stop()
    # Everything is saved and closed.  This ends the process at once, whatever the worker
    # threads are waiting for, and without taking the hidden windows apart first.
    for stream in (sys.stdout, sys.stderr):
        if stream is not None:
            stream.flush()
    os._exit(exit_code)
