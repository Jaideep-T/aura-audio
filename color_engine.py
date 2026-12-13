"""Album-cover colour extraction and contrast-safe accent derivation.

Pure Pillow / numpy: nothing in here touches Qt, so every function is safe to
call from a worker thread.

    extract_palette(bytes)  -> {"dominant", "accent", "secondary"} or None
    derive_accents(palette, theme) -> {"accent", "accent2", "hl_text", "glow1", "glow2"}

The raw cover colours are never used directly.  derive_accents() keeps the hue
and moves the OKLCH lightness until the colour clears a WCAG contrast floor
against every surface of the active theme, so a pale yellow sleeve still gives a
readable accent on Clean Daylight and a near-black one on Pure OLED Black.
"""
from __future__ import annotations

import hashlib
import io
import logging
import math
from functools import lru_cache
from typing import TYPE_CHECKING

from lazyload import lazy

if TYPE_CHECKING:
    import numpy as np
    from PIL import Image
else:       # only extract_palette() needs them
    np, Image = lazy("numpy"), lazy("PIL.Image")

log = logging.getLogger(__name__)

HUE_BINS = 24
SAMPLE_SIZE = 48          # the colours of a cover do not need more pixels than this
MIN_COLORFUL = 0.015      # share of pixels that must carry colour at all
ACCENT_CONTRAST = 3.2     # non-text marks (bars, rings, icons)
TEXT_CONTRAST = 4.6       # accent used as text
SURFACES = ("window", "base", "alt", "panel", "raised", "hover", "sel")


# ------------------------------------------------------------------ conversions
def hex_to_rgb(value: str) -> tuple[int, int, int]:
    value = value.lstrip("#")
    return int(value[0:2], 16), int(value[2:4], 16), int(value[4:6], 16)


def rgb_to_hex(rgb) -> str:
    r, g, b = (max(0, min(255, int(round(float(c))))) for c in rgb)
    return f"#{r:02x}{g:02x}{b:02x}"


def mix(a: str, b: str, t: float) -> str:
    """Linear blend in sRGB: t=0 gives a, t=1 gives b."""
    ca, cb = hex_to_rgb(a), hex_to_rgb(b)
    return rgb_to_hex([x + (y - x) * t for x, y in zip(ca, cb)])


def _linear(c: float) -> float:
    c /= 255.0
    return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4


def _gamma(c: float) -> float:
    c = max(0.0, c)
    return 255.0 * (12.92 * c if c <= 0.0031308 else 1.055 * c ** (1 / 2.4) - 0.055)


def luminance(color: str) -> float:
    r, g, b = (_linear(c) for c in hex_to_rgb(color))
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def contrast(a: str, b: str) -> float:
    la, lb = luminance(a), luminance(b)
    hi, lo = max(la, lb), min(la, lb)
    return (hi + 0.05) / (lo + 0.05)


def to_oklch(color: str) -> tuple[float, float, float]:
    r, g, b = (_linear(c) for c in hex_to_rgb(color))
    l_ = (0.4122214708 * r + 0.5363325363 * g + 0.0514459929 * b) ** (1 / 3)
    m_ = (0.2119034982 * r + 0.6806995451 * g + 0.1073969566 * b) ** (1 / 3)
    s_ = (0.0883024619 * r + 0.2817188376 * g + 0.6299787005 * b) ** (1 / 3)
    lum = 0.2104542553 * l_ + 0.7936177850 * m_ - 0.0040720468 * s_
    a = 1.9779984951 * l_ - 2.4285922050 * m_ + 0.4505937099 * s_
    b2 = 0.0259040371 * l_ + 0.7827717662 * m_ - 0.8086757660 * s_
    return lum, math.hypot(a, b2), math.atan2(b2, a)


