"""Format-independent tag reading/writing on top of mutagen.

Supports ID3 (MP3/AIFF/WAV), Vorbis comments (FLAC/Ogg Vorbis/Opus),
MP4 atoms (M4A/AAC/ALAC), APEv2 (WavPack/APE) and ASF (WMA).
"""
from __future__ import annotations

import base64
import logging
import math
import os
import re
import struct
import threading
from functools import lru_cache, wraps

from playlist_io import is_url

log = logging.getLogger(__name__)
mutagen = None          # loaded by the first file that is opened, see _load_mutagen()

AUDIO_EXTS = {
    ".flac", ".mp3", ".wav", ".ogg", ".oga", ".opus", ".m4a", ".m4b", ".mp4", ".aac",
    ".alac", ".wv", ".aiff", ".aif", ".aifc", ".wma", ".ape",
}
EDIT_FIELDS = ["title", "artist", "album", "albumartist", "year", "track", "disc",
               "genre", "rating", "lyrics"]
COVER_NAMES = ["cover", "folder", "front", "album", "albumart", "albumartsmall"]

_ID3_FRAMES = {"title": "TIT2", "artist": "TPE1", "album": "TALB", "albumartist": "TPE2",
               "year": "TDRC", "track": "TRCK", "disc": "TPOS", "genre": "TCON"}
_VORBIS_KEYS = {"title": "title", "artist": "artist", "album": "album",
                "albumartist": "albumartist", "year": "date", "track": "tracknumber",
                "disc": "discnumber", "genre": "genre", "lyrics": "lyrics", "rating": "rating"}
_MP4_KEYS = {"title": "\xa9nam", "artist": "\xa9ART", "album": "\xa9alb",
             "albumartist": "aART", "year": "\xa9day", "genre": "\xa9gen", "lyrics": "\xa9lyr"}
_APE_KEYS = {"title": "Title", "artist": "Artist", "album": "Album",
             "albumartist": "Album Artist", "year": "Year", "track": "Track", "disc": "Disc",
             "genre": "Genre", "lyrics": "Lyrics", "rating": "Rating"}
_ASF_KEYS = {"title": "Title", "artist": "Author", "album": "WM/AlbumTitle",
             "albumartist": "WM/AlbumArtist", "year": "WM/Year", "track": "WM/TrackNumber",
             "disc": "WM/PartOfSet", "genre": "WM/Genre", "lyrics": "WM/Lyrics"}
_RG_KEYS = ["replaygain_track_gain", "replaygain_album_gain",
            "replaygain_track_peak", "replaygain_album_peak"]
_MP4_FREEFORM = "----:com.apple.iTunes:"


class TagError(Exception):
    pass


def _load_mutagen() -> None:
    """The window opens without mutagen; every way to a tag leads through _open()."""
    global mutagen, AAC, AIFF, APEv2File, APEValue, BINARY, ASF, ASFByteArrayAttribute, FLAC, Picture, \
        APIC, ID3, POPM, USLT, Frames, MonkeysAudio, MP3, MP4, MP4Cover, MP4FreeForm, OggFileType, \
        OggFLAC, OggOpus, OggVorbis, WAVE, WavPack
    from mutagen.aac import AAC
    from mutagen.aiff import AIFF
    from mutagen.apev2 import APEv2File, APEValue, BINARY
    from mutagen.asf import ASF, ASFByteArrayAttribute
    from mutagen.flac import FLAC, Picture
    from mutagen.id3 import APIC, ID3, POPM, USLT, Frames
    from mutagen.monkeysaudio import MonkeysAudio
    from mutagen.mp3 import MP3
    from mutagen.mp4 import MP4, MP4Cover, MP4FreeForm
    from mutagen.ogg import OggFileType
    from mutagen.oggflac import OggFLAC
    from mutagen.oggopus import OggOpus
    from mutagen.oggvorbis import OggVorbis
    from mutagen.wave import WAVE
    from mutagen.wavpack import WavPack
    import mutagen          # last: other threads take it as the sign that the rest is there


