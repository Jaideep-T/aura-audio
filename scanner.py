"""Background library scanner and folder watcher.

ScanThread (a QThread) walks folders, reads tags in a thread pool and writes
batches to SQLite.  LibraryScanner queues scan jobs, keeps a
QFileSystemWatcher on every library directory and rescans changed
directories after a short debounce.
"""
from __future__ import annotations

import logging
import os
import queue
import threading
from typing import Iterator

from PySide6.QtCore import QFileSystemWatcher, QObject, QThread, QTimer, Signal

from database import Database
from tagging import is_audio_file, read_file

log = logging.getLogger(__name__)
MAX_WATCHED_DIRS = 8000
MAX_WATCHED_FILES = 60000


def is_under(path: str, folder: str) -> bool:
    """True when *path* is *folder* or lies inside it (case-insensitive on Windows)."""
    path, folder = os.path.normcase(os.path.normpath(path)), os.path.normcase(os.path.normpath(folder))
    return path == folder or path.startswith(os.path.join(folder, ""))


class ScanThread(QThread):
    progress = Signal(int, int, str)        # done, total, current path
    directoriesFound = Signal(list, list)   # directories, audio files
    finishedScan = Signal(int, int)         # updated, removed

    def __init__(self, db: Database, roots: list[str], recursive: bool = True, parent=None):
        super().__init__(parent)
        self.db = db
        self.roots = [os.path.normpath(r) for r in roots if r]
        self.recursive = recursive
        self.cancel_flag = threading.Event()
        self._unreadable: list[str] = []    # folders we could not look into

    def abort(self) -> None:
        self.cancel_flag.set()

    @property
    def _abort(self) -> bool:
        return self.cancel_flag.is_set()

    def _read(self, path: str) -> dict | None:
        try:
            return read_file(path)
        except Exception as exc:
            log.warning("Skipped %s: %s: %s", path, type(exc).__name__, exc)
            return None

    def _rows(self, paths: list[str]) -> Iterator[dict | None]:
        """Read the tags of *paths* in a few threads, in any order.  The threads are
        daemons and stop after the file they are at: neither they nor this loop keep a
        program that is being closed waiting."""
        jobs, rows = queue.SimpleQueue(), queue.SimpleQueue()
        for path in paths:
            jobs.put(path)

        def work() -> None:
            while not self.cancel_flag.is_set():
                try:
                    path = jobs.get_nowait()
                except queue.Empty:
                    return
                rows.put(self._read(path))

        for n in range(min(len(paths), max(2, min(8, os.cpu_count() or 4)))):
            threading.Thread(target=work, name=f"Aura-scan_{n}", daemon=True).start()
        for _ in paths:
            while True:
                if self.cancel_flag.is_set():
                    return
                try:
                    row = rows.get(timeout=0.01)
                    break
                except queue.Empty:
                    continue
            yield row

    def _walk_error(self, exc: OSError) -> None:
        log.warning("Cannot open folder %s: %s", exc.filename, exc)
        if exc.filename:
            self._unreadable.append(os.path.normpath(exc.filename))

    def _walk(self, root: str) -> tuple[dict[str, int], list[str]]:
        files: dict[str, int] = {}
        dirs: list[str] = []
        if not os.path.isdir(root):
            # Unplugged drive or offline share: this says nothing about the
            # files, so their library entries (ratings, play counts) must stay.
            log.warning("Library folder is not available, skipped: %s", root)
            self._unreadable.append(root)
            return files, dirs
        if self.recursive:
            for current, subdirs, names in os.walk(root, onerror=self._walk_error):
                if self._abort:
                    break
                subdirs[:] = [d for d in subdirs if not d.startswith(".")]
                dirs.append(os.path.normpath(current))
                for name in names:
                    if self._abort:
                        break
                    if is_audio_file(name):
                        full = os.path.normpath(os.path.join(current, name))
                        try:
                            files[full] = int(os.path.getmtime(full))
                        except OSError:
                            continue
        else:
            dirs.append(root)
            try:
                with os.scandir(root) as it:
                    for entry in it:
                        try:
                            if entry.is_file() and is_audio_file(entry.name):
                                files[os.path.normpath(entry.path)] = int(entry.stat().st_mtime)
                        except OSError:
                            continue
            except OSError as exc:
                self._walk_error(exc)
        return files, dirs

    def run(self) -> None:
        updated = removed = 0
        try:
            updated, removed = self._scan()
        except Exception:
            if not self._abort:     # at shutdown the database may already be closed
                log.exception("Library scan failed")
        finally:
            # always: the progress bar waits for this signal
            self.finishedScan.emit(updated, removed)

    def _scan(self) -> tuple[int, int]:
        found: dict[str, int] = {}
        known: dict[str, int] = {}
        all_dirs: list[str] = []
        for root in self.roots:
            files, dirs = self._walk(root)
            found.update(files)
            all_dirs.extend(dirs)
            known.update(self.db.mtimes_under(root) if self.recursive else self.db.paths_in_dir(root))
        if self._abort:
            return 0, 0
        self.directoriesFound.emit(all_dirs, list(found.keys()))
        to_read = [p for p, mt in found.items() if known.get(p) != mt]
        total = len(to_read)
        batch: list[dict] = []
        done = 0
        for row in self._rows(to_read):
            done += 1
            if row is not None:
                batch.append(row)
            if len(batch) >= 200:
                self._flush(batch)
                batch = []
            if done % 25 == 0 or done == total:
                self.progress.emit(done, total, row["path"] if row else "")
        self._flush(batch)          # what has been read is kept, also after an abort
        if self._abort:
            return done, 0
        missing = [p for p in known if p not in found
                   and not any(is_under(p, d) for d in self._unreadable) and not os.path.exists(p)]
        self.db.remove_paths(missing)
        return total, len(missing)

    def _flush(self, batch: list[dict]) -> None:
        if not batch:
            return
        self.db.upsert_tracks(batch)
        rated = [(r["_rating_tag"], r["path"]) for r in batch if r.get("_rating_tag")]
        if rated:
            self.db.apply_tag_ratings(rated)