def _oklch_linear(lum: float, chroma: float, hue: float) -> tuple[float, float, float]:
    a, b = chroma * math.cos(hue), chroma * math.sin(hue)
    l_ = (lum + 0.3963377774 * a + 0.2158037573 * b) ** 3
    m_ = (lum - 0.1055613458 * a - 0.0638541728 * b) ** 3
    s_ = (lum - 0.0894841775 * a - 1.2914855480 * b) ** 3
    return (4.0767416621 * l_ - 3.3077115913 * m_ + 0.2309699292 * s_,
            -1.2684380046 * l_ + 2.6097574011 * m_ - 0.3413193965 * s_,
            -0.0041960863 * l_ - 0.7034186147 * m_ + 1.7076147010 * s_)


def from_oklch(lum: float, chroma: float, hue: float) -> str:
    """OKLCH -> sRGB hex, reducing chroma until the colour is inside the gamut."""
    lum = max(0.0, min(1.0, lum))
    for _ in range(24):
        rgb = _oklch_linear(lum, chroma, hue)
        if all(-0.0005 <= c <= 1.0005 for c in rgb):
            break
        chroma *= 0.9
    else:
        rgb = _oklch_linear(lum, 0.0, hue)
    return rgb_to_hex([_gamma(c) for c in rgb])


# ------------------------------------------------------------------- extraction
def extract_palette(data: bytes | None) -> dict | None:
    """Dominant / accent / secondary colours of a cover image.

    Returns None for missing or unreadable images.  "accent" is None for covers
    that are effectively greyscale; callers then use the theme's own accent."""
    if not data:
        return None
    try:
        with Image.open(io.BytesIO(data)) as img:
            img.draft("RGB", (SAMPLE_SIZE * 2, SAMPLE_SIZE * 2))
            if img.mode in ("RGBA", "LA", "PA") or "transparency" in img.info:
                rgba = img.convert("RGBA")
                flat = Image.new("RGBA", rgba.size, (0, 0, 0, 255))
                flat.alpha_composite(rgba)
                rgb = flat.convert("RGB")
            else:
                rgb = img.convert("RGB")
            rgb.thumbnail((SAMPLE_SIZE, SAMPLE_SIZE), Image.Resampling.BILINEAR)
            quantized = rgb.quantize(colors=8, method=Image.Quantize.MEDIANCUT)
            labels = np.asarray(quantized, dtype=np.int64).ravel()
            px = np.asarray(rgb, dtype=np.float64).reshape(-1, 3)
    except Exception as exc:
        log.info("Cover colour extraction failed: %s", exc)
        return None
    if not len(px):
        return None

    counts = np.bincount(labels)
    biggest = labels == int(counts.argmax())
    dominant = rgb_to_hex(px[biggest].mean(axis=0))

    hi, lo = px.max(axis=1), px.min(axis=1)
    chroma = hi - lo
    colorful = (chroma > 38) & (hi > 45)
    if colorful.mean() < MIN_COLORFUL:
        return {"dominant": dominant, "accent": None, "secondary": None}

    c = px[colorful]
    hi, chroma = hi[colorful], chroma[colorful]
    r, g, b = c[:, 0], c[:, 1], c[:, 2]
    hue = np.where(hi == r, ((g - b) / chroma) % 6.0,
                   np.where(hi == g, (b - r) / chroma + 2.0, (r - g) / chroma + 4.0)) / 6.0
    weight = (chroma / hi) * np.sqrt(hi / 255.0) * (chroma / 255.0)
    bins = np.minimum((hue * HUE_BINS).astype(np.int64), HUE_BINS - 1)
    hist = np.bincount(bins, weights=weight, minlength=HUE_BINS)
    smooth = hist + 0.5 * (np.roll(hist, 1) + np.roll(hist, -1))

    def bin_color(center: int) -> str:
        dist = np.abs(bins - center)
        near = np.minimum(dist, HUE_BINS - dist) <= 1
        w = weight[near]
        return rgb_to_hex((c[near] * w[:, None]).sum(axis=0) / max(w.sum(), 1e-9))

    best = int(smooth.argmax())
    accent = bin_color(best)
    ring = np.abs(np.arange(HUE_BINS) - best)
    far = np.minimum(ring, HUE_BINS - ring) >= 3
    candidates = np.where(far, smooth, 0.0)
    second = int(candidates.argmax())
    secondary = bin_color(second) if candidates[second] > 0.12 * smooth[best] else None
    return {"dominant": dominant, "accent": accent, "secondary": secondary}