def is_audio_file(path: str) -> bool:
    return os.path.splitext(path)[1].lower() in AUDIO_EXTS


def _first_int(value) -> int:
    if value is None:
        return 0
    if isinstance(value, (tuple, list)):
        value = value[0] if value else 0
    m = re.search(r"\d+", str(value))
    number = int(m.group()) if m else 0
    return number if number < 1_000_000 else 0      # garbage tag, would not fit the database


def _year(value) -> int:
    """2004, 2004-05-01, 20040501 and 01.05.2004 all give 2004."""
    m = re.search(r"(?<!\d)(\d{4})(?:\d{4})?(?!\d)", str(value or ""))
    number = int(m.group(1)) if m else _first_int(value)
    return number if number <= 9999 else 0


def _parse_float(value) -> float | None:
    if value is None:
        return None
    if isinstance(value, bytes):
        value = value.decode("utf-8", "ignore")
    m = re.search(r"[-+]?\d+(?:\.\d+)?", str(value).replace(",", "."))
    number = float(m.group()) if m else None
    return number if number is not None and math.isfinite(number) else None


def _kind(audio) -> str:
    if isinstance(audio, (MP3, AIFF, WAVE)):
        return "id3"
    if isinstance(audio, (FLAC, OggVorbis, OggOpus, OggFLAC)) or isinstance(audio, OggFileType):
        return "vorbis"
    if isinstance(audio, MP4):
        return "mp4"
    if isinstance(audio, ASF):
        return "asf"
    if isinstance(audio, APEv2File):
        return "ape"
    if audio is not None and isinstance(audio.tags, ID3):
        return "id3"
    return "none"


def _format_name(audio, path: str) -> str:
    if isinstance(audio, MP3):
        return "MP3"
    if isinstance(audio, (FLAC, OggFLAC)):
        return "FLAC"
    if isinstance(audio, OggOpus):
        return "Opus"
    if isinstance(audio, OggVorbis):
        return "OGG Vorbis"
    if isinstance(audio, MP4):
        codec = str(getattr(audio.info, "codec", "") or "").lower()
        return "ALAC" if "alac" in codec else "AAC"
    if isinstance(audio, WavPack):
        return "WavPack"
    if isinstance(audio, MonkeysAudio):
        return "APE"
    if isinstance(audio, AIFF):
        return "AIFF"
    if isinstance(audio, WAVE):
        return "WAV"
    if isinstance(audio, ASF):
        return "WMA"
    if isinstance(audio, AAC):
        return "AAC"
    return os.path.splitext(path)[1].lstrip(".").upper()


def _open(path: str):
    if mutagen is None:
        _load_mutagen()
    try:
        audio = mutagen.File(path)
    except Exception as exc:
        log.warning("Cannot read tags of %s: %s", path, exc)
        return None
    if audio is None:
        log.info("Unknown audio format: %s", path)
    return audio


def _rating_from_popm(value: int) -> int:
    if value <= 0:
        return 0
    if value < 32:
        return 1
    if value < 96:
        return 2
    if value < 160:
        return 3
    if value < 224:
        return 4
    return 5


def _rating_from_number(value) -> int:
    v = _parse_float(value)
    if v is None:
        return 0
    if v <= 5:
        return int(round(v))
    if v <= 100:
        return max(0, min(5, int(round(v / 20))))
    return _rating_from_popm(int(v))


