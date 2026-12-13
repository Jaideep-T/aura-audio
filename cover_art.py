"""Cover pictures: where the best one is, and decoding it to the size it is shown in.

Two separate ways, on purpose:

    thumbnails and small covers   decode_image(data, limit): reduced while reading, cached
    stage mode                    sharp_square(data, px): one Lanczos step from the original
                                  bytes to exactly the physical pixels on the screen

A picture that is scaled twice, or that is enlarged from a thumbnail, is soft.  Nothing
that was made for a list may therefore end up on the stage.

upgrade_cover() looks for a better picture online when a file has none or only a tiny
one (below MIN_COVER).  Downloads are kept in %APPDATA%\\AuraPlay\\cache\\covers; the music
files are never changed.

Everything here may run in worker threads.
"""
from __future__ import annotations

import hashlib
import io
import logging
import os
import re
import time
import unicodedata
from typing import TYPE_CHECKING

from PySide6.QtCore import Qt
from PySide6.QtGui import QImage

from lazyload import lazy

if TYPE_CHECKING:
    from PIL import Image
else:
    Image = lazy("PIL.Image")

log = logging.getLogger(__name__)

MIN_COVER = 300                 # pixels; below this a better picture is looked for
RETRY_AFTER = 14 * 86400        # ask again for an album without a result


# ------------------------------------------------------------------ decoding
def _to_qimage(pic) -> QImage:
    alpha = pic.mode == "RGBA"
    raw = pic.tobytes("raw", "RGBA" if alpha else "RGBX")
    kind = QImage.Format_RGBA8888 if alpha else QImage.Format_RGBX8888
    return QImage(raw, pic.width, pic.height, pic.width * 4, kind).copy()      # owns its pixels


def _plain(img):
    """RGB, or RGBA if the picture really has transparent parts."""
    alpha = img.mode in ("RGBA", "LA", "PA") or "transparency" in img.info
    return img.convert("RGBA" if alpha else "RGB")


def decode_image(data: bytes, limit: int = 1200) -> QImage:
    """Decode a picture, reduced to *limit* pixels while reading.  For any thread.

    With Pillow, because both ways through Qt are harmful in a worker thread:
    QImage.fromData() keeps Python's global lock to the end, 100 ms for a 4000 pixel
    cover, and stops the window and the audio callback.  QImageReader on a QBuffer made
    in Python deadlocks: one thread holds Qt's plug-in lock and waits for Python's to
    read the buffer, the next holds Python's and waits for Qt's."""
    try:
        with Image.open(io.BytesIO(data)) as img:
            img.draft("RGB", (limit, limit))         # JPEG shrinks while decoding
            pic = _plain(img)
        pic.thumbnail((limit, limit), Image.Resampling.LANCZOS)
        return _to_qimage(pic)
    except Exception as exc:
        log.debug("Pillow cannot read this picture (%s), trying Qt", exc)
    image = QImage.fromData(data)
    if max(image.width(), image.height()) > limit:
        image = image.scaled(limit, limit, Qt.KeepAspectRatio, Qt.SmoothTransformation)
    return image


