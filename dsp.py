"""Studio DSP: parametric equalizer, sub-bass enhancer, stereo widener, crossfeed.

Pure numpy: nothing in here touches Qt or the audio device.

    preamp + trim -> equalizer -> sub-bass -> width -> crossfeed

Threads: configure() and set_rate() run on the GUI thread and only ever replace one
immutable _Target.  process() runs in the audio callback, owns all filter state and
moves its own copy of the parameters towards the target, so there is no lock to wait
for and no jump to hear:

  * parameters glide (GLIDE seconds), and while the filters change, each chunk is
    cross-faded from the old coefficients to the new ones
  * the master switch cross-fades between the untouched and the processed signal

Equalizer: neighbouring bands overlap, so a plain chain of filters overshoots what
the faders say (all bands at +6 dB gave +9 dB).  solve_gains() works out filter gains
whose sum hits every fader value, which makes fader, curve node and sound agree.
"""
from __future__ import annotations

import glob
import importlib.util
import logging
import math
import os
import sys
import types
from dataclasses import asdict, dataclass, replace
from functools import lru_cache
from typing import TYPE_CHECKING

from lazyload import lazy

if TYPE_CHECKING:
    import numpy as np
else:       # settings and presets need no numpy; the first DspChain loads it
    np = lazy("numpy")

KERNEL_DIR = "dsp_native"   # where build.bat puts the two scipy modules used below


def _load_kernel():
    """scipy's compiled filter loop without scipy: importing scipy.signal takes 0.7 s at
    every start and 70 MB on the disk, for this one function.

    The module asks for scipy._cyutility, a neighbour without dependencies, so both are
    loaded by file under a stand-in package that is taken away again afterwards."""
    import numpy  # noqa: F401  (the compiled module needs its C interface)
    if getattr(sys, "frozen", False):
        base = os.path.join(sys._MEIPASS, KERNEL_DIR)
        files = {"scipy._cyutility": "_cyutility*.pyd", "scipy.signal._sosfilt": "_sosfilt*.pyd"}
    else:
        spec = importlib.util.find_spec("scipy")
        if spec is None:
            raise ImportError("scipy is missing: pip install -r requirements.txt")
        base = os.path.dirname(spec.origin)
        files = {"scipy._cyutility": "_cyutility*.pyd", "scipy.signal._sosfilt": "signal/_sosfilt*.pyd"}
    if "scipy" in sys.modules:
        from scipy.signal import _sosfilt
        return _sosfilt._sosfilt
    loaded = {}
    for name in ("scipy", "scipy.signal"):
        loaded[name] = sys.modules[name] = types.ModuleType(name)
        loaded[name].__path__ = []
    try:
        for name, pattern in files.items():
            found = glob.glob(os.path.join(glob.escape(base), pattern))
            if found:       # versions of scipy before 1.16 have no _cyutility
                module_spec = importlib.util.spec_from_file_location(name, found[0])
                loaded[name] = sys.modules[name] = importlib.util.module_from_spec(module_spec)
                module_spec.loader.exec_module(loaded[name])
        return loaded["scipy.signal._sosfilt"]._sosfilt
    finally:
        for name in loaded:
            sys.modules.pop(name, None)


@lru_cache(maxsize=1)
def kernel():
    log = logging.getLogger(__name__)
    try:
        found = _load_kernel()
        log.info("Equalizer filter loaded")
        return found
    except Exception:
        if getattr(sys, "frozen", False):
            log.exception("The equalizer filter is missing from this build")
            raise
        from scipy.signal import _sosfilt       # another layout of scipy: slow, but it works
        return _sosfilt._sosfilt


