"""SQLite persistence layer.

Holds the music library (tracks, play counts, ratings), regular playlists,
smart playlists, settings, EQ presets, radio stations, listening history,
cached waveforms and the offline scrobble queue.

Concurrency: one connection is shared by the UI thread, the scanner thread and
the worker pool, and every access goes through one re-entrant lock.  Writes use
the _write() context manager, which commits on success and rolls back on error,
so a failed statement can never leave a transaction (and the database) locked.
"""
from __future__ import annotations

import itertools
import json
import logging
import os
import sqlite3
import threading
import time
from contextlib import contextmanager
from typing import Any, Iterable

log = logging.getLogger(__name__)

TRACK_FIELDS = [
    "path", "title", "artist", "album", "albumartist", "track", "disc", "year",
    "genre", "duration", "format", "bitrate", "samplerate", "bitdepth",
    "channels", "filesize", "mtime", "rg_track_gain", "rg_album_gain",
    "rg_track_peak", "rg_album_peak", "has_cover",
]

SCHEMA = """
CREATE TABLE IF NOT EXISTS tracks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    path TEXT NOT NULL UNIQUE,
    title TEXT DEFAULT '', artist TEXT DEFAULT '', album TEXT DEFAULT '',
    albumartist TEXT DEFAULT '', track INTEGER DEFAULT 0, disc INTEGER DEFAULT 0,
    year INTEGER DEFAULT 0, genre TEXT DEFAULT '', duration REAL DEFAULT 0,
    format TEXT DEFAULT '', bitrate INTEGER DEFAULT 0, samplerate INTEGER DEFAULT 0,
    bitdepth INTEGER DEFAULT 0, channels INTEGER DEFAULT 0, filesize INTEGER DEFAULT 0,
    mtime INTEGER DEFAULT 0,
    rg_track_gain REAL, rg_album_gain REAL, rg_track_peak REAL, rg_album_peak REAL,
    has_cover INTEGER DEFAULT 0,
    added_at INTEGER DEFAULT 0, playcount INTEGER DEFAULT 0, rating INTEGER DEFAULT 0,
    lastplayed INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_tracks_artist_album ON tracks(artist, album);
CREATE INDEX IF NOT EXISTS idx_tracks_album ON tracks(album);
DROP INDEX IF EXISTS idx_tracks_artist;
CREATE TABLE IF NOT EXISTS playlists (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    created INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS playlist_items (
    playlist_id INTEGER NOT NULL REFERENCES playlists(id) ON DELETE CASCADE,
    position INTEGER NOT NULL,
    path TEXT NOT NULL,
    meta TEXT DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_pli ON playlist_items(playlist_id, position);
CREATE TABLE IF NOT EXISTS smart_playlists (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    definition TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT
);
CREATE TABLE IF NOT EXISTS eq_presets (
    name TEXT PRIMARY KEY,
    preamp REAL DEFAULT 0,
    gains TEXT NOT NULL,
    effects TEXT DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS radio_stations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    url TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS scrobble_queue (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    service TEXT NOT NULL,
    payload TEXT NOT NULL,
    created INTEGER DEFAULT 0,
    attempts INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS play_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    path TEXT NOT NULL, title TEXT DEFAULT '', artist TEXT DEFAULT '', album TEXT DEFAULT '',
    albumartist TEXT DEFAULT '', genre TEXT DEFAULT '', format TEXT DEFAULT '',
    started_at INTEGER NOT NULL, seconds REAL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_history_started ON play_history(started_at);
CREATE TABLE IF NOT EXISTS waveforms (
    path TEXT PRIMARY KEY,
    mtime INTEGER DEFAULT 0,
    peaks BLOB NOT NULL
);
"""