def _read_raw(audio) -> dict:
    """Return the editable fields + replaygain values as a plain dict."""
    out: dict = {k: "" for k in EDIT_FIELDS}
    out["rating"] = 0
    for k in _RG_KEYS:
        out[k] = None
    kind = _kind(audio)
    tags = audio.tags if audio is not None else None
    if tags is None:
        return out
    if kind == "id3":
        for field, frame in _ID3_FRAMES.items():
            f = tags.get(frame)
            if f is not None and f.text:
                # TCON may hold ID3v1 numbers such as "(17)"; .genres spells them out
                values = (f.genres or f.text) if field == "genre" else f.text
                out[field] = str(values[0])
        uslt = tags.getall("USLT")
        if uslt:
            out["lyrics"] = uslt[0].text
        popm = tags.getall("POPM")
        if popm:
            out["rating"] = _rating_from_popm(popm[0].rating)
        for txxx in tags.getall("TXXX"):
            desc = txxx.desc.lower()
            if desc in _RG_KEYS and txxx.text:
                out[desc] = _parse_float(txxx.text[0])
    elif kind == "vorbis":
        for field, key in _VORBIS_KEYS.items():
            vals = tags.get(key)
            if vals:
                out[field] = str(vals[0])
        if not out["lyrics"]:
            vals = tags.get("unsyncedlyrics")
            if vals:
                out["lyrics"] = str(vals[0])
        out["rating"] = _rating_from_number(out["rating"]) if out["rating"] else 0
        for k in _RG_KEYS:
            vals = tags.get(k)
            if vals:
                out[k] = _parse_float(vals[0])
    elif kind == "mp4":
        for field, key in _MP4_KEYS.items():
            vals = tags.get(key)
            if vals:
                out[field] = str(vals[0])
        if tags.get("trkn"):
            out["track"] = str(tags["trkn"][0][0] or "")
        if tags.get("disk"):
            out["disc"] = str(tags["disk"][0][0] or "")
        rating = tags.get(_MP4_FREEFORM + "RATING")
        if rating:
            out["rating"] = _rating_from_number(bytes(rating[0]))
        for k in _RG_KEYS:
            for key in (_MP4_FREEFORM + k, _MP4_FREEFORM + k.upper()):
                vals = tags.get(key)
                if vals:
                    out[k] = _parse_float(bytes(vals[0]))
                    break
    elif kind == "asf":
        for field, key in _ASF_KEYS.items():
            vals = tags.get(key)
            if vals:
                out[field] = str(vals[0].value)
        rating = tags.get("WM/SharedUserRating")
        if rating:
            v = int(rating[0].value)
            out["rating"] = 0 if v <= 0 else 1 if v < 13 else 2 if v < 38 else 3 if v < 63 else 4 if v < 87 else 5
        for k in _RG_KEYS:
            vals = tags.get(k) or tags.get(k.upper())
            if vals:
                out[k] = _parse_float(vals[0].value)
    elif kind == "ape":
        for field, key in _APE_KEYS.items():
            if key in tags:
                out[field] = str(tags[key])
        out["rating"] = _rating_from_number(out["rating"]) if out["rating"] else 0
        for k in _RG_KEYS:
            if k in tags:
                out[k] = _parse_float(str(tags[k]))
    return out


def read_file(path: str) -> dict:
    """Read technical info + tags into a library row dict."""
    path = os.path.normpath(path)
    try:
        st = os.stat(path)
        size, mtime = st.st_size, int(st.st_mtime)
    except OSError:
        size, mtime = 0, 0
    row = {
        "path": path, "title": "", "artist": "", "album": "", "albumartist": "",
        "track": 0, "disc": 0, "year": 0, "genre": "", "duration": 0.0,
        "format": os.path.splitext(path)[1].lstrip(".").upper(), "bitrate": 0,
        "samplerate": 0, "bitdepth": 0, "channels": 0, "filesize": size, "mtime": mtime,
        "rg_track_gain": None, "rg_album_gain": None, "rg_track_peak": None,
        "rg_album_peak": None, "has_cover": 0,
    }
    audio = _open(path)
    if audio is None:
        row["title"] = os.path.splitext(os.path.basename(path))[0]
        return row
    info = audio.info
    row["duration"] = float(getattr(info, "length", 0.0) or 0.0)
    bitrate = int(getattr(info, "bitrate", 0) or 0)
    if not bitrate and row["duration"] > 0:
        bitrate = int(size * 8 / row["duration"])
    row["bitrate"] = int(round(bitrate / 1000))
    row["samplerate"] = int(getattr(info, "sample_rate", 0) or 0)
    if not row["samplerate"] and isinstance(audio, OggOpus):
        row["samplerate"] = 48000  # Opus always decodes at 48 kHz
    row["bitdepth"] = int(getattr(info, "bits_per_sample", 0) or getattr(info, "bits_per_raw_sample", 0) or 0)
    row["channels"] = int(getattr(info, "channels", 0) or 0)
    row["format"] = _format_name(audio, path)
    raw = _read_raw(audio)
    for k in ("title", "artist", "album", "albumartist", "genre"):
        row[k] = raw[k].strip() if isinstance(raw[k], str) else ""
    row["year"] = _year(raw["year"])
    row["track"] = _first_int(raw["track"])
    row["disc"] = _first_int(raw["disc"])
    for k in _RG_KEYS:
        row[k.replace("replaygain_", "rg_")] = raw[k]
    if not row["title"]:
        row["title"] = os.path.splitext(os.path.basename(path))[0]
    row["has_cover"] = 1 if _embedded_cover(audio) or _folder_cover_path(path) else 0
    row["_rating_tag"] = raw["rating"]
    return row