def sosfilt(sos: np.ndarray, x: np.ndarray, zi: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Filter x (frames, 2) through the sections; zi has the shape (2, sections, 2)."""
    y = np.array(x.T, dtype=np.float64, order="C")
    zi = zi.copy()
    kernel()(sos, y, zi)
    return y.T, zi


# One fader, one node and one filter per entry: a new band only needs a line here
# (and a value in the presets below).
EQ_BANDS = [31, 63, 125, 250, 500, 1000, 2000, 4000, 8000, 12000, 16000]
LEGACY_BANDS = [31, 62, 125, 250, 500, 1000, 2000, 4000, 8000, 16000]      # up to version 2.0
N = len(EQ_BANDS)
MAX_DB = 12.0               # range of faders, preamp and trim
MAX_FILTER_DB = 24.0        # what a single filter may be asked for to get there
Q_MIN, Q_DEFAULT, Q_MAX = 0.70, 1.41, 4.0
GLIDE = 0.012               # time constant of parameter changes, seconds
SWITCH = 0.025              # length of the on/off cross-fade, seconds
CHUNK = 256                 # frames per parameter step while something changes


@dataclass(frozen=True)
class DspSettings:
    """Everything the equalizer panel controls.  A preset is one of these too;
    "enabled" and "trim" belong to the listener and stay out of presets."""
    enabled: bool = False
    preamp: float = 0.0                      # dB
    gains: tuple[float, ...] = (0.0,) * N    # dB, one per EQ_BANDS entry
    q: float = Q_DEFAULT
    sub_bass: float = 0.0                    # 0..100 %
    width: float = 100.0                     # 0 = mono, 100 = untouched, 200 %
    crossfeed: float = 0.0                   # 0..100 %
    trim: float = 0.0                        # dB, on top of ReplayGain

    @staticmethod
    def make(values: dict | None, **changes) -> "DspSettings":
        """From stored or foreign values: anything unusable becomes the default."""
        values = {**(values or {}), **changes}

        def number(key: str, lo: float, hi: float) -> float:
            default = getattr(DspSettings, key)
            try:
                v = float(values.get(key, default))
            except (TypeError, ValueError):
                return default
            return min(hi, max(lo, v)) if math.isfinite(v) else default

        return DspSettings(
            enabled=bool(values.get("enabled", False)), preamp=number("preamp", -MAX_DB, MAX_DB),
            gains=fit_gains(values.get("gains")), q=number("q", Q_MIN, Q_MAX),
            sub_bass=number("sub_bass", 0.0, 100.0), width=number("width", 0.0, 200.0),
            crossfeed=number("crossfeed", 0.0, 100.0), trim=number("trim", -MAX_DB, MAX_DB))

    def stored(self) -> dict:
        """JSON-friendly values without the master switch, which is its own setting."""
        out = asdict(self)
        del out["enabled"]
        out["gains"] = list(self.gains)
        return out

    def with_sound_of(self, preset: "DspSettings") -> "DspSettings":
        return replace(preset, enabled=self.enabled, trim=self.trim)

    def same_sound(self, other: "DspSettings") -> bool:
        a, b = self.with_sound_of(self), self.with_sound_of(other)
        return all(abs(x - y) < 0.051 for x, y in zip((a.preamp, *a.gains), (b.preamp, *b.gains))) \
            and abs(a.q - b.q) < 0.01 and all(abs(getattr(a, k) - getattr(b, k)) < 0.6
                                              for k in ("sub_bass", "width", "crossfeed"))


def fit_gains(gains) -> tuple[float, ...]:
    """Gains for EQ_BANDS.  Ten values come from a version before 3.0 and are carried
    over by frequency: 12 kHz did not exist and lies between 8 and 16 kHz."""
    try:
        values = [float(g) for g in gains or []]
    except (TypeError, ValueError):
        values = []
    values = [min(MAX_DB, max(-MAX_DB, g)) if math.isfinite(g) else 0.0 for g in values]
    if len(values) == len(LEGACY_BANDS) != N:
        values = values[:9] + [values[8] + (values[9] - values[8]) * math.log2(12 / 8)] + values[9:]
    values = (values + [0.0] * N)[:N]
    return tuple(round(float(v), 1) for v in values)


def _preset(preamp: float, gains: list[float], **more) -> DspSettings:
    return DspSettings(preamp=preamp, gains=fit_gains(gains), **more)


FLAT = "Audiophile Reference (Flat)"
PRO_PRESETS: dict[str, DspSettings] = {
    #                             31    63   125   250   500    1k    2k    4k    8k   12k   16k
    FLAT: _preset(0.0, [0.0] * N),
    "Studio Master": _preset(-2.0, [1.5, 1.5, 0.5, 0.0, -0.5, 0.0, 0.5, 1.0, 1.5, 2.0, 2.0],
                             sub_bass=10.0, width=108.0),
    "Harman Curve": _preset(-5.5, [5.5, 5.0, 3.0, 0.5, -0.5, 0.0, 0.5, 0.0, -1.0, -2.0, -2.5]),
    "Acoustic Clarity": _preset(-2.5, [-1.0, -0.5, 0.0, -1.0, -1.0, 0.5, 1.5, 2.5, 2.0, 2.0, 1.5], width=110.0),
    "Deep Bass": _preset(-6.0, [6.0, 5.5, 4.0, 1.5, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0], sub_bass=45.0),
    "Vocal Presence": _preset(-3.0, [-3.0, -2.0, -1.0, 0.0, 1.0, 2.0, 3.0, 2.5, 1.0, 0.0, 0.0]),
}
# the presets of version 2.0, ten bands
CLASSIC_PRESETS: dict[str, DspSettings] = {
    "Rock": _preset(-2.0, [5, 4, 3, 1, -1, -1, 1, 3, 4, 5]),
    "Pop": _preset(-1.0, [-1, 1, 3, 4, 3, 0, -1, -1, 1, 2]),
    "Jazz": _preset(-1.0, [3, 2, 1, 2, -1, -1, 0, 1, 2, 3]),
    "Classical": _preset(-1.0, [4, 3, 2, 1, -1, -1, 0, 2, 3, 4]),
    "Bass Boost": _preset(-4.0, [7, 6, 5, 3, 1, 0, 0, 0, 0, 0]),
    "Vocal": _preset(-2.0, [-2, -2, -1, 1, 3, 4, 4, 2, 0, -1]),
}
EQ_PRESETS: dict[str, DspSettings] = {**PRO_PRESETS, **CLASSIC_PRESETS}
RENAMED_PRESETS = {"Flat": FLAT}


# ------------------------------------------------------------------ stored settings
def load_settings(db) -> DspSettings:
    """From the database; before version 3.0 there were only a preamp and ten gains."""
    values = db.get("dsp") or {"preamp": db.get("eq_preamp"), "gains": db.get("eq_gains")}
    return DspSettings.make(values, enabled=bool(db.get("eq_enabled")))


def store_settings(db, settings: DspSettings, preset: str) -> None:
    db.set_many({"eq_enabled": settings.enabled, "dsp": settings.stored(), "eq_preset": preset})


def saved_presets(db) -> dict[str, DspSettings]:
    """The user's own presets."""
    return {name: DspSettings.make(values) for name, values in db.eq_presets().items()}


def save_preset(db, name: str, settings: DspSettings) -> None:
    values = settings.stored()
    del values["trim"]          # belongs to the listener, not to the preset
    db.save_eq_preset(name, values)


def use_preset(db, name: str) -> DspSettings | None:
    """Switch the DSP on with a built-in or saved preset and store that."""
    preset = saved_presets(db).get(name) or EQ_PRESETS.get(name)
    if preset is None:
        return None
    settings = replace(load_settings(db).with_sound_of(preset), enabled=True)
    store_settings(db, settings, name)
    return settings


# ------------------------------------------------------------------ filter design
class _Bands:
    """What does not depend on the gains: filter frequencies, widths and a table of
    the unit circle at the band centres.  One per sample rate."""

    def __init__(self, rate: int):
        self.rate = rate
        f = np.asarray(EQ_BANDS, dtype=np.float64)
        self.active = f < rate * 0.45          # a 32 kHz device has no 16 kHz band
        centre = np.minimum(f, rate * 0.45)
        octaves = np.log2(f)
        gap = np.diff(octaves)
        # relative width: bands that stand closer than an octave have to be narrower
        near = np.sqrt(np.concatenate((gap[:1], gap)) * np.concatenate((gap, gap[-1:])))
        self.q_scale = 1.0 / near
        self.freq = centre.copy()
        self.freq[0] = math.sqrt(f[0] * f[1])                       # shelves: the corner lies between
        self.low = np.arange(N) == 0                                # the last two bands
        self.high = np.arange(N) == N - 1
        self.freq[-1] = min(math.sqrt(f[-2] * f[-1]), rate * 0.45)
        w = 2.0 * np.pi * self.freq / rate
        self.cos, self.sin = np.cos(w), np.sin(w)
        self.centres = unit_circle(centre, rate)

    def sections(self, gains: np.ndarray, q: float) -> np.ndarray:
        """Second-order sections (RBJ cookbook), one row per band."""
        a = 10.0 ** (np.where(self.active, gains, 0.0) / 40.0)
        cos, sin = self.cos, self.sin
        alpha = sin / (2.0 * q * self.q_scale)
        b0, b1, b2 = 1.0 + alpha * a, -2.0 * cos, 1.0 - alpha * a
        a0, a1, a2 = 1.0 + alpha / a, -2.0 * cos, 1.0 - alpha / a
        out = np.stack((b0, b1, b2, a0, a1, a2), axis=1)
        for i, sign in ((0, 1.0), (N - 1, -1.0)):
            g, c, s = a[i], cos[i] * sign, 2.0 * math.sqrt(a[i]) * sin[i] * math.sqrt(0.5)
            up, down = g + 1.0, g - 1.0
            out[i] = (g * (up - down * c + s), 2.0 * g * (down - up * c) * sign, g * (up - down * c - s),
                      up + down * c + s, -2.0 * (down + up * c) * sign, up + down * c - s)
        return out / out[:, 3:4]


@lru_cache(maxsize=8)
def _bands(rate: int) -> _Bands:
    return _Bands(rate)


def unit_circle(freqs: np.ndarray, rate: int) -> np.ndarray:
    """(z^-1, z^-2) for response_db()."""
    z = np.exp(-2j * np.pi * np.asarray(freqs, dtype=np.float64) / rate)
    return np.stack((z, z * z))


def response_db(sos: np.ndarray, circle: np.ndarray) -> np.ndarray:
    """dB of every section at every frequency, shape (sections, frequencies)."""
    z1, z2 = circle
    num = sos[:, 0:1] + sos[:, 1:2] * z1 + sos[:, 2:3] * z2
    den = 1.0 + sos[:, 4:5] * z1 + sos[:, 5:6] * z2
    return 20.0 * np.log10(np.maximum(np.abs(num) / np.abs(den), 1e-9))


@lru_cache(maxsize=64)
def solve_gains(wanted: tuple[float, ...], q: float, rate: int) -> tuple[float, ...]:
    """Filter gains whose combined response meets *wanted* at the band centres."""
    bands = _bands(rate)
    on = bands.active
    target = np.where(on, wanted, 0.0)
    gains = target.copy()
    if not target.any():
        return tuple(gains)
    best, best_error = gains, math.inf
    for _ in range(8):
        each = response_db(bands.sections(gains, q), bands.centres)
        error = np.where(on, target - each.sum(axis=0), 0.0)
        worst = float(np.abs(error).max())
        if worst < best_error:
            best, best_error = gains, worst
        if worst < 0.03:
            break
        # dB at each centre per dB of filter gain, measured at the present gains
        probe = np.where(np.abs(gains) < 1.0, np.where(gains < 0, -1.0, 1.0), gains)
        slope = (response_db(bands.sections(probe, q), bands.centres) / probe[:, None])[np.ix_(on, on)].T
        step = np.zeros(N)
        # a little damping: very wide bands can hardly be told apart
        step[on] = np.linalg.solve(slope.T @ slope + 1e-3 * np.eye(int(on.sum())), slope.T @ error[on])
        gains = np.clip(gains + step, -MAX_FILTER_DB, MAX_FILTER_DB)
    return tuple(float(g) for g in best)


def equalizer_curve(settings: DspSettings, freqs: np.ndarray, rate: int) -> np.ndarray:
    """What the equalizer really does at *freqs*, in dB (without preamp and trim)."""
    sos = _bands(rate).sections(np.asarray(solve_gains(settings.gains, settings.q, rate)), settings.q)
    return response_db(sos, unit_circle(np.minimum(freqs, rate * 0.499), rate)).sum(axis=0)


def _butter(freq: float, rate: int, high: bool = False) -> np.ndarray:
    """Second-order Butterworth low-pass or high-pass."""
    w = 2.0 * math.pi * min(freq, rate * 0.45) / rate
    c, alpha = math.cos(w), math.sin(w) * math.sqrt(0.5)
    b = (1.0 + c) / 2.0 if high else (1.0 - c) / 2.0
    return np.array([[b, -2.0 * b if high else 2.0 * b, b, 1.0 + alpha, -2.0 * c, 1.0 - alpha]]) / (1.0 + alpha)


def _one_pole(freq: float, rate: int) -> np.ndarray:
    k = math.exp(-2.0 * math.pi * freq / rate)
    return np.array([[1.0 - k, 0.0, 0.0, 1.0, -k, 0.0]])


# --------------------------------------------------------------------- the chain
class _Target:
    """Where the parameters are heading.  Immutable; replaced as a whole."""
    __slots__ = ("rate", "enabled", "values")

    def __init__(self, settings: DspSettings, rate: int):
        self.rate = rate
        self.enabled = settings.enabled
        self.values = np.array([settings.preamp + settings.trim, settings.sub_bass / 100.0,
                                settings.width / 100.0, settings.crossfeed / 100.0, math.log2(settings.q),
                                *solve_gains(settings.gains, settings.q, rate)])


PRE, SUB, WIDTH, FEED, LOGQ, GAINS = 0, 1, 2, 3, 4, 5      # places in _Target.values
NEUTRAL = {PRE: 0.0, SUB: 0.0, WIDTH: 1.0, FEED: 0.0}
BIAS = 0.4                                                  # makes the bass saturation asymmetric: even harmonics


class DspChain:
    def __init__(self) -> None:
        kernel()        # not in the audio callback
        self.settings = DspSettings()
        self.rate = 48000
        self._target = _Target(self.settings, self.rate)
        self._restart = True
        # --- from here on only the audio callback
        self._rate = 0
        self._now = self._target.values
        self._wet = 0.0
        self._reset_state()

    # ------------------------------------------------------------- GUI thread
    def configure(self, settings: DspSettings) -> None:
        self.settings = settings
        self._target = _Target(settings, self.rate)

    def set_rate(self, rate: int) -> None:
        self.rate = int(rate)
        self._target = _Target(self.settings, self.rate)

    def reset(self) -> None:
        """Forget the sound of the previous track.  Any thread."""
        self._restart = True

    # --------------------------------------------------------- audio callback
    def _reset_state(self) -> None:
        self._eq_zi = np.zeros((2, N, 2))
        self._low_zi = np.zeros((2, 1, 2))
        self._warm_zi = np.zeros((2, 2, 2))
        self._feed_zi = np.zeros((2, 1, 2))
        self._feed_tail = np.zeros((self._delay, 2)) if self._rate else np.zeros((0, 2))

    def _set_rate(self, rate: int) -> None:
        self._rate = rate
        self._delay = max(1, int(rate * 0.00028))          # sound needs this long around the head
        self._low = _butter(95.0, rate)
        self._warm = np.vstack((_butter(25.0, rate, high=True), _butter(260.0, rate)))
        self._feed = _one_pole(700.0, rate)
        self._sos_for: np.ndarray | None = None

    def process(self, block: np.ndarray) -> np.ndarray:
        target = self._target
        n = len(block)
        if n == 0 or (not target.enabled and self._wet == 0.0):
            return block
        if target.rate != self._rate:
            self._set_rate(target.rate)
            self._restart = True
        if self._restart or self._wet == 0.0:       # nothing of it is audible yet: start at the goal
            self._restart = False
            self._now = target.values
            self._sos_for = None
            self._reset_state()
        dry = block.astype(np.float64)
        wet = np.empty_like(dry)
        pos = 0
        while pos < n:
            end = min(n, pos + CHUNK) if self._now is not target.values else n
            wet[pos:end] = self._chunk(dry[pos:end], target.values)
            pos = end
        goal = 1.0 if target.enabled else 0.0
        if self._wet != goal:
            ramp = self._wet + np.arange(1, n + 1) * ((1.0 if goal else -1.0) / (SWITCH * self._rate))
            ramp = np.clip(ramp, 0.0, 1.0)[:, None]
            wet = dry + (wet - dry) * ramp
            self._wet = float(ramp[-1, 0])
        return wet.astype(np.float32)

    def _chunk(self, x: np.ndarray, goal: np.ndarray) -> np.ndarray:
        n = len(x)
        old = self._now
        if old is goal:
            new = old
        else:
            new = old + (goal - old) * (1.0 - math.exp(-n / (GLIDE * self._rate)))
            if np.abs(goal - new).max() < 0.002:
                new = goal
            self._now = new

        def ramp(i: int):
            """Parameter i over this chunk: a number, or a column while it moves."""
            if old[i] == new[i]:
                return new[i]
            return (old[i] + (new[i] - old[i]) * np.arange(1, n + 1) / n)[:, None]

        def used(i: int) -> bool:
            return old[i] != NEUTRAL[i] or new[i] != NEUTRAL[i]

        if used(PRE):
            x = x * 10.0 ** (ramp(PRE) / 20.0)
        x = self._equalize(x, old, new)
        if used(SUB):
            low, self._low_zi = sosfilt(self._low, x, self._low_zi)
            warm, self._warm_zi = sosfilt(self._warm, (np.tanh(3.0 * low + BIAS) - math.tanh(BIAS)) / 3.0,
                                          self._warm_zi)
            x = x + ramp(SUB) * (0.55 * low + 0.9 * warm)
        if used(WIDTH):
            mid = x.mean(axis=1, keepdims=True)
            x = mid + (x - mid) * ramp(WIDTH)
        if used(FEED):
            low, self._feed_zi = sosfilt(self._feed, x, self._feed_zi)
            line = np.concatenate((self._feed_tail, low[:, ::-1]))      # the other ear, a little later
            self._feed_tail = line[n:]
            # what is added on one side is taken away on the other: the balance of a
            # centred voice does not change
            x = x + 0.42 * ramp(FEED) * (line[:n] - low)
        return x

    def _equalize(self, x: np.ndarray, old: np.ndarray, new: np.ndarray) -> np.ndarray:
        bands = _bands(self._rate)
        if self._sos_for is None:
            self._sos, self._sos_for = bands.sections(old[GAINS:], 2.0 ** old[LOGQ]), old
            self._flat = not old[GAINS:].any()
        if self._sos_for is not new and not np.array_equal(self._sos_for[LOGQ:], new[LOGQ:]):
            sos = bands.sections(new[GAINS:], 2.0 ** new[LOGQ])
            before, _ = sosfilt(self._sos, x, self._eq_zi)
            after, self._eq_zi = sosfilt(sos, x, self._eq_zi)
            self._sos, self._sos_for = sos, new
            self._flat = not new[GAINS:].any()
            return before + (after - before) * (np.arange(1, len(x) + 1) / len(x))[:, None]
        self._sos_for = new
        if self._flat:              # unity filters: the state dies out, the signal is unchanged
            if self._eq_zi.any():
                self._eq_zi = np.zeros_like(self._eq_zi)
            return x
        y, self._eq_zi = sosfilt(self._sos, x, self._eq_zi)
        return y