DEFAULT_SETTINGS: dict[str, Any] = {
    "theme": "obsidian",
    "adaptive_accent": True,
    "visualizer": "bars",
    "mini_pinned": True,
    "mini_pos": [],
    "library_folders": [],
    "watch_folders": True,
    "grouping": "artist_album",
    "volume": 70,
    "muted": False,
    "shuffle": False,
    "repeat": 0,
    "crossfade": 0.0,
    "fade_ms": 300,
    "replaygain_mode": "track",
    "replaygain_preamp": 0.0,
    "replaygain_noclip": True,
    "output_device": "",        # audio_devices.Output.label; "" follows Windows
    "output_endpoint": "",      # and its id
    "eq_enabled": False,
    "dsp": {},                  # dsp.DspSettings.stored()
    "eq_preamp": 0.0,           # only read: what a version before 3.0 left behind
    "eq_gains": [],
    "eq_preset": "Flat",
    "studio_open": False,
    "library_view": "list",
    "covers_autofetch": True,
    "minimize_to_tray": True,
    "track_notifications": "off",       # "off", "tray" (window hidden or minimized) or "always"
    "lyrics_autofetch": True,
    "artist_info_autofetch": True,
    "lastfm_enabled": False,
    "lastfm_api_key": "",
    "lastfm_secret": "",
    "lastfm_user": "",
    "lastfm_session": "",
    "listenbrainz_enabled": False,
    "listenbrainz_token": "",
    "subsonic_url": "",
    "subsonic_user": "",
    "subsonic_password": "",
    "hidden_columns": ["albumartist", "samplerate", "path"],
    "column_widths": {},
    "open_tabs": [],
    "current_tab": 0,
    "window_geometry": "",
    "window_state": "",
    "splitter_state": "",
    "media_keys": True,
    "custom_shortcuts": {},     # shortcuts.py: {action id: [keys]}, only what differs from the defaults
}

# Smart playlist field definitions: name -> (sql column, kind)
SMART_FIELDS: dict[str, tuple[str, str]] = {
    "Title": ("title", "text"),
    "Artist": ("artist", "text"),
    "Album": ("album", "text"),
    "Album Artist": ("albumartist", "text"),
    "Genre": ("genre", "text"),
    "Format": ("format", "text"),
    "File Path": ("path", "text"),
    "Year": ("year", "num"),
    "Rating": ("rating", "num"),
    "Play Count": ("playcount", "num"),
    "Bitrate (kbps)": ("bitrate", "num"),
    "Sample Rate (Hz)": ("samplerate", "num"),
    "Bit Depth": ("bitdepth", "num"),
    "Duration (s)": ("duration", "num"),
    "Date Added": ("added_at", "date"),
    "Last Played": ("lastplayed", "date"),
}
SMART_OPS: dict[str, list[str]] = {
    "text": ["contains", "does not contain", "equals", "not equals", "starts with"],
    "num": ["equals", "not equals", "greater than", "less than", "at least", "at most"],
    "date": ["in the last N days", "more than N days ago", "never"],
}
SMART_ORDERS: dict[str, str] = {
    "Random": "RANDOM()",
    "Artist": "artist COLLATE NOCASE, album COLLATE NOCASE, disc, track",
    "Album": "album COLLATE NOCASE, disc, track",
    "Title": "title COLLATE NOCASE",
    "Year (newest first)": "year DESC",
    "Rating (highest first)": "rating DESC, playcount DESC",
    "Play Count (most first)": "playcount DESC",
    "Date Added (newest first)": "added_at DESC",
    "Last Played (recent first)": "lastplayed DESC",
}


def app_data_dir() -> str:
    """The library, playlists and settings of the user.  The folder keeps the name from
    before the program was renamed to AURA AUDIO: another one would look like a new,
    empty installation."""
    base = os.environ.get("APPDATA") or os.path.expanduser("~")
    path = os.path.join(base, "AuraPlay")
    os.makedirs(path, exist_ok=True)
    return path


