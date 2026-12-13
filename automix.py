"""Smart auto-mix queues built from local tags, ratings and play history.

Plain functions over track dicts (no Qt, no database), so they are easy to test:

    similar_vibe(tracks, seed)        same genre / artist / era as the seed track
    forgotten_favorites(tracks)       tracks you loved but have not heard lately
    lossless_showcase(tracks)         best lossless files, spread across albums
"""
from __future__ import annotations

import math
import random
import re
import time

DAY = 86400
LOSSLESS = {"FLAC", "ALAC", "WAV", "AIFF", "WAVPACK", "APE"}
MIXES = {
    "similar": ("Similar Vibe", "spark", "Queue tracks like the one playing (genre, artist, era)"),
    "forgotten": ("Forgotten Favorites", "heart", "Queue tracks you played a lot or rated highly, but not lately"),
    "lossless": ("Lossless Showcase", "gem", "Queue your best lossless and hi-res files"),
}


def is_lossless(track: dict) -> bool:
    return str(track.get("format") or "").upper() in LOSSLESS


def _genres(track: dict) -> set[str]:
    parts = re.split(r"[;,/|&]+|\s+and\s+", str(track.get("genre") or "").lower())
    return {g.strip() for g in parts if g.strip()}


def _artist(track: dict) -> str:
    return str(track.get("artist") or track.get("albumartist") or "").lower()


def _affinity(track: dict) -> float:
    """0..1 from rating and play count."""
    rating = float(track.get("rating") or 0) / 5.0
    plays = min(1.0, math.log1p(float(track.get("playcount") or 0)) / math.log(50))
    return max(rating, plays * 0.8)


def _spread(ranked: list[dict], limit: int, key, cap: int) -> list[dict]:
    """Take the best tracks with at most *cap* per key; relax the cap if short."""
    out, spare, seen = [], [], {}
    for t in ranked:
        k = key(t)
        if not k or seen.get(k, 0) < cap:
            seen[k] = seen.get(k, 0) + 1
            out.append(t)
            if len(out) >= limit:
                return out
        else:
            spare.append(t)
    return out + spare[: limit - len(out)]


def _interleave(tracks: list[dict], key) -> list[dict]:
    """Avoid the same artist/album back to back where possible."""
    pool, out = list(tracks), []
    while pool:
        last = key(out[-1]) if out else None
        idx = next((i for i, t in enumerate(pool) if key(t) != last), 0)
        out.append(pool.pop(idx))
    return out


def similar_vibe(tracks: list[dict], seed: dict, limit: int = 40, rng: random.Random | None = None) -> list[dict]:
    """Seed first, then the closest tracks by genre, artist, era and length."""
    rng = rng or random.Random()
    genres, artist = _genres(seed), _artist(seed)
    words = {w for g in genres for w in g.split()}
    year = int(seed.get("year") or 0)
    scored = []
    for t in tracks:
        if t.get("path") == seed.get("path"):
            continue
        score = 0.0
        other = _genres(t)
        if genres and other:
            if genres & other:
                score += 5.0
            elif words & {w for g in other for w in g.split()}:
                score += 2.5
        if artist and _artist(t) == artist:
            score += 3.0
        if score == 0.0:
            continue     # nothing in common: never pad the mix with strangers
        y = int(t.get("year") or 0)
        if year and y:
            score += max(0.0, 2.0 - abs(year - y) / 6.0)
        score += 1.2 * _affinity(t) + rng.random() * 1.5
        scored.append((score, t))
    scored.sort(key=lambda s: -s[0])
    picks = _spread([t for _, t in scored], limit - 1, _artist, max(3, limit // 8))
    return [seed] + _interleave(picks, _artist)


def forgotten_favorites(tracks: list[dict], limit: int = 40, now: float | None = None,
                        rng: random.Random | None = None) -> list[dict]:
    """Highly rated or often played, not heard for a month (a week if too few)."""
    now = now or time.time()
    rng = rng or random.Random()
    loved = [t for t in tracks if int(t.get("rating") or 0) >= 4 or int(t.get("playcount") or 0) >= 3]
    result: list[dict] = []
    for days in (30, 7):
        result = [t for t in loved if now - float(t.get("lastplayed") or 0) > days * DAY]
        if len(result) >= min(10, limit):
            break

    def score(t: dict) -> float:
        last = float(t.get("lastplayed") or 0)
        idle = (now - last) / DAY if last else 365.0
        return 3.0 * _affinity(t) + min(1.5, math.log1p(idle) / 4.0) + rng.random() * 0.8

    result.sort(key=score, reverse=True)
    return _interleave(_spread(result, limit, _artist, max(3, limit // 6)), _artist)


def lossless_showcase(tracks: list[dict], limit: int = 40, rng: random.Random | None = None) -> list[dict]:
    """Hi-res first, then CD quality; at most three tracks per album."""
    rng = rng or random.Random()

    def score(t: dict) -> float:
        depth = int(t.get("bitdepth") or 16)
        rate = int(t.get("samplerate") or 44100)
        return (depth >= 24) * 2.0 + min(2.0, rate / 96000.0) + _affinity(t) + rng.random() * 1.2

    def album(t: dict) -> str:
        return f"{t.get('albumartist') or t.get('artist') or ''}|{t.get('album') or ''}".lower()

    # no duration = the file could not be read (damaged or empty)
    playable = (t for t in tracks if is_lossless(t) and float(t.get("duration") or 0) > 0)
    ranked = sorted(playable, key=score, reverse=True)
    return _interleave(_spread(ranked, limit, album, 3), _artist)


def pick_seed(tracks: list[dict], rng: random.Random | None = None) -> dict | None:
    """Seed when nothing is playing: something recent or liked, else random."""
    if not tracks:
        return None
    played = sorted((t for t in tracks if t.get("lastplayed")), key=lambda t: -t["lastplayed"])[:20]
    liked = [t for t in tracks if int(t.get("rating") or 0) >= 4]
    return (rng or random).choice(played or liked or tracks)
