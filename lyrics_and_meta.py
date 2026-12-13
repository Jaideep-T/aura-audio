"""Online metadata services and async helpers.

* LRCLIB synced/plain lyrics            (https://lrclib.net/api/get)
* MusicBrainz recording/release lookup  (https://musicbrainz.org/ws/2/)
* Cover Art Archive downloader          (https://coverartarchive.org/)
* Wikipedia artist summaries            (artist info panel)
* Last.fm + ListenBrainz scrobbler with an offline retry queue
* run_async(): run blocking work in a thread pool, deliver results on the
  Qt main thread.
"""
from __future__ import annotations

import hashlib
import logging
import os
import re
import threading
import time
import urllib.parse
from collections import deque
from functools import lru_cache
from typing import TYPE_CHECKING, Any, Callable

from PySide6.QtCore import QObject, Qt, QTimer, Signal, Slot

from database import Database
from lazyload import lazy

if TYPE_CHECKING:
    import requests
else:       # 0.1 s that the start of the program does not need to wait for
    requests = lazy("requests")

log = logging.getLogger(__name__)
USER_AGENT = "AuraAudio/3.0 ( https://example.invalid/aura-audio )"
TIMEOUT = 15


@lru_cache(maxsize=1)
def _new_session() -> "requests.Session":
    session = requests.Session()
    session.headers.update({"User-Agent": USER_AGENT, "Accept": "application/json"})
    return session


class _Session:
    """The shared session, made by the first request.  No new one starts during shutdown."""

    def get(self, *args, **kwargs):
        return self._call("get", *args, **kwargs)

    def post(self, *args, **kwargs):
        return self._call("post", *args, **kwargs)

    @staticmethod
    def _call(method: str, *args, **kwargs):
        if stopping.is_set():
            raise RuntimeError("The program is closing")
        return getattr(_new_session(), method)(*args, **kwargs)


_session = _Session()
stopping = threading.Event()        # set once at shutdown: work in progress should end


# ----------------------------------------------------------------- async glue
class _Bridge(QObject):
    deliver = Signal(object, object)

    def __init__(self):
        super().__init__()
        # a bound slot of this QObject, so Qt always runs it in the GUI thread
        self.deliver.connect(self._run, Qt.QueuedConnection)

    @Slot(object, object)
    def _run(self, callback, value) -> None:
        if callback is None:
            return
        try:
            callback(value)
        except RuntimeError as exc:
            if "already deleted" in str(exc):     # dialog closed before the answer came
                log.debug("Result for a closed window dropped: %s", exc)
            else:
                log.exception("Async callback failed")
        except Exception:
            log.exception("Async callback failed")


class _Pool:
    """A few daemon threads that work off one queue.  Daemons, unlike the threads of
    ThreadPoolExecutor: one that waits for a slow server cannot keep the program alive."""

    def __init__(self, size: int, name: str):
        self._size, self._name = size, name
        self._jobs: deque[Callable] = deque()
        self._ready = threading.Condition()         # also guards everything here
        self._threads = self._idle = 0

    def submit(self, job: Callable) -> None:
        with self._ready:
            if stopping.is_set():
                return
            self._jobs.append(job)
            self._ready.notify()
            if self._idle < len(self._jobs) and self._threads < self._size:
                self._threads += 1
                threading.Thread(target=self._work, name=f"{self._name}_{self._threads}", daemon=True).start()

    def _work(self) -> None:
        while True:
            with self._ready:
                while not self._jobs and not stopping.is_set():
                    self._idle += 1
                    self._ready.wait()
                    self._idle -= 1
                if stopping.is_set():
                    return
                job = self._jobs.popleft()
            job()           # never raises: see run_async()

    def stop(self) -> None:
        with self._ready:
            self._jobs.clear()
            self._ready.notify_all()


# Two pools: a hanging web request must never hold up covers or statistics.
_net_pool = _Pool(6, "Aura-net")
_local_pool = _Pool(4, "Aura-local")
_bridge: _Bridge | None = None