def read_tags(path: str) -> dict:
    """Editable fields only (strings + int rating)."""
    audio = _open(path)
    if audio is None:
        raise TagError(f"Unsupported or unreadable file: {path}")
    raw = _read_raw(audio)
    return {k: raw[k] for k in EDIT_FIELDS}


def read_lyrics(path: str) -> str:
    audio = _open(path)
    if audio is None:
        return ""
    return _read_raw(audio).get("lyrics", "") or ""


def _ensure_tags(audio):
    if audio.tags is None:
        audio.add_tags()
    return audio.tags


class _Writes:
    """Counts the files that are being written: the program may close at any moment, but
    not in the middle of a music file."""

    def __init__(self):
        self._change = threading.Condition()
        self._running = 0
        self._closed = False

    def __enter__(self) -> None:
        with self._change:
            if self._closed:
                raise TagError("The program is closing")
            self._running += 1

    def __exit__(self, *_exc) -> None:
        with self._change:
            self._running -= 1
            self._change.notify_all()

    def finish(self, timeout: float) -> bool:
        """Let no further file begin and wait for the ones in progress."""
        with self._change:
            self._closed = True
            return self._change.wait_for(lambda: self._running == 0, timeout)


writes = _Writes()


def _safely(fn):
    @wraps(fn)
    def run(*args, **kwargs):
        with writes:
            return fn(*args, **kwargs)
    return run


@_safely
def write_tags(path: str, changes: dict) -> None:
    """Write the given fields.  Empty strings remove the field."""
    audio = _open(path)
    if audio is None:
        raise TagError(f"Unsupported or unreadable file: {path}")
    kind = _kind(audio)
    if kind == "none":
        raise TagError(f"Tag writing is not supported for {os.path.basename(path)}")
    tags = _ensure_tags(audio)
    for field, value in changes.items():
        if field not in EDIT_FIELDS:
            continue
        if field == "rating":
            stars = int(value or 0)
            _write_rating(kind, tags, stars)
            continue
        value = "" if value is None else str(value)
        if kind == "id3":
            if field == "lyrics":
                tags.delall("USLT")
                if value:
                    tags.add(USLT(encoding=3, lang="eng", desc="", text=value))
            else:
                frame = _ID3_FRAMES[field]
                tags.delall(frame)
                if value:
                    tags.add(Frames[frame](encoding=3, text=[value]))
        elif kind == "vorbis":
            key = _VORBIS_KEYS[field]
            if key in tags:
                del tags[key]
            if field == "lyrics" and "unsyncedlyrics" in tags:
                del tags["unsyncedlyrics"]
            if value:
                tags[key] = [value]
        elif kind == "mp4":
            if field in ("track", "disc"):
                key = "trkn" if field == "track" else "disk"
                total = 0
                if tags.get(key):
                    total = tags[key][0][1] if len(tags[key][0]) > 1 else 0
                if key in tags:
                    del tags[key]
                num = _first_int(value)
                if num:
                    tags[key] = [(num, total)]
            else:
                key = _MP4_KEYS[field]
                if key in tags:
                    del tags[key]
                if value:
                    tags[key] = [value]
        elif kind == "asf":
            key = _ASF_KEYS[field]
            if key in tags:
                del tags[key]
            if value:
                tags[key] = [value]
        elif kind == "ape":
            key = _APE_KEYS[field]
            if key in tags:
                del tags[key]
            if value:
                tags[key] = value
    audio.save()