class Database:
    def __init__(self, path: str | None = None):
        self.path = path or os.path.join(app_data_dir(), "library.db")
        self.lock = threading.RLock()
        self.closed = False
        self._settings_cache: dict[str, Any] = {}
        self._save_orders = itertools.count(1)
        self._saved_order: dict[int, int] = {}      # playlist -> number of its newest save
        try:
            self.conn = self._connect()
        except sqlite3.OperationalError:
            raise       # locked / read-only / disk full: the file itself may be fine
        except sqlite3.DatabaseError as exc:
            # not a database any more: keep the file for recovery, start fresh
            backup = f"{self.path}.corrupt-{int(time.time())}"
            log.error("Library database is damaged (%s); moved to %s", exc, backup)
            os.replace(self.path, backup)
            for suffix in ("-wal", "-shm"):
                if os.path.exists(self.path + suffix):
                    os.remove(self.path + suffix)
            self.conn = self._connect()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, check_same_thread=False, timeout=30)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")   # safe with WAL, no fsync per commit
            conn.execute("PRAGMA cache_size=-16000")    # 16 MB: the library is read once, from memory after that
            conn.execute("PRAGMA foreign_keys=ON")
            conn.executescript(SCHEMA)
            if "effects" not in {r["name"] for r in conn.execute("PRAGMA table_info(eq_presets)")}:
                conn.execute("ALTER TABLE eq_presets ADD COLUMN effects TEXT DEFAULT '{}'")     # since 3.0
            conn.commit()
        except Exception:
            conn.close()
            raise
        return conn

    @contextmanager
    def _write(self):
        """Locked write transaction: commit on success, roll back on error."""
        with self.lock:
            try:
                yield self.conn
                self.conn.commit()
            except BaseException as exc:
                if not self.closed:
                    if isinstance(exc, sqlite3.OperationalError) or type(exc) is sqlite3.DatabaseError:
                        log.error("The database could not be written: %s", exc)     # locked, full or damaged
                    self.conn.rollback()
                raise

    def close(self) -> None:
        with self.lock:
            if self.closed:
                return
            self.conn.commit()
            self.conn.close()
            self.closed = True

    # ------------------------------------------------------------------ settings
    def get(self, key: str, default: Any = None) -> Any:
        with self.lock:
            if key in self._settings_cache:
                value = self._settings_cache[key]
                return json.loads(json.dumps(value)) if isinstance(value, (list, dict)) else value
            row = self.conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        if row is None:
            value = DEFAULT_SETTINGS.get(key, default) if default is None else default
            if isinstance(value, (list, dict)):
                value = json.loads(json.dumps(value))
            return value
        try:
            value = json.loads(row["value"])
        except (TypeError, ValueError):
            value = row["value"]
        with self.lock:
            self._settings_cache[key] = value
        return json.loads(json.dumps(value)) if isinstance(value, (list, dict)) else value

    def set(self, key: str, value: Any) -> None:
        self.set_many({key: value})

    def set_many(self, values: dict[str, Any]) -> None:
        """Store several settings in one transaction."""
        if not values:
            return
        encoded = {k: json.dumps(v) for k, v in values.items()}
        with self._write() as conn:
            conn.executemany(
                "INSERT INTO settings(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value", list(encoded.items()))
            for k, raw in encoded.items():
                self._settings_cache[k] = json.loads(raw)

    # -------------------------------------------------------------------- tracks
    def upsert_tracks(self, tracks: Iterable[dict]) -> None:
        now = int(time.time())
        cols = ", ".join(TRACK_FIELDS)
        marks = ", ".join("?" for _ in TRACK_FIELDS)
        updates = ", ".join(f"{c}=excluded.{c}" for c in TRACK_FIELDS if c != "path")
        sql = (
            f"INSERT INTO tracks({cols}, added_at) VALUES({marks}, ?) "
            f"ON CONFLICT(path) DO UPDATE SET {updates}"
        )
        rows = [tuple(t.get(c) for c in TRACK_FIELDS) + (now,) for t in tracks]
        if not rows:
            return
        try:
            with self._write() as conn:
                conn.executemany(sql, rows)
        except (UnicodeEncodeError, OverflowError, sqlite3.InterfaceError, sqlite3.ProgrammingError) as exc:
            if self.closed:
                raise
            # one unstorable tag or file name must not cost the whole batch
            log.warning("Batch insert failed (%s); storing tracks one by one", exc)
            for row in rows:
                try:
                    with self._write() as conn:
                        conn.execute(sql, row)
                except (UnicodeEncodeError, OverflowError, sqlite3.Error) as row_exc:
                    log.warning("Skipped track %r: %s", row[0], row_exc)

    def apply_tag_ratings(self, rated: Iterable[tuple[int, str]]) -> None:
        """Take over ratings found in file tags, without touching the user's own."""
        with self._write() as conn:
            conn.executemany("UPDATE tracks SET rating=? WHERE path=? AND rating=0", list(rated))

    def remove_paths(self, paths: Iterable[str]) -> None:
        paths = list(paths)
        if not paths:
            return
        with self._write() as conn:
            conn.executemany("DELETE FROM tracks WHERE path=?", [(p,) for p in paths])
            conn.executemany("DELETE FROM waveforms WHERE path=?", [(p,) for p in paths])

    def get_track(self, path: str) -> dict | None:
        with self.lock:
            row = self.conn.execute("SELECT * FROM tracks WHERE path=?", (path,)).fetchone()
        return dict(row) if row else None

    def get_tracks(self, paths: Iterable[str]) -> dict[str, dict]:
        result: dict[str, dict] = {}
        paths = list(paths)
        with self.lock:
            for i in range(0, len(paths), 500):
                chunk = paths[i:i + 500]
                q = "SELECT * FROM tracks WHERE path IN (%s)" % ",".join("?" * len(chunk))
                for row in self.conn.execute(q, chunk):
                    result[row["path"]] = dict(row)
        return result

    def all_tracks(self) -> list[dict]:
        with self.lock:
            rows = self.conn.execute(
                "SELECT * FROM tracks ORDER BY albumartist COLLATE NOCASE, artist COLLATE NOCASE, "
                "year, album COLLATE NOCASE, disc, track, path"
            ).fetchall()
        return [dict(r) for r in rows]

    def track_count(self) -> int:
        with self.lock:
            return self.conn.execute("SELECT COUNT(*) FROM tracks").fetchone()[0]

    def mtimes_under(self, root: str) -> dict[str, int]:
        prefix = os.path.join(os.path.normpath(root), "")
        with self.lock:
            rows = self.conn.execute(
                "SELECT path, mtime FROM tracks WHERE substr(path, 1, ?) = ?",
                (len(prefix), prefix),
            ).fetchall()
        return {r["path"]: r["mtime"] for r in rows}

    def paths_in_dir(self, directory: str) -> dict[str, int]:
        """Tracks located directly inside *directory* (non-recursive)."""
        directory = os.path.normpath(directory)
        result = {}
        for path, mtime in self.mtimes_under(directory).items():
            if os.path.dirname(path) == directory:
                result[path] = mtime
        return result

    def mark_played(self, path: str) -> None:
        with self._write() as conn:
            conn.execute(
                "UPDATE tracks SET playcount = playcount + 1, lastplayed=? WHERE path=?",
                (int(time.time()), path),
            )

    def set_rating(self, path: str, rating: int) -> None:
        with self._write() as conn:
            conn.execute("UPDATE tracks SET rating=? WHERE path=?", (int(rating), path))

    def albums(self) -> list[dict]:
        """One entry per (album artist, album) with a sample track path."""
        with self.lock:
            rows = self.conn.execute(
                "SELECT CASE WHEN albumartist != '' THEN albumartist ELSE artist END AS aa, "
                "album, MIN(path) AS sample, MAX(has_cover) AS has_cover, COUNT(*) AS n, "
                "MAX(year) AS year FROM tracks WHERE album != '' "
                "GROUP BY aa COLLATE NOCASE, album COLLATE NOCASE ORDER BY aa COLLATE NOCASE, album COLLATE NOCASE"
            ).fetchall()
        return [
            {"artist": r["aa"], "album": r["album"], "sample": r["sample"],
             "has_cover": bool(r["has_cover"]), "count": r["n"], "year": r["year"]}
            for r in rows
        ]

    def album_tracks(self, artist: str, album: str) -> list[str]:
        with self.lock:
            rows = self.conn.execute(
                "SELECT path FROM tracks WHERE album = ? COLLATE NOCASE AND "
                "(CASE WHEN albumartist != '' THEN albumartist ELSE artist END) = ? COLLATE NOCASE",
                (album, artist),
            ).fetchall()
        return [r["path"] for r in rows]

    def set_has_cover(self, paths: Iterable[str], value: bool) -> None:
        with self._write() as conn:
            conn.executemany(
                "UPDATE tracks SET has_cover=? WHERE path=?", [(int(value), p) for p in paths]
            )

    # ---------------------------------------------------------- listening history
    def add_history(self, track: dict, started_at: int, seconds: float) -> None:
        with self._write() as conn:
            conn.execute(
                "INSERT INTO play_history(path, title, artist, album, albumartist, genre, format, "
                "started_at, seconds) VALUES(?,?,?,?,?,?,?,?,?)",
                (track.get("path", ""), track.get("title") or "", track.get("artist") or "",
                 track.get("album") or "", track.get("albumartist") or "", track.get("genre") or "",
                 track.get("format") or "", int(started_at), float(seconds)))

    def insights(self, days: int = 30, top: int = 8) -> dict:
        """Everything the Insights page shows.  Called from a worker thread."""
        now = time.time()
        today = time.localtime(now)
        midnight = time.mktime((today.tm_year, today.tm_mon, today.tm_mday, 0, 0, 0, 0, 0, -1))
        lossless = ("FLAC", "ALAC", "WAV", "AIFF", "WavPack", "APE")
        with self.lock:
            q = self.conn.execute
            total = q("SELECT COALESCE(SUM(seconds), 0) s, COUNT(*) n, COUNT(DISTINCT path) d, "
                      "MIN(started_at) since FROM play_history").fetchone()
            week = q("SELECT COALESCE(SUM(seconds), 0) FROM play_history WHERE started_at >= ?",
                     (now - 7 * 86400,)).fetchone()[0]
            lib = q("SELECT COUNT(*) n, COALESCE(SUM(duration), 0) s FROM tracks").fetchone()
            formats = {r["format"] or "Unknown": r["n"] for r in
                       q("SELECT format, COUNT(*) n FROM tracks GROUP BY format ORDER BY n DESC")}
            artists = [dict(r) for r in q(
                "SELECT artist AS name, SUM(seconds) seconds, COUNT(*) plays FROM play_history "
                "WHERE artist != '' GROUP BY artist COLLATE NOCASE ORDER BY seconds DESC LIMIT ?", (top,))]
            albums = [dict(r) for r in q(
                "SELECT album AS name, CASE WHEN MAX(albumartist) != '' THEN MAX(albumartist) ELSE MAX(artist) END "
                "AS artist, SUM(seconds) seconds, COUNT(*) plays FROM play_history WHERE album != '' "
                "GROUP BY album COLLATE NOCASE, CASE WHEN albumartist != '' THEN albumartist ELSE artist END "
                "COLLATE NOCASE ORDER BY seconds DESC LIMIT ?", (top,))]
            tracks = [dict(r) for r in q(
                "SELECT path, title, artist, playcount FROM tracks WHERE playcount > 0 "
                "ORDER BY playcount DESC, lastplayed DESC LIMIT ?", (top + 2,))]
            recent = q("SELECT started_at, seconds FROM play_history WHERE started_at >= ?",
                       (midnight - (days - 1) * 86400 - 7200,)).fetchall()
        per_day: dict[tuple, float] = {}
        for r in recent:
            t = time.localtime(r["started_at"])
            key = (t.tm_year, t.tm_yday)
            per_day[key] = per_day.get(key, 0.0) + r["seconds"]
        series = []
        for back in range(days - 1, -1, -1):
            # noon avoids landing on the wrong date around daylight-saving changes
            t = time.localtime(midnight + 43200 - back * 86400)
            series.append((time.strftime("%d %b", t), per_day.get((t.tm_year, t.tm_yday), 0.0)))
        return {"seconds": total["s"], "plays": total["n"], "distinct": total["d"], "since": total["since"],
                "week_seconds": week, "tracks": lib["n"], "library_seconds": lib["s"], "formats": formats,
                "lossless": sum(n for f, n in formats.items() if f in lossless),
                "artists": artists, "albums": albums, "top_tracks": tracks, "days": series}

    # ----------------------------------------------------------------- waveforms
    def get_waveform(self, path: str, mtime: int) -> bytes | None:
        with self.lock:
            row = self.conn.execute("SELECT peaks FROM waveforms WHERE path=? AND mtime=?",
                                    (path, int(mtime))).fetchone()
        return bytes(row["peaks"]) if row else None

    def save_waveform(self, path: str, mtime: int, peaks: bytes) -> None:
        with self._write() as conn:
            conn.execute("INSERT OR REPLACE INTO waveforms(path, mtime, peaks) VALUES(?,?,?)",
                         (path, int(mtime), peaks))

    # ----------------------------------------------------------------- playlists
    def playlists(self) -> list[dict]:
        with self.lock:
            rows = self.conn.execute(
                "SELECT p.id, p.name, COUNT(i.path) AS n FROM playlists p "
                "LEFT JOIN playlist_items i ON i.playlist_id = p.id GROUP BY p.id ORDER BY p.name COLLATE NOCASE"
            ).fetchall()
        return [dict(r) for r in rows]

    def playlist_name(self, pid: int) -> str | None:
        with self.lock:
            row = self.conn.execute("SELECT name FROM playlists WHERE id=?", (pid,)).fetchone()
        return row["name"] if row else None

    def create_playlist(self, name: str) -> int:
        with self._write() as conn:
            cur = conn.execute(
                "INSERT INTO playlists(name, created) VALUES(?, ?)", (name, int(time.time()))
            )
            return int(cur.lastrowid)

    def rename_playlist(self, pid: int, name: str) -> None:
        with self._write() as conn:
            conn.execute("UPDATE playlists SET name=? WHERE id=?", (name, pid))

    def delete_playlist(self, pid: int) -> None:
        with self._write() as conn:
            conn.execute("DELETE FROM playlist_items WHERE playlist_id=?", (pid,))
            conn.execute("DELETE FROM playlists WHERE id=?", (pid,))

    def save_order(self) -> int:
        """Number for a save that a worker will do: take it together with the items."""
        return next(self._save_orders)

    def save_playlist_items(self, pid: int, items: list[dict], order: int | None = None) -> None:
        """Replace the tracks of a playlist, unless a newer save has been there already."""
        order = self.save_order() if order is None else order
        rows = []
        for pos, item in enumerate(items):
            meta = {k: v for k, v in item.items()
                    if not k.startswith("_") and isinstance(v, (str, int, float, type(None)))}
            rows.append((pid, pos, item["path"], json.dumps(meta)))
        with self._write() as conn:
            if order < self._saved_order.get(pid, 0):
                return
            if conn.execute("SELECT 1 FROM playlists WHERE id=?", (pid,)).fetchone() is None:
                return      # deleted meanwhile
            self._saved_order[pid] = order
            conn.execute("DELETE FROM playlist_items WHERE playlist_id=?", (pid,))
            conn.executemany(
                "INSERT INTO playlist_items(playlist_id, position, path, meta) VALUES(?,?,?,?)", rows
            )

    def load_playlist_items(self, pid: int) -> list[dict]:
        with self.lock:
            rows = self.conn.execute(
                "SELECT path, meta FROM playlist_items WHERE playlist_id=? ORDER BY position", (pid,)
            ).fetchall()
        library = self.get_tracks([r["path"] for r in rows])
        items = []
        for r in rows:
            track = library.get(r["path"])
            if track is None:
                try:
                    track = json.loads(r["meta"] or "{}")
                except ValueError:
                    track = {}
                track["path"] = r["path"]
            items.append(dict(track))
        return items

    # ----------------------------------------------------------- smart playlists
    def smart_playlists(self) -> list[dict]:
        with self.lock:
            rows = self.conn.execute(
                "SELECT id, name, definition FROM smart_playlists ORDER BY name COLLATE NOCASE"
            ).fetchall()
        out = []
        for r in rows:
            try:
                definition = json.loads(r["definition"])
            except ValueError:
                log.warning("Smart playlist %r has a damaged definition", r["name"])
                definition = {}
            out.append({"id": r["id"], "name": r["name"],
                        "definition": definition if isinstance(definition, dict) else {}})
        return out

    def save_smart_playlist(self, name: str, definition: dict, sid: int | None = None) -> int:
        with self._write() as conn:
            if sid is None:
                cur = conn.execute(
                    "INSERT INTO smart_playlists(name, definition) VALUES(?, ?)",
                    (name, json.dumps(definition)),
                )
                sid = int(cur.lastrowid)
            else:
                conn.execute(
                    "UPDATE smart_playlists SET name=?, definition=? WHERE id=?",
                    (name, json.dumps(definition), sid),
                )
        return sid

    def delete_smart_playlist(self, sid: int) -> None:
        with self._write() as conn:
            conn.execute("DELETE FROM smart_playlists WHERE id=?", (sid,))

    @staticmethod
    def build_smart_query(definition: dict) -> tuple[str, list]:
        clauses: list[str] = []
        params: list[Any] = []
        now = int(time.time())

        def like(text: str) -> str:
            return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")

        for rule in definition.get("rules", []):
            field = SMART_FIELDS.get(rule.get("field", ""))
            if not field:
                continue
            col, kind = field
            op = rule.get("op", "")
            value = str(rule.get("value", "")).strip()
            if kind == "text":
                if op == "contains":
                    clauses.append(f"{col} LIKE ? ESCAPE '\\'")
                    params.append(f"%{like(value)}%")
                elif op == "does not contain":
                    clauses.append(f"{col} NOT LIKE ? ESCAPE '\\'")
                    params.append(f"%{like(value)}%")
                elif op == "equals":
                    clauses.append(f"{col} = ? COLLATE NOCASE")
                    params.append(value)
                elif op == "not equals":
                    clauses.append(f"{col} != ? COLLATE NOCASE")
                    params.append(value)
                elif op == "starts with":
                    clauses.append(f"{col} LIKE ? ESCAPE '\\'")
                    params.append(f"{like(value)}%")
            elif kind == "num":
                try:
                    num = float(value)
                except ValueError:
                    continue
                sql_op = {"equals": "=", "not equals": "!=", "greater than": ">",
                          "less than": "<", "at least": ">=", "at most": "<="}.get(op)
                if sql_op:
                    clauses.append(f"{col} {sql_op} ?")
                    params.append(num)
            elif kind == "date":
                if op == "never":
                    clauses.append(f"({col} IS NULL OR {col} = 0)")
                    continue
                try:
                    cutoff = now - int(float(value) * 86400)
                    if abs(cutoff) > 2 ** 62:
                        continue
                except (ValueError, OverflowError):     # also "nan" and "inf"
                    continue
                if op == "in the last N days":
                    clauses.append(f"{col} >= ?")
                else:
                    clauses.append(f"({col} > 0 AND {col} < ?)")
                params.append(cutoff)
        joiner = " AND " if definition.get("match", "all") == "all" else " OR "
        sql = "SELECT * FROM tracks"
        if clauses:
            sql += " WHERE " + joiner.join(f"({c})" for c in clauses)
        sql += " ORDER BY " + SMART_ORDERS.get(definition.get("order", "Artist"), SMART_ORDERS["Artist"])
        limit = int(definition.get("limit", 0) or 0)
        if limit > 0:
            sql += f" LIMIT {limit}"
        return sql, params

    def evaluate_smart(self, definition: dict) -> list[dict]:
        sql, params = self.build_smart_query(definition)
        with self.lock:
            rows = self.conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    # --------------------------------------------------------------- eq presets
    def eq_presets(self) -> dict[str, dict]:
        """name -> values for dsp.DspSettings.make()."""
        with self.lock:
            rows = self.conn.execute("SELECT name, preamp, gains, effects FROM eq_presets").fetchall()
        out = {}
        for r in rows:
            try:
                out[r["name"]] = {**json.loads(r["effects"] or "{}"), "preamp": r["preamp"],
                                  "gains": json.loads(r["gains"])}
            except (TypeError, ValueError):
                log.warning("Equalizer preset %r is damaged", r["name"])
        return out

    def save_eq_preset(self, name: str, values: dict) -> None:
        """*values*: preamp, gains and any further number of the DSP settings."""
        effects = {k: v for k, v in values.items() if k not in ("preamp", "gains")}
        with self._write() as conn:
            conn.execute(
                "INSERT INTO eq_presets(name, preamp, gains, effects) VALUES(?,?,?,?) ON CONFLICT(name) DO UPDATE "
                "SET preamp=excluded.preamp, gains=excluded.gains, effects=excluded.effects",
                (name, values.get("preamp", 0.0), json.dumps(list(values.get("gains", []))), json.dumps(effects)),
            )

    def delete_eq_preset(self, name: str) -> None:
        with self._write() as conn:
            conn.execute("DELETE FROM eq_presets WHERE name=?", (name,))

    # ------------------------------------------------------------- radio
    def radio_stations(self) -> list[dict]:
        with self.lock:
            rows = self.conn.execute("SELECT id, name, url FROM radio_stations ORDER BY name COLLATE NOCASE").fetchall()
        return [dict(r) for r in rows]

    def add_radio_station(self, name: str, url: str) -> int:
        with self._write() as conn:
            cur = conn.execute("INSERT INTO radio_stations(name, url) VALUES(?, ?)", (name, url))
            return int(cur.lastrowid)

    def delete_radio_station(self, rid: int) -> None:
        with self._write() as conn:
            conn.execute("DELETE FROM radio_stations WHERE id=?", (rid,))

    # ------------------------------------------------------------- scrobbles
    def queue_scrobble(self, service: str, payload: dict) -> None:
        with self._write() as conn:
            conn.execute(
                "INSERT INTO scrobble_queue(service, payload, created) VALUES(?,?,?)",
                (service, json.dumps(payload), int(time.time())),
            )

    def pending_scrobbles(self, service: str | None = None, limit: int = 50) -> list[dict]:
        with self.lock:
            if service:
                rows = self.conn.execute(
                    "SELECT * FROM scrobble_queue WHERE service=? ORDER BY id LIMIT ?", (service, limit)
                ).fetchall()
            else:
                rows = self.conn.execute(
                    "SELECT * FROM scrobble_queue ORDER BY id LIMIT ?", (limit,)
                ).fetchall()
        return [{"id": r["id"], "service": r["service"], "payload": json.loads(r["payload"]),
                 "attempts": r["attempts"]} for r in rows]

    def pending_scrobble_count(self) -> int:
        with self.lock:
            return self.conn.execute("SELECT COUNT(*) FROM scrobble_queue").fetchone()[0]

    def remove_scrobbles(self, ids: Iterable[int]) -> None:
        with self._write() as conn:
            conn.executemany("DELETE FROM scrobble_queue WHERE id=?", [(i,) for i in ids])

    def bump_scrobble_attempts(self, ids: Iterable[int]) -> None:
        with self._write() as conn:
            conn.executemany(
                "UPDATE scrobble_queue SET attempts = attempts + 1 WHERE id=?", [(i,) for i in ids]
            )