def run_async(fn: Callable, *args, on_done: Callable | None = None,
              on_error: Callable | None = None, local: bool = False, **kwargs) -> None:
    """Run fn(*args) in a worker thread; call on_done/on_error on the GUI thread.

    local=True is for disk / database work that never touches the network.
    Must be first called from the GUI thread (creates the bridge there)."""
    global _bridge
    if _bridge is None:
        _bridge = _Bridge()
    bridge = _bridge

    def task():
        try:
            result = fn(*args, **kwargs)
        except Exception as exc:
            if stopping.is_set():
                return
            log.warning("Background task %s failed: %s", getattr(fn, "__name__", fn), exc)
            callback, value = on_error, exc
        else:
            callback, value = on_done, result
        try:
            if not stopping.is_set():
                bridge.deliver.emit(callback, value)
        except RuntimeError:            # the window is gone already
            log.debug("Result dropped at shutdown")

    (_local_pool if local else _net_pool).submit(task)


def shutdown_workers() -> None:
    """Drop queued background work and tell running work to end.  Returns at once."""
    stopping.set()
    for pool in (_net_pool, _local_pool):
        pool.stop()


# --------------------------------------------------------------------- lyrics
_LRC_TS = re.compile(r"\[(\d{1,3}):(\d{1,2}(?:[.:]\d{1,3})?)\]")


def parse_lrc(text: str) -> list[tuple[float, str]]:
    """Parse LRC text into sorted (seconds, line).  Empty list if not synced."""
    entries: list[tuple[float, str]] = []
    offset = 0.0
    for raw in (text or "").splitlines():
        m = re.match(r"\[offset:\s*([-+]?\d+)\]", raw.strip(), re.IGNORECASE)
        if m:
            offset = int(m.group(1)) / 1000.0
            continue
        stamps = _LRC_TS.findall(raw)
        if not stamps:
            continue
        line = _LRC_TS.sub("", raw).strip()
        line = re.sub(r"<\d{1,3}:\d{1,2}(?:[.:]\d{1,3})?>", "", line).strip()
        for mins, secs in stamps:
            t = int(mins) * 60 + float(secs.replace(":", "."))
            entries.append((max(0.0, t - offset), line))
    entries.sort(key=lambda e: e[0])
    return entries


def lrc_sidecar(path: str) -> str:
    return os.path.splitext(path)[0] + ".lrc"


def read_sidecar_lyrics(path: str) -> str:
    sidecar = lrc_sidecar(path)
    if os.path.isfile(sidecar):
        try:
            with open(sidecar, "rb") as fh:
                raw = fh.read(2_000_000)
        except OSError as exc:
            log.info("Cannot read %s: %s", sidecar, exc)
            return ""
        utf16 = ("utf-16",) if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else ()
        for enc in utf16 + ("utf-8-sig", "cp1252", "latin-1"):
            try:
                return raw.decode(enc)
            except UnicodeDecodeError:
                continue
    return ""


def fetch_lrclib(artist: str, title: str, album: str = "", duration: float = 0) -> dict:
    """Return {'synced': str, 'plain': str, 'instrumental': bool} (may be empty)."""
    if not artist or not title:
        return {"synced": "", "plain": "", "instrumental": False}
    params = {"artist_name": artist, "track_name": title}
    if album:
        params["album_name"] = album
    if duration:
        params["duration"] = int(round(duration))
    data = None
    r = _session.get("https://lrclib.net/api/get", params=params, timeout=TIMEOUT)
    if r.status_code == 200:
        data = r.json()
    else:
        r = _session.get("https://lrclib.net/api/search",
                         params={"artist_name": artist, "track_name": title}, timeout=TIMEOUT)
        if r.status_code == 200:
            results = r.json() or []
            if duration:
                results.sort(key=lambda x: abs((x.get("duration") or 0) - duration))
            results.sort(key=lambda x: 0 if x.get("syncedLyrics") else 1)
            data = results[0] if results else None
    if not data:
        return {"synced": "", "plain": "", "instrumental": False}
    return {"synced": data.get("syncedLyrics") or "", "plain": data.get("plainLyrics") or "",
            "instrumental": bool(data.get("instrumental"))}


# ---------------------------------------------------------------- MusicBrainz
_mb_lock = threading.Lock()
_mb_last = 0.0