def _write_rating(kind: str, tags, stars: int) -> None:
    stars = max(0, min(5, stars))
    if kind == "id3":
        tags.delall("POPM")
        if stars:
            value = {1: 1, 2: 64, 3: 128, 4: 196, 5: 255}[stars]
            tags.add(POPM(email="Windows Media Player 9 Series", rating=value, count=0))
    elif kind == "vorbis":
        if "rating" in tags:
            del tags["rating"]
        if stars:
            tags["rating"] = [str(stars * 20)]
    elif kind == "mp4":
        key = _MP4_FREEFORM + "RATING"
        if key in tags:
            del tags[key]
        if stars:
            tags[key] = [MP4FreeForm(str(stars * 20).encode())]
    elif kind == "asf":
        if "WM/SharedUserRating" in tags:
            del tags["WM/SharedUserRating"]
        if stars:
            tags["WM/SharedUserRating"] = [{1: 1, 2: 25, 3: 50, 4: 75, 5: 99}[stars]]
    elif kind == "ape":
        if "Rating" in tags:
            del tags["Rating"]
        if stars:
            tags["Rating"] = str(stars * 20)


# ---------------------------------------------------------------------- covers
def image_mime(data: bytes) -> str:
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[:3] == b"GIF":
        return "image/gif"
    return "image/jpeg"


def _parse_asf_picture(blob: bytes) -> bytes | None:
    try:
        pos = 1
        (size,) = struct.unpack_from("<I", blob, pos)
        pos += 4
        for _ in range(2):  # mime type, description (UTF-16LE, null terminated)
            while pos + 1 < len(blob) and blob[pos:pos + 2] != b"\x00\x00":
                pos += 2
            pos += 2
        return blob[pos:pos + size]
    except struct.error:
        return None


def _embedded_cover(audio) -> bytes | None:
    kind = _kind(audio)
    tags = audio.tags
    try:
        if isinstance(audio, FLAC) and audio.pictures:
            pics = sorted(audio.pictures, key=lambda p: 0 if p.type == 3 else 1)
            return pics[0].data
        if tags is None:
            return None
        if kind == "id3":
            pics = tags.getall("APIC")
            if pics:
                pics.sort(key=lambda p: 0 if p.type == 3 else 1)
                return pics[0].data
        elif kind == "vorbis":
            for b64 in tags.get("metadata_block_picture", []):
                try:
                    return Picture(base64.b64decode(b64)).data
                except Exception:
                    continue
        elif kind == "mp4":
            covr = tags.get("covr")
            if covr:
                return bytes(covr[0])
        elif kind == "asf":
            pics = tags.get("WM/Picture")
            if pics:
                return _parse_asf_picture(bytes(pics[0].value))
        elif kind == "ape":
            for key in ("Cover Art (Front)", "Cover Art (Back)"):
                if key in tags:
                    raw = bytes(tags[key].value)
                    idx = raw.find(b"\x00")
                    return raw[idx + 1:] if idx >= 0 else raw
    except Exception:
        return None
    return None