_palettes: dict[str, dict | None] = {}


def cover_digest(data: bytes) -> str:
    return hashlib.sha1(data, usedforsecurity=False).hexdigest()


def palette_for(data: bytes, digest: str) -> dict | None:
    """extract_palette(), worked out once per picture."""
    if digest not in _palettes:
        if len(_palettes) >= 2000:
            _palettes.clear()
        _palettes[digest] = extract_palette(data)
    return _palettes.get(digest)


# ------------------------------------------------------------------- adaptation
def ensure_contrast(color: str, surfaces: list[str], minimum: float, dark: bool) -> str:
    """Shift lightness (lighter on dark themes, darker on light ones) until the
    colour reaches *minimum* contrast against every surface."""
    lum, chroma, hue = to_oklch(color)
    step = 0.012 if dark else -0.012
    result = from_oklch(lum, chroma, hue)
    for _ in range(84):
        if all(contrast(result, s) >= minimum for s in surfaces):
            return result
        lum += step
        if not 0.0 <= lum <= 1.0:
            break
        result = from_oklch(lum, chroma, hue)
    return "#ffffff" if dark else "#000000"


def text_on(color: str) -> str:
    """Black or white, whichever reads better on *color* (always >= 4.5:1)."""
    return "#000000" if contrast(color, "#000000") >= contrast(color, "#ffffff") else "#ffffff"


def _glow(color: str, dark: bool) -> str:
    """A wash colour that text can sit on: hue from the cover, fixed lightness."""
    _, chroma, hue = to_oklch(color)
    return from_oklch(0.35, min(chroma, 0.14), hue) if dark else from_oklch(0.88, min(chroma, 0.09), hue)


def derive_accents(palette: dict | None, theme: dict) -> dict:
    """Accent roles for *theme*; falls back to the theme accent without colour."""
    palette = palette or {}
    raw = palette.get("accent")
    if raw:
        second = palette.get("secondary") or palette.get("dominant") or raw
    else:
        raw, second = theme["theme_accent"], theme["theme_glow"]
    return dict(_derive(raw, second, tuple(theme[s] for s in SURFACES), bool(theme["dark"])))


@lru_cache(maxsize=128)
def _derive(raw: str, second: str, surfaces: tuple[str, ...], dark: bool) -> tuple:
    surf = list(surfaces)
    lum, chroma, hue = to_oklch(raw)
    if dark:
        # keep it luminous: cover colours are usually darker than a UI accent
        base = from_oklch(max(lum, 0.70), max(min(chroma, 0.20), min(0.10, chroma * 2)), hue)
    else:
        base = from_oklch(min(lum, 0.55), min(chroma, 0.20), hue)
    accent = ensure_contrast(base, surf, ACCENT_CONTRAST, dark)
    la, ca, ha = to_oklch(accent)
    if dark:    # very light accents (yellow, cyan) cannot go lighter without losing the hue
        lum2 = la + 0.08 if la < 0.80 else max(la, 0.90)
        chroma2 = ca * (0.85 if la < 0.80 else 0.65)
    else:
        lum2, chroma2 = la - 0.06, ca * 0.85
    accent2 = ensure_contrast(from_oklch(lum2, chroma2, ha), surf, TEXT_CONTRAST, dark)
    return (("accent", accent), ("accent2", accent2), ("hl_text", text_on(accent)),
            ("glow1", _glow(raw, dark)), ("glow2", _glow(second, dark)))