def _mb_get(endpoint: str, params: dict) -> dict:
    global _mb_last
    params = dict(params, fmt="json")
    with _mb_lock:
        for attempt in range(4):
            wait = 1.1 * (attempt + 1) - (time.monotonic() - _mb_last)
            if wait > 0:
                stopping.wait(wait)
            r = _session.get(f"https://musicbrainz.org/ws/2/{endpoint}", params=params, timeout=TIMEOUT)
            _mb_last = time.monotonic()
            if r.status_code != 503:
                break
    if r.status_code == 503:
        raise RuntimeError("MusicBrainz is busy (rate limited), try again shortly")
    r.raise_for_status()
    return r.json()


def _lucene(value: str) -> str:
    return '"' + re.sub(r'([+\-&|!(){}\[\]^"~*?:\\/])', r"\\\1", value) + '"'


def musicbrainz_search(artist: str = "", title: str = "", album: str = "", limit: int = 10) -> list[dict]:
    """Search recordings; return candidate tag sets sorted by score."""
    terms = []
    if title:
        terms.append(f"recording:{_lucene(title)}")
    if artist:
        terms.append(f"artist:{_lucene(artist)}")
    if album:
        terms.append(f"release:{_lucene(album)}")
    if not terms:
        return []
    data = _mb_get("recording", {"query": " AND ".join(terms), "limit": limit})
    out = []
    for rec in data.get("recordings", []):
        credit = rec.get("artist-credit") or []
        rec_artist = "".join((c.get("name", "") + c.get("joinphrase", "")) for c in credit)
        genre = ""
        tags = sorted(rec.get("tags") or [], key=lambda t: -int(t.get("count", 0)))
        if tags:
            genre = tags[0].get("name", "").title()
        releases = rec.get("releases") or [{}]

        def release_rank(rel):
            title_match = 0 if album and (rel.get("title") or "").lower() == album.lower() else 1
            group = rel.get("release-group") or {}
            studio = 0 if group.get("primary-type") == "Album" and not group.get("secondary-types") else 1
            official = 0 if rel.get("status", "Official") == "Official" else 1
            return (title_match, studio, official, rel.get("date") or "9999")

        releases = sorted(releases, key=release_rank)
        for rel in releases[:3]:
            rel_credit = rel.get("artist-credit") or credit
            album_artist = "".join((c.get("name", "") + c.get("joinphrase", "")) for c in rel_credit)
            track_no, disc_no = "", ""
            for medium in rel.get("media") or []:
                tracks = medium.get("track") or []
                if tracks:
                    track_no = str(tracks[0].get("number", ""))
                    disc_no = str(medium.get("position", ""))
                    break
            date = rel.get("date") or rec.get("first-release-date") or ""
            out.append({
                "_rank": release_rank(rel),
                "score": int(rec.get("score", 0)),
                "title": rec.get("title", ""),
                "artist": rec_artist,
                "album": rel.get("title", ""),
                "albumartist": album_artist,
                "year": date[:4],
                "track": re.sub(r"\D", "", track_no),
                "disc": disc_no,
                "genre": genre,
                "release_id": rel.get("id", ""),
                "recording_id": rec.get("id", ""),
                "length": (rec.get("length") or 0) / 1000.0,
            })
    out.sort(key=lambda c: (-c["score"], c.pop("_rank")))
    return out


def musicbrainz_releases(artist: str, album: str, limit: int = 5) -> list[dict]:
    """[{"id", "title", "artist"}], best match first."""
    if not album:
        return []
    terms = [f"release:{_lucene(album)}"]
    if artist:
        terms.append(f"artist:{_lucene(artist)}")
    data = _mb_get("release", {"query": " AND ".join(terms), "limit": limit})
    return [{"id": r["id"], "title": r.get("title") or "",
             "artist": "".join(c.get("name", "") + c.get("joinphrase", "") for c in r.get("artist-credit") or [])}
            for r in data.get("releases", []) if int(r.get("score", 0)) >= 70]


def musicbrainz_release_ids(artist: str, album: str, limit: int = 5) -> list[str]:
    return [r["id"] for r in musicbrainz_releases(artist, album, limit)]


# ------------------------------------------------------------ Cover Art Archive
def fetch_cover_art(artist: str, album: str, release_id: str = "") -> bytes | None:
    ids = [release_id] if release_id else musicbrainz_release_ids(artist, album)
    for rid in ids:
        for url in (f"https://coverartarchive.org/release/{rid}/front-500",
                    f"https://coverartarchive.org/release/{rid}/front"):
            try:
                r = _session.get(url, timeout=TIMEOUT, allow_redirects=True,
                                 headers={"Accept": "image/*"})
            except requests.RequestException as exc:
                log.warning("Cover Art Archive: %s", exc)
                continue
            if r.status_code == 200 and r.content and r.headers.get("Content-Type", "").startswith("image"):
                return r.content
    return None