@lru_cache(maxsize=512)
def _folder_images(folder: str, mtime_ns: int) -> dict[str, str]:
    """Image files of a folder; the folder's mtime in the key invalidates it."""
    newest: dict[str, tuple[float, str]] = {}
    with os.scandir(folder) as it:
        for entry in it:
            base, ext = os.path.splitext(entry.name)
            if ext.lower() not in (".jpg", ".jpeg", ".png", ".webp", ".bmp"):
                continue
            # cover.jpg and cover.png side by side: the one saved last counts
            stamp = entry.stat().st_mtime
            if base.lower() not in newest or stamp > newest[base.lower()][0]:
                newest[base.lower()] = (stamp, entry.path)
    return {base: path for base, (_, path) in newest.items()}


def _folder_cover_path(path: str) -> str | None:
    folder = os.path.dirname(path)
    try:
        images = _folder_images(folder, os.stat(folder).st_mtime_ns)
    except OSError:
        return None
    for candidate in COVER_NAMES:
        if candidate in images:
            return images[candidate]
    for base, full in images.items():
        if base.startswith("albumart") or "cover" in base or "front" in base:
            return full
    return None


def read_cover(path: str) -> bytes | None:
    """Embedded cover, falling back to an image in the track's folder."""
    if is_url(path):
        return None
    audio = _open(path)
    if audio is not None:
        data = _embedded_cover(audio)
        if data:
            return data
    return folder_cover(path)


def folder_cover(path: str) -> bytes | None:
    """The picture next to a track: cover.jpg, folder.jpg and the like."""
    img = None if is_url(path) else _folder_cover_path(path)
    if img:
        try:
            with open(img, "rb") as fh:
                return fh.read()
        except OSError:
            return None
    return None


@_safely
def write_cover(path: str, data: bytes | None) -> None:
    """Embed *data* as the front cover; None removes embedded covers."""
    audio = _open(path)
    if audio is None:
        raise TagError(f"Unsupported or unreadable file: {path}")
    kind = _kind(audio)
    if kind == "none":
        raise TagError(f"Cover embedding is not supported for {os.path.basename(path)}")
    mime = image_mime(data) if data else "image/jpeg"
    if isinstance(audio, FLAC):
        audio.clear_pictures()
        if data:
            pic = Picture()
            pic.type = 3
            pic.mime = mime
            pic.desc = "Cover"
            pic.data = data
            audio.add_picture(pic)
        audio.save()
        return
    tags = _ensure_tags(audio)
    if kind == "id3":
        tags.delall("APIC")
        if data:
            tags.add(APIC(encoding=3, mime=mime, type=3, desc="Cover", data=data))
    elif kind == "vorbis":
        if "metadata_block_picture" in tags:
            del tags["metadata_block_picture"]
        if data:
            pic = Picture()
            pic.type = 3
            pic.mime = mime
            pic.desc = "Cover"
            pic.data = data
            tags["metadata_block_picture"] = [base64.b64encode(pic.write()).decode("ascii")]
    elif kind == "mp4":
        if "covr" in tags:
            del tags["covr"]
        if data:
            fmt = MP4Cover.FORMAT_PNG if mime == "image/png" else MP4Cover.FORMAT_JPEG
            tags["covr"] = [MP4Cover(data, imageformat=fmt)]
    elif kind == "asf":
        if "WM/Picture" in tags:
            del tags["WM/Picture"]
        if data:
            blob = (struct.pack("<bI", 3, len(data)) + mime.encode("utf-16-le") + b"\x00\x00"
                    + b"\x00\x00" + data)
            tags["WM/Picture"] = [ASFByteArrayAttribute(blob)]
    elif kind == "ape":
        if "Cover Art (Front)" in tags:
            del tags["Cover Art (Front)"]
        if data:
            ext = "png" if mime == "image/png" else "jpg"
            tags["Cover Art (Front)"] = APEValue(f"cover.{ext}".encode() + b"\x00" + data, BINARY)
    audio.save()


@_safely
def save_folder_cover(track_path: str, data: bytes) -> str:
    ext = ".png" if image_mime(data) == "image/png" else ".jpg"
    target = os.path.join(os.path.dirname(track_path), "cover" + ext)
    with open(target, "wb") as fh:
        fh.write(data)
    return target