def sharp_square(data: bytes, px: int) -> QImage:
    """The middle square of a cover at exactly *px* physical pixels, in one step from the
    original: what the stage shows.  Small originals are enlarged with Lanczos as well,
    which keeps lettering visibly crisper than Qt's bilinear filter."""
    px = max(1, int(px))
    try:
        with Image.open(io.BytesIO(data)) as img:
            pic = _plain(img)
        side = min(pic.size)
        left, top = (pic.width - side) / 2, (pic.height - side) / 2
        return _to_qimage(pic.resize((px, px), Image.Resampling.LANCZOS,
                                     box=(left, top, left + side, top + side)))
    except Exception as exc:
        log.debug("Pillow cannot read this picture (%s), trying Qt", exc)
    image = QImage.fromData(data)
    if image.isNull():
        return image
    image = image.scaled(px, px, Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation)
    return image.copy((image.width() - px) // 2, (image.height() - px) // 2, px, px)


def small_square(data: bytes, px: int) -> QImage:
    """The middle square of a cover for a list or grid: quick rather than perfect."""
    with Image.open(io.BytesIO(data)) as img:
        img.draft("RGB", (px * 2, px * 2))
        pic = _plain(img)
    side = min(pic.size)
    left, top = (pic.width - side) / 2, (pic.height - side) / 2
    return _to_qimage(pic.resize((px, px), Image.Resampling.LANCZOS,
                                 box=(left, top, left + side, top + side), reducing_gap=2.0))


def smaller_side(data: bytes | None) -> int:
    """Shorter side in pixels (from the header, nothing is decoded); 0 if unreadable."""
    if not data:
        return 0
    try:
        with Image.open(io.BytesIO(data)) as img:
            return min(img.size)
    except Exception:
        return 0


# ------------------------------------------------------------------ the best picture
def album_of(track: dict) -> tuple[str, str]:
    return (str(track.get("albumartist") or track.get("artist") or "").strip(),
            str(track.get("album") or "").strip())


def best_cover(track: dict) -> tuple[bytes | None, bool]:
    """(original bytes, good enough) of a local file: the embedded picture; if that is
    tiny or missing, the folder's picture or an earlier download, whichever is larger."""
    from tagging import folder_cover, read_cover
    path = track.get("path", "")
    data = read_cover(path)
    size = smaller_side(data)
    if size < MIN_COVER:
        for other in (folder_cover(path), saved_upgrade(track)):
            other_size = smaller_side(other)
            if other_size > size:
                data, size = other, other_size
    return data, size >= MIN_COVER


def load_sharp(track: dict, px: int) -> QImage | None:
    """Worker thread: the cover of *track* for the stage, read from the file again."""
    if track.get("cover_url"):
        from lyrics_and_meta import download_image
        data = download_image(track["cover_url"])
    else:
        data, _ = best_cover(track)
    if not data:
        return None
    image = sharp_square(data, px)
    return None if image.isNull() else image


def load_thumb(tracks: list[dict], px: int) -> QImage | None:
    """Worker thread: thumbnail of an album, from the first of *tracks* that has a cover."""
    for track in tracks:
        data, _ = best_cover(track)
        if data:
            return small_square(data, px)
    return None


# ------------------------------------------------------------------ better pictures from the net
def _upgrade_file(track: dict) -> str:
    from database import app_data_dir
    key = "\0".join(_simple(part) for part in album_of(track))
    return os.path.join(app_data_dir(), "cache", "covers", hashlib.sha1(key.encode("utf-8")).hexdigest())


def saved_upgrade(track: dict) -> bytes | None:
    if not album_of(track)[1]:
        return None
    try:
        with open(_upgrade_file(track) + ".img", "rb") as fh:
            return fh.read()
    except OSError:
        return None


def _simple(text: str) -> str:
    """For comparing names: no case, accents, punctuation, "(Deluxe Edition)" or "[FLAC]"."""
    text = re.sub(r"\s*[\(\[][^)\]]*[\)\]]", " ", text) or text
    text = unicodedata.normalize("NFKD", text.casefold())
    return " ".join(re.findall(r"\w+", "".join(c for c in text if not unicodedata.combining(c))))


def may_upgrade(track: dict) -> bool:
    """Is it worth asking?  Needs an album and an artist, and no recent answer "none"."""
    artist, album = album_of(track)
    if not _simple(artist) or not _simple(album):
        return False
    base = _upgrade_file(track)
    if os.path.exists(base + ".img"):
        return False
    try:
        return time.time() - os.path.getmtime(base + ".none") > RETRY_AFTER
    except OSError:
        return True


def _same_picture(a: bytes, b: bytes) -> bool:
    """Do two files show the same cover?  Compares 16 x 16 versions of them."""
    def tiny(data: bytes):
        with Image.open(io.BytesIO(data)) as img:
            return img.convert("RGB").resize((16, 16), Image.Resampling.BOX).tobytes()
    try:
        pa, pb = tiny(a), tiny(b)
    except Exception:
        return False
    return sum(abs(x - y) for x, y in zip(pa, pb)) / len(pa) < 30


def upgrade_cover(track: dict) -> bool:
    """Worker thread, network: find, check and store a larger cover.  True if there is one.

    The release must have the same name and artist, and a cover the file already has must
    show the same picture: a sharp picture of the wrong album would be worse than none."""
    from lyrics_and_meta import cover_archive_image, musicbrainz_releases
    artist, album = album_of(track)
    own, _ = best_cover(track)
    base = _upgrade_file(track)
    os.makedirs(os.path.dirname(base), exist_ok=True)
    title = re.sub(r"\s*[\(\[][^)\]]*[\)\]]", "", album).strip() or album
    for release in musicbrainz_releases(artist, title, 8):
        if _simple(release["title"]) != _simple(album) or _simple(artist) not in _simple(release["artist"]):
            continue
        data = cover_archive_image(release["id"], (1200, 500))
        if smaller_side(data) <= max(MIN_COVER, smaller_side(own)):
            continue
        if own and not _same_picture(own, data):
            log.info("Cover of %r found online shows another picture, not used", album)
            continue
        with open(base + ".tmp", "wb") as fh:
            fh.write(data)
        os.replace(base + ".tmp", base + ".img")
        log.info("Larger cover for %r: %d px", album, smaller_side(data))
        return True
    with open(base + ".none", "wb"):
        pass
    return False