def cover_archive_image(release_id: str, sizes: tuple[int, ...]) -> bytes | None:
    """Front cover of one release in the first of the *sizes* (250, 500, 1200) it has."""
    for size in sizes:
        r = _session.get(f"https://coverartarchive.org/release/{release_id}/front-{size}", timeout=TIMEOUT,
                         allow_redirects=True, headers={"Accept": "image/*"})
        if r.status_code == 200 and r.content and r.headers.get("Content-Type", "").startswith("image"):
            return r.content
    return None


def download_image(url: str) -> bytes | None:
    r = _session.get(url, timeout=TIMEOUT, headers={"Accept": "image/*"})
    if r.status_code == 200 and r.content:
        return r.content
    return None


# ----------------------------------------------------------------- artist info
def fetch_artist_info(artist: str) -> dict:
    """Short artist biography from Wikipedia's REST summary endpoint."""
    if not artist:
        return {}
    for candidate in (artist, f"{artist} (band)", f"{artist} (musician)", f"{artist} (singer)"):
        url = "https://en.wikipedia.org/api/rest_v1/page/summary/" + urllib.parse.quote(
            candidate.replace(" ", "_"), safe="")
        try:
            r = _session.get(url, timeout=TIMEOUT)
        except requests.RequestException as exc:
            log.warning("Wikipedia: %s", exc)
            continue
        if r.status_code != 200:
            continue
        data = r.json()
        if data.get("type") == "disambiguation":
            continue
        text = data.get("extract") or ""
        description = (data.get("description") or "").lower()
        music_words = ("band", "singer", "musician", "rapper", "composer", "group",
                       "duo", "songwriter", "producer", "dj", "orchestra", "artist")
        if candidate == artist and description and not any(w in description for w in music_words):
            continue
        return {"title": data.get("title", artist), "description": data.get("description", ""),
                "extract": text,
                "url": data.get("content_urls", {}).get("desktop", {}).get("page", "")}
    return {}


# ------------------------------------------------------------------ scrobbling
LASTFM_API = "https://ws.audioscrobbler.com/2.0/"
LISTENBRAINZ_API = "https://api.listenbrainz.org/1/submit-listens"


def _lastfm_sign(params: dict, secret: str) -> str:
    raw = "".join(f"{k}{params[k]}" for k in sorted(params) if k not in ("format", "callback"))
    return hashlib.md5((raw + secret).encode("utf-8")).hexdigest()


def lastfm_call(params: dict, api_key: str, secret: str) -> dict:
    params = dict(params, api_key=api_key)
    params["api_sig"] = _lastfm_sign(params, secret)
    params["format"] = "json"
    r = _session.post(LASTFM_API, data=params, timeout=TIMEOUT)
    data = r.json()
    if "error" in data:
        raise RuntimeError(f"Last.fm error {data['error']}: {data.get('message', '')}")
    return data


def lastfm_get_session(api_key: str, secret: str, username: str, password: str) -> str:
    data = lastfm_call({"method": "auth.getMobileSession", "username": username,
                        "password": password}, api_key, secret)
    return data["session"]["key"]


