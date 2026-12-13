"""Subsonic REST API client (Navidrome, Airsonic, Gonic...) + internet radio helpers."""
from __future__ import annotations

import hashlib
import re
import secrets
import urllib.parse
from typing import TYPE_CHECKING

from lazyload import lazy
from playlist_io import parse_text

if TYPE_CHECKING:
    import requests
else:
    requests = lazy("requests")

API_VERSION = "1.16.1"
CLIENT_NAME = "AuraAudio"
TIMEOUT = 20


class SubsonicError(Exception):
    pass


class SubsonicClient:
    def __init__(self, url: str, username: str, password: str):
        url = url.strip().rstrip("/")
        if url and not url.startswith(("http://", "https://")):
            url = "http://" + url
        self.base = url
        self.username = username
        self.password = password
        self.session = requests.Session()
        self.session.headers["User-Agent"] = f"{CLIENT_NAME}/1.0"

    def _auth(self) -> dict:
        salt = secrets.token_hex(8)
        token = hashlib.md5((self.password + salt).encode("utf-8")).hexdigest()
        return {"u": self.username, "t": token, "s": salt, "v": API_VERSION, "c": CLIENT_NAME}

    def _url(self, method: str, **params) -> str:
        query = dict(self._auth(), **{k: v for k, v in params.items() if v is not None})
        return f"{self.base}/rest/{method}?" + urllib.parse.urlencode(query, doseq=True)

    def _call(self, method: str, **params) -> dict:
        if not self.base:
            raise SubsonicError("No server URL configured")
        query = dict(self._auth(), f="json", **{k: v for k, v in params.items() if v is not None})
        try:
            r = self.session.get(f"{self.base}/rest/{method}", params=query, timeout=TIMEOUT)
        except requests.RequestException as exc:
            # requests repeats the full URL, which contains the login token
            raise SubsonicError("Connection failed: " + re.sub(r"\?\S+", "", str(exc))) from None
        if r.status_code != 200:
            raise SubsonicError(f"HTTP {r.status_code} from server")
        try:
            data = r.json()["subsonic-response"]
        except (ValueError, KeyError) as exc:
            raise SubsonicError("Server did not return a Subsonic JSON response") from exc
        if data.get("status") != "ok":
            err = data.get("error", {})
            raise SubsonicError(f"{err.get('message', 'Unknown error')} (code {err.get('code', '?')})")
        return data

    # -------------------------------------------------------------- endpoints
    def ping(self) -> str:
        data = self._call("ping")
        server = data.get("type") or "Subsonic"
        version = data.get("serverVersion") or data.get("version", "")
        return f"{server} {version}".strip()

    def get_album_list2(self, list_type: str = "newest", size: int = 100, offset: int = 0) -> list[dict]:
        data = self._call("getAlbumList2", type=list_type, size=size, offset=offset)
        return data.get("albumList2", {}).get("album", []) or []

    def get_album(self, album_id: str) -> dict:
        data = self._call("getAlbum", id=album_id)
        return data.get("album", {})

    def search3(self, query: str, count: int = 50) -> dict:
        data = self._call("search3", query=query, artistCount=0, albumCount=count, songCount=count)
        return data.get("searchResult3", {})

    def stream_url(self, song_id: str, max_bitrate: int | None = None) -> str:
        return self._url("stream", id=song_id, maxBitRate=max_bitrate)

    def cover_url(self, cover_id: str, size: int = 500) -> str:
        return self._url("getCoverArt", id=cover_id, size=size)

    def song_to_item(self, song: dict) -> dict:
        """Convert a Subsonic song entry into a playlist item dict."""
        suffix = (song.get("suffix") or "").upper()
        item = {
            "path": self.stream_url(song["id"]),
            "title": song.get("title", ""),
            "artist": song.get("artist", ""),
            "album": song.get("album", ""),
            "albumartist": song.get("displayAlbumArtist") or song.get("artist", ""),
            "track": int(song.get("track") or 0),
            "disc": int(song.get("discNumber") or 0),
            "year": int(song.get("year") or 0),
            "genre": song.get("genre", "") or "",
            "duration": float(song.get("duration") or 0),
            "format": suffix or "Stream",
            "bitrate": int(song.get("bitRate") or 0),
            "samplerate": int(song.get("samplingRate") or 0),
            "bitdepth": int(song.get("bitDepth") or 0),
            "source": "subsonic",
        }
        if song.get("coverArt"):
            item["cover_url"] = self.cover_url(song["coverArt"])
        return item


# ---------------------------------------------------------------- radio helpers
def resolve_stream_url(url: str) -> str:
    """Resolve .m3u/.pls/.xspf radio playlist URLs to their first stream URL."""
    url = url.strip()
    lower = urllib.parse.urlparse(url).path.lower()
    is_playlist = lower.endswith((".m3u", ".m3u8", ".pls", ".xspf"))
    if not is_playlist:
        try:
            head = requests.head(url, timeout=8, allow_redirects=True,
                                 headers={"User-Agent": f"{CLIENT_NAME}/1.0"})
            ctype = head.headers.get("Content-Type", "").lower()
            is_playlist = any(t in ctype for t in ("mpegurl", "scpls", "x-scpls", "xspf"))
        except requests.RequestException:
            return url
    if not is_playlist:
        return url
    if lower.endswith(".m3u8"):
        # HLS playlists are handled natively by FFmpeg
        try:
            peek = requests.get(url, timeout=10, headers={"User-Agent": f"{CLIENT_NAME}/1.0"})
            if "#EXT-X-" in peek.text:
                return url
            text = peek.text
        except requests.RequestException:
            return url
    else:
        r = requests.get(url, timeout=10, headers={"User-Agent": f"{CLIENT_NAME}/1.0"})
        r.raise_for_status()
        text = r.text
    kind = lower.rsplit(".", 1)[-1] if "." in lower else "m3u"
    entries = parse_text(text, kind)
    for entry in entries:
        if entry["path"].startswith(("http://", "https://")):
            return entry["path"]
    raise ValueError("No stream URL found in radio playlist")


def radio_item(name: str, stream_url: str) -> dict:
    return {"path": stream_url, "title": name, "artist": "Internet Radio", "album": "",
            "duration": 0.0, "format": "Stream", "source": "radio"}