class LibraryScanner(QObject):
    progress = Signal(int, int, str)
    scanStarted = Signal()
    libraryChanged = Signal()
    scanFinished = Signal(int, int)

    def __init__(self, db: Database, parent=None):
        super().__init__(parent)
        self.db = db
        self._thread: ScanThread | None = None
        self._jobs: list[tuple[list[str], bool]] = []
        self._stopped = False
        self.watcher = QFileSystemWatcher(self)
        self.watcher.directoryChanged.connect(self._on_dir_changed)
        # Windows directory notifications do not fire for in-place content
        # writes, so the audio files themselves are watched as well.
        self.watcher.fileChanged.connect(lambda p: self._on_dir_changed(os.path.dirname(p)))
        self._changed_dirs: set[str] = set()
        self._debounce = QTimer(self)
        self._debounce.setSingleShot(True)
        self._debounce.setInterval(2500)
        self._debounce.timeout.connect(self._scan_changed)

    @property
    def busy(self) -> bool:
        return self._thread is not None

    def folders(self) -> list[str]:
        return list(self.db.get("library_folders") or [])

    def scan_all(self) -> None:
        folders = self.folders()
        if folders:
            self._enqueue(folders, True)
        else:
            self.refresh_watch([])

    def scan_paths(self, dirs: list[str], recursive: bool = True) -> None:
        self._enqueue(dirs, recursive)

    def remove_folder(self, folder: str) -> None:
        """Forget a folder's tracks, except those another library folder still covers."""
        folder = os.path.normpath(folder)
        keep = [f for f in self.folders() if os.path.normcase(os.path.normpath(f)) != os.path.normcase(folder)]

        def orphan(path: str) -> bool:
            return not any(is_under(path, k) for k in keep)

        self.db.remove_paths([p for p in self.db.mtimes_under(folder) if orphan(p)])
        drop = [d for d in self.watcher.directories() + self.watcher.files() if is_under(d, folder) and orphan(d)]
        if drop:
            self.watcher.removePaths(drop)
        self.libraryChanged.emit()

    def stop(self) -> None:
        """Final stop at shutdown; later scan requests are ignored."""
        self._stopped = True
        self._jobs.clear()
        self._debounce.stop()
        if self._thread is not None:
            self._thread.abort()
            if not self._thread.wait(100):      # a drive that does not answer: do not wait for it
                log.info("Library scan still waits for a drive")

    def _enqueue(self, roots: list[str], recursive: bool) -> None:
        if self._stopped or not roots or (roots, recursive) in self._jobs:
            return
        self._jobs.append((list(roots), recursive))
        self._next_job()

    def _next_job(self) -> None:
        if self._stopped or self._thread is not None or not self._jobs:
            return
        roots, recursive = self._jobs.pop(0)
        thread = ScanThread(self.db, roots, recursive, self)
        thread.progress.connect(self.progress)
        thread.directoriesFound.connect(self._add_watch_dirs)
        thread.finishedScan.connect(self._on_finished)
        thread.finished.connect(self._on_thread_done)
        self._thread = thread
        self.scanStarted.emit()
        thread.start()

    def _on_finished(self, updated: int, removed: int) -> None:
        self.scanFinished.emit(updated, removed)
        if updated or removed:
            self.libraryChanged.emit()

    def _on_thread_done(self) -> None:
        if self._thread is not None:
            self._thread.deleteLater()
        self._thread = None
        self._next_job()

    # ----------------------------------------------------------------- watcher
    def refresh_watch(self, dirs: list[str] | None) -> None:
        current = self.watcher.directories() + self.watcher.files()
        if current:
            self.watcher.removePaths(current)
        if not self.db.get("watch_folders"):
            return
        if dirs is None:
            dirs = self.folders()
        self._add_watch_dirs(dirs, [])

    def _add_watch_dirs(self, dirs: list[str], files: list[str]) -> None:
        if not self.db.get("watch_folders"):
            return
        existing = {os.path.normpath(d) for d in self.watcher.directories()}
        room = MAX_WATCHED_DIRS - len(existing)
        new = [d for d in dirs if d not in existing and os.path.isdir(d)][:max(0, room)]
        if new:
            self.watcher.addPaths(new)
        watched_files = {os.path.normpath(f) for f in self.watcher.files()}
        room = MAX_WATCHED_FILES - len(watched_files)
        new_files = [f for f in files if f not in watched_files][:max(0, room)]
        if new_files:
            self.watcher.addPaths(new_files)

    def _on_dir_changed(self, path: str) -> None:
        if self._stopped:
            return
        self._changed_dirs.add(os.path.normpath(path))
        self._debounce.start()

    def _scan_changed(self) -> None:
        dirs = sorted(self._changed_dirs)
        self._changed_dirs.clear()
        existing = [d for d in dirs if os.path.isdir(d)]
        # A folder that vanished together with its library root was unplugged,
        # not deleted: keep its tracks.
        roots = self.folders()
        gone = [d for d in dirs if not os.path.isdir(d)
                and not any(is_under(d, r) and not os.path.isdir(r) for r in roots)]
        for d in gone:
            self.db.remove_paths(list(self.db.mtimes_under(d).keys()))
        if gone:
            self.libraryChanged.emit()
        if existing:
            self._enqueue(existing, True)