class Scrobbler(QObject):
    """Handles now-playing + scrobble submission with offline queueing."""
    status = Signal(str)

    def __init__(self, db: Database, parent=None):
        super().__init__(parent)
        self.db = db
        self._retry = QTimer(self)
        self._retry.setInterval(5 * 60 * 1000)
        self._retry.timeout.connect(self.flush_queue)
        self._retry.start()
        self._flushing = False

    def _lastfm_ready(self) -> bool:
        return bool(self.db.get("lastfm_enabled") and self.db.get("lastfm_api_key")
                    and self.db.get("lastfm_secret") and self.db.get("lastfm_session"))

    def _lb_ready(self) -> bool:
        return bool(self.db.get("listenbrainz_enabled") and self.db.get("listenbrainz_token"))

    @staticmethod
    def _payload(track: dict, timestamp: int | None) -> dict:
        return {"artist": track.get("artist") or "", "title": track.get("title") or "",
                "album": track.get("album") or "", "duration": int(track.get("duration") or 0),
                "timestamp": timestamp}

    def now_playing(self, track: dict) -> None:
        payload = self._payload(track, None)
        if not payload["artist"] or not payload["title"]:
            return
        if self._lastfm_ready():
            run_async(self._send_lastfm, [payload], True)
        if self._lb_ready():
            run_async(self._send_listenbrainz, [payload], True)

    def scrobble(self, track: dict, started_at: int) -> None:
        payload = self._payload(track, started_at)
        if not payload["artist"] or not payload["title"]:
            return
        if self._lastfm_ready():
            self.db.queue_scrobble("lastfm", payload)
        if self._lb_ready():
            self.db.queue_scrobble("listenbrainz", payload)
        self.flush_queue()

    def flush_queue(self) -> None:
        if self._flushing:
            return
        jobs = []
        for service, ready in (("lastfm", self._lastfm_ready()), ("listenbrainz", self._lb_ready())):
            if not ready:
                continue
            pending = self.db.pending_scrobbles(service, 50)
            if pending:
                jobs.append((service, pending))
        if not jobs:
            return
        self._flushing = True

        def work():
            sent, failed = [], []
            for service, pending in jobs:
                payloads = [p["payload"] for p in pending]
                ids = [p["id"] for p in pending]
                try:
                    if service == "lastfm":
                        self._send_lastfm(payloads, False)
                    else:
                        self._send_listenbrainz(payloads, False)
                    sent.extend(ids)
                except Exception as exc:
                    log.warning("Scrobble to %s failed (queued): %s", service, exc)
                    failed.extend(ids)
            return sent, failed

        run_async(work, on_done=self._flushed, on_error=self._flush_error)

    def _flushed(self, result) -> None:
        sent, failed = result
        self._flushing = False
        self.db.remove_scrobbles(sent)
        self.db.bump_scrobble_attempts(failed)
        if sent:
            self.status.emit(f"Scrobbled {len(sent)} track(s)")
        if failed:
            self.status.emit(f"{len(failed)} scrobble(s) queued for retry")

    def _flush_error(self, exc) -> None:
        self._flushing = False
        self.status.emit(f"Scrobbling error: {exc}")

    def _send_lastfm(self, payloads: list[dict], now_playing: bool) -> None:
        key, secret, sk = (self.db.get("lastfm_api_key"), self.db.get("lastfm_secret"),
                           self.db.get("lastfm_session"))
        if now_playing:
            p = payloads[0]
            params = {"method": "track.updateNowPlaying", "artist": p["artist"], "track": p["title"],
                      "sk": sk}
            if p["album"]:
                params["album"] = p["album"]
            if p["duration"]:
                params["duration"] = str(p["duration"])
            lastfm_call(params, key, secret)
            return
        params: dict[str, Any] = {"method": "track.scrobble", "sk": sk}
        for i, p in enumerate(payloads[:50]):
            params[f"artist[{i}]"] = p["artist"]
            params[f"track[{i}]"] = p["title"]
            params[f"timestamp[{i}]"] = str(p["timestamp"])
            if p["album"]:
                params[f"album[{i}]"] = p["album"]
            if p["duration"]:
                params[f"duration[{i}]"] = str(p["duration"])
        lastfm_call(params, key, secret)

    def _send_listenbrainz(self, payloads: list[dict], now_playing: bool) -> None:
        token = self.db.get("listenbrainz_token")
        listens = []
        for p in payloads:
            meta = {"artist_name": p["artist"], "track_name": p["title"],
                    "additional_info": {"media_player": "AURA AUDIO"}}
            if p["album"]:
                meta["release_name"] = p["album"]
            if p["duration"]:
                meta["additional_info"]["duration"] = p["duration"]
            listen = {"track_metadata": meta}
            if not now_playing:
                listen["listened_at"] = int(p["timestamp"])
            listens.append(listen)
        body = {"listen_type": "playing_now" if now_playing else ("single" if len(listens) == 1 else "import"),
                "payload": listens}
        r = _session.post(LISTENBRAINZ_API, json=body, timeout=TIMEOUT,
                          headers={"Authorization": f"Token {token}"})
        if r.status_code != 200:
            raise RuntimeError(f"ListenBrainz HTTP {r.status_code}: {r.text[:200]}")
