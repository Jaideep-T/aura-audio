"""AURA AUDIO engine.

Pipeline:  PyAV (FFmpeg) decoder thread  ->  float32 stereo blocks queue
           ->  sounddevice (PortAudio) callback: DSP chain (dsp.py),
               volume / fade ramps, clipping guard, scope capture.

Features: gapless playback, equal-power crossfade, fade on pause/stop,
ReplayGain (per-item gain supplied by the caller), seek, internet streams,
selectable output device, FFT spectrum / scope data for the visualizer and
off-thread waveform analysis for the seek bar.

Threading rules:
  * The PortAudio callback never touches Qt.  It only appends events to a
    deque which a QTimer (main thread) drains and turns into Qt signals.
  * The decoder thread owns all Source objects.  The main thread talks to
    it through a command queue.  A generation counter discards blocks that
    were produced for a play/seek request that has since been superseded.
  * Devices (opening, moving, restarting PortAudio) belong to the main thread.
"""
from __future__ import annotations

import collections
import logging
import math
import os
import queue
import re
import threading
import time
from typing import TYPE_CHECKING

from PySide6.QtCore import QObject, QTimer, Signal

import audio_devices
from dsp import DspChain, DspSettings
from lazyload import lazy
from playlist_io import is_url, log_name

if TYPE_CHECKING:
    import av
    import numpy as np
    import sounddevice as sd
else:       # loaded by warm_up() once the window is on screen, or by the first track
    av, np, sd = lazy("av"), lazy("numpy"), lazy("sounddevice")

log = logging.getLogger(__name__)

BLOCK = 2048
BUFFER_SECONDS = 0.6
SCOPE_SIZE = 4096
USER_AGENT = "AuraAudio/3.0"
MAX_GAIN_DB = 24.0
POLL_ACTIVE_MS, POLL_IDLE_MS = 33, 250
POLL_START_MS = 6           # between a click on a track and its first sample
# Sound the device holds in advance, in seconds: the delay between a click and the
# speakers, and the longest pause the callback survives without a gap in the music.
# The longest wait for the interpreter lock was about 30 ms (48 ms with Python's own
# switch interval, see main.py); with a 22 ms buffer the music had gaps under load.
LATENCY, SAFE_LATENCY = 0.05, 0.20
DROPOUT_WINDOW = 600.0      # three dropouts within this time switch to SAFE_LATENCY
FOLLOW_SECONDS = 0.1        # how often a playing engine looks whether Windows uses another output
RETRY_SECONDS = 0.25        # without any output: try again this often, ...
GIVE_UP_SECONDS = 5.0       # ... and pause after this time


def _clean(exc: Exception) -> str:
    """Error text without URL queries (FFmpeg repeats the full stream URL)."""
    return re.sub(r"(\w+://[^\s?'\"]+)\?[^\s'\"]*", r"\1", str(exc))


# --------------------------------------------------------------------- source
class Source:
    """Decodes one item to float32 stereo at the engine rate."""

    def __init__(self, item: dict, rate: int):
        self.item = item
        self.rate = rate
        path = item["path"]
        self.remote = is_url(path)
        options = {}
        if self.remote:
            options = {"user_agent": USER_AGENT, "reconnect": "1", "reconnect_streamed": "1",
                       "reconnect_delay_max": "5", "rw_timeout": "20000000"}
        self.container = av.open(path, mode="r", options=options, timeout=(15.0, 30.0))
        try:
            self._setup(item)
        except Exception:
            self.container.close()
            raise

    def _setup(self, item: dict) -> None:
        if not self.container.streams.audio:
            raise RuntimeError("No audio stream found")
        self.stream = self.container.streams.audio[0]
        duration = 0.0
        if self.container.duration:
            duration = self.container.duration / 1_000_000.0
        elif self.stream.duration and self.stream.time_base:
            duration = float(self.stream.duration * self.stream.time_base)
        if duration <= 0 or (self.remote and item.get("duration")):
            duration = float(item.get("duration") or duration or 0.0)
        self.duration = duration
        if duration > 0 and not item.get("duration"):
            item["duration"] = duration
        self.live = self.remote and duration <= 0
        gain_db = float(item.get("gain_db") or 0.0)
        if not math.isfinite(gain_db):
            gain_db = 0.0
        self.gain = 10 ** (max(-60.0, min(MAX_GAIN_DB, gain_db)) / 20.0)
        self.decoded = 0          # frames produced so far; 0 at EOF means a broken file
        self.pos = 0.0
        self.eof = False
        self._chunks: list[np.ndarray] = []
        self._buffered = 0
        self._skip_to: float | None = None
        self._new_resampler()
        self._demux = self.container.demux(self.stream)

    def _new_resampler(self) -> None:
        self.resampler = av.AudioResampler(format="flt", layout="stereo", rate=self.rate)

    @property
    def exhausted(self) -> bool:
        return self.eof and self._buffered == 0

    def _add(self, frames) -> None:
        if frames is None:
            return
        if not isinstance(frames, (list, tuple)):
            frames = [frames]
        for f in frames:
            arr = f.to_ndarray()
            if f.format.is_planar:
                arr = arr.T
            else:
                arr = arr.reshape(-1, 2)
            arr = np.ascontiguousarray(arr, dtype=np.float32)
            if len(arr):
                # Broken float files can hold NaN/inf, which would poison the
                # EQ filter state and every later block.
                if not np.isfinite(arr).all():
                    arr = np.nan_to_num(arr, nan=0.0, posinf=1.0, neginf=-1.0)
                self._chunks.append(arr)
                self._buffered += len(arr)
                self.decoded += len(arr)

    def _flush_resampler(self) -> None:
        try:
            self._add(self.resampler.resample(None))
        except Exception:
            pass

    def _decode_more(self) -> None:
        try:
            packet = next(self._demux)
        except StopIteration:
            self._flush_resampler()
            self.eof = True
            return
        except Exception as exc:
            log.warning("Read error in %s: %s", log_name(self.item["path"]), _clean(exc))
            self._flush_resampler()
            self.eof = True
            return
        try:
            frames = packet.decode()
        except Exception as exc:
            log.debug("Decode error (skipped packet): %s", exc)
            return
        for frame in frames:
            if self._skip_to is not None:
                t = frame.time
                if t is not None and frame.sample_rate:
                    end = t + frame.samples / float(frame.sample_rate)
                    if end <= self._skip_to:
                        continue
                    self.pos = max(0.0, float(t))
                self._skip_to = None
            try:
                self._add(self.resampler.resample(frame))
            except Exception as exc:
                log.debug("Resample error: %s", exc)

    def read(self, n: int) -> np.ndarray:
        while self._buffered < n and not self.eof:
            self._decode_more()
        if not self._chunks:
            return np.zeros((0, 2), dtype=np.float32)
        data = self._chunks[0] if len(self._chunks) == 1 else np.concatenate(self._chunks)
        out, rest = data[:n], data[n:]
        self._chunks = [rest] if len(rest) else []
        self._buffered = len(rest)
        self.pos += len(out) / float(self.rate)
        if self.gain != 1.0:
            out = out * self.gain
        return out

    def prime(self) -> None:
        """Decode the first block so unplayable files fail here, not mid-queue."""
        while self._buffered < BLOCK and not self.eof:
            self._decode_more()
        if self.decoded == 0:
            raise RuntimeError("File is empty or contains no decodable audio")

    def seek(self, seconds: float, rate: int | None = None) -> None:
        """Go on at *seconds*, and at another sample rate if the output has changed."""
        if rate is not None and rate != self.rate:
            self.rate = rate
            self._drop_decoded()        # also where seeking is not possible: wrong speed otherwise
        if self.live:
            return
        seconds = max(0.0, float(seconds))
        try:
            self.container.seek(int(seconds * 1_000_000), any_frame=False, backward=True)
        except Exception as exc:
            log.warning("Seek failed: %s", exc)
            return
        self._drop_decoded()
        self.eof = False
        self._demux = self.container.demux(self.stream)
        self.pos = seconds
        self._skip_to = seconds

    def _drop_decoded(self) -> None:
        self._chunks = []
        self._buffered = 0
        self._new_resampler()

    def close(self) -> None:
        try:
            self.container.close()
        except Exception:
            pass


class _Block:
    __slots__ = ("arr", "item", "pos", "off")

    def __init__(self, arr, item, pos):
        self.arr = arr
        self.item = item
        self.pos = pos
        self.off = 0


# ------------------------------------------------------------------- waveform
def analyze_waveform(path: str, buckets: int = 400, cancelled=lambda: False,
                     max_seconds: float = 2700.0) -> bytes | None:
    """Loudness outline of a local file as *buckets* bytes (0..255).

    Runs in a worker thread.  Returns None when cancelled, for very long files
    and for anything that cannot be decoded; the seek bar then stays flat."""
    if is_url(path):
        return None
    levels: list[float] = []
    weights: list[int] = []
    try:
        with av.open(path, mode="r") as container:
            if not container.streams.audio:
                return None
            if container.duration and container.duration / 1_000_000.0 > max_seconds:
                return None
            stream = container.streams.audio[0]
            stream.thread_type = "AUTO"
            for packet in container.demux(stream):
                try:
                    frames = packet.decode()
                except Exception:
                    continue
                for frame in frames:
                    arr = frame.to_ndarray()
                    if arr.dtype.kind in "iu":
                        info = np.iinfo(arr.dtype)
                        x = arr.astype(np.float32)
                        x = (x - 128.0) / 128.0 if arr.dtype.kind == "u" else x / float(info.max)
                    else:
                        x = arr.astype(np.float32, copy=False)
                    rms = float(np.sqrt(np.mean(np.square(x)))) if x.size else 0.0
                    levels.append(rms if math.isfinite(rms) else 0.0)
                    weights.append(frame.samples)
                if len(levels) % 64 == 0 and cancelled():
                    return None
    except Exception as exc:
        log.info("No waveform for %s: %s", path, exc)
        return None
    if not levels or sum(weights) == 0:
        return None
    pos = np.cumsum(np.asarray(weights, dtype=np.float64))
    pos = (pos - np.asarray(weights) / 2.0) / pos[-1] * buckets
    idx = np.minimum(pos.astype(np.int64), buckets - 1)
    out = np.zeros(buckets, dtype=np.float32)
    np.maximum.at(out, idx, np.asarray(levels, dtype=np.float32))
    filled = np.flatnonzero(np.bincount(idx, minlength=buckets))
    out = np.interp(np.arange(buckets), filled, out[filled])     # short files leave gaps
    peak = float(out.max())
    if peak <= 1e-6:
        return bytes(buckets)
    return (np.power(out / peak, 0.85) * 255.0).astype(np.uint8).tobytes()


# --------------------------------------------------------------------- engine
class AudioEngine(QObject):
    stateChanged = Signal(str)            # "playing" | "paused" | "stopped"
    trackStarted = Signal(object)         # item dict actually reaching the speakers
    positionChanged = Signal(float, float)
    nextNeeded = Signal()                 # caller must answer with queue_next()
    playbackFinished = Signal()
    playFailed = Signal(object, str)
    outputsChanged = Signal()             # other devices, or another one is in use
    error = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.dsp_settings = DspSettings()
        self._dsp: DspChain | None = None       # from the first time the output is opened
        self.volume = 0.5
        self.muted = False
        self.crossfade = 0.0
        self.fade_ms = 300
        self.device_name = ""             # label of the chosen output; "" follows Windows
        self._device_id = ""              # its endpoint id
        self.rate = 48000
        self._stream: sd.OutputStream | None = None
        self._state = "stopped"

        self._lock = threading.Lock()
        self._blocks: collections.deque[_Block] = collections.deque()
        self._buffered = 0
        self._gen = 0
        self._events: collections.deque = collections.deque()
        self._cmds: queue.Queue = queue.Queue()

        self._playing_item: dict | None = None
        self._play_pos = 0.0
        self._paused = False
        self._pause_when_silent = False
        self._fade_cur = 0.0
        self._fade_target = 1.0
        self._ramp_frames = 1
        self._gain_cur = 0.0
        self._stop_token = 0
        self._last_emitted: tuple | None = None
        self._scope: np.ndarray | None = None   # None = silence
        self._spec_cache: dict[tuple[int, int], tuple] = {}
        self._callback_errors = 0
        self._last_callback = 0.0
        self._media = None                # QMediaDevices, from warm_up() on
        self._endpoint = ""               # id of the output that is open, "" = unknown
        self._wanted = ""                 # what _want() said when it was opened
        self._looked_at = 0.0             # last look at the default output
        self._stale = False               # PortAudio has not seen the latest devices
        self._lost_at: float | None = None      # playing without an output since then
        self._retry_at = 0.0
        self._reopened: collections.deque[float] = collections.deque(maxlen=3)      # outputs that died
        self._latency = LATENCY
        self._held = 1.0              # seconds the open stream really buffers
        self._dropouts: collections.deque[float] = collections.deque(maxlen=3)      # times of the last ones

        # decoder-thread state
        self._cur: Source | None = None
        self._local_gen = 0
        self._next_item: dict | None = None
        self._next_src: Source | None = None
        self._next_requested = False
        self._next_answered = False
        self._opening: dict | None = None
        self._open_results: collections.deque = collections.deque()
        self._eof_wait_since: float | None = None
        self._xfading = False
        self._quit = False

        self._thread = threading.Thread(target=self._producer, name="Aura-decoder", daemon=True)
        self._thread.start()
        self._timer = QTimer(self)
        self._timer.setInterval(POLL_IDLE_MS)
        self._timer.timeout.connect(self._poll)
        self._timer.start()

    # ------------------------------------------------------------ devices
    def warm_up(self) -> None:
        """Load PortAudio, so that the first click on a track does not wait for it, and
        watch the devices from now on.  GUI thread only: PortAudio keeps COM objects that
        belong to the thread it starts in."""
        try:
            sd.query_hostapis()
        except Exception:
            log.warning("The audio system is not available", exc_info=True)
        if self._media is None:
            try:
                self._media = audio_devices.watcher(self)
                self._media.audioOutputsChanged.connect(self._devices_changed)
            except Exception:
                log.warning("Changes of the audio outputs are not reported", exc_info=True)
        self.outputsChanged.emit()

    @staticmethod
    def outputs() -> list[audio_devices.Output]:
        """The outputs to choose from."""
        return audio_devices.outputs()

    def chosen_output(self) -> audio_devices.Output | None:
        """The output the user has picked, while it is connected."""
        if not self.device_name:
            return None
        found = self.outputs()
        return next((o for o in found if o.endpoint == self._device_id),
                    next((o for o in found if o.label == self.device_name), None))

    def _is_legacy(self) -> bool:
        """Version 3.0 could also store outputs of the older Windows interfaces."""
        return bool(self.device_name) and not self._device_id \
            and not self.device_name.endswith(f"[{audio_devices.WASAPI}]")

    def _want(self) -> str:
        """Where the sound belongs: the chosen output, or the one Windows uses as long as
        none is chosen or the chosen one is not connected."""
        if self._is_legacy():
            return self.device_name
        chosen = self.chosen_output()
        return chosen.endpoint if chosen is not None else audio_devices.default_endpoint()

    def output_name(self) -> str:
        """Name of the output that plays, or would play.  "" if there is none."""
        endpoint = self._endpoint if self._stream is not None and self._endpoint else self._want()
        if endpoint == self.device_name:
            return endpoint
        return next((o.name for o in self.outputs() if o.endpoint == endpoint), "")

    def set_device(self, label: str, endpoint: str = "") -> None:
        """Choose an output (an Output's label and id); "" follows Windows.  The music
        goes on there, at the same position."""
        if (label, endpoint) == (self.device_name, self._device_id):
            return
        self.device_name, self._device_id = label, endpoint
        self._retry_at = 0.0
        self._follow()
        self.outputsChanged.emit()

    def refresh_outputs(self) -> None:
        """Look at the devices again because the user asks for it."""
        if self._media is None:         # the list comes from PortAudio, which has to be restarted
            self._stale = True
            if self._stream is not None:
                self._move_output()
            else:
                self._restart_portaudio()
        self._devices_changed()

    def _devices_changed(self) -> None:
        self._stale = True
        self._retry_at = 0.0
        if self._endpoint and self._endpoint != self._want():
            self._wanted = ""           # it may work now, even if it did not before
        self._follow()
        self.outputsChanged.emit()

    def _follow(self) -> None:
        """Move the sound if it belongs to another output by now."""
        self._looked_at = time.perf_counter()
        if self._stream is None:
            return
        want = self._want()
        if want and want != self._wanted:
            self._move_output()
            self.outputsChanged.emit()

    def _move_output(self) -> None:
        """Close the output and go on with the one _want() names.

        Only the stream is replaced.  The decoder keeps the track, the position and the
        next track, and the blocks it has ready are the first the new output plays."""
        began = time.perf_counter()
        self._close_stream()
        self._fade_cur = self._gain_cur = 0.0       # the new stream starts silent, without a click
        if self._state == "paused":
            self._paused, self._pause_when_silent = True, False
        if self._state != "playing":
            return                      # resume() or play() opens the output
        self._ramp_frames = max(1, int(self.rate * 0.015))
        if self._ensure_stream(quiet=True):
            log.info("Output moved at %.3f s in %.0f ms", self._play_pos, (time.perf_counter() - began) * 1000)
        else:
            self._lost_at = time.perf_counter()     # _check_stream() keeps trying
            self._retry_at = self._lost_at + RETRY_SECONDS

    def configure_dsp(self, settings: DspSettings) -> None:
        """Equalizer and effects.  Heard at once, without a click."""
        self.dsp_settings = settings
        if self._dsp is not None:
            self._dsp.configure(settings)

    def _ensure_stream(self, quiet: bool = False) -> bool:
        """Open the output if there is none.  *quiet*: the caller deals with a failure."""
        if self._stream is not None:
            return True
        if self._dsp is None:
            self._dsp = DspChain()
            self._dsp.configure(self.dsp_settings)
        want = self._want()
        restarted = self._stale
        if not restarted and not self._is_legacy() and want and want not in audio_devices.endpoints():
            restarted = True            # plugged in after PortAudio was started
        if restarted:
            self._restart_portaudio()
        error = self._open_output(want)
        if error is not None and not restarted:         # its device list or a sample rate may be out of date
            self._restart_portaudio()
            error = self._open_output(want)
        if error is None:
            self._wanted = want
            self._lost_at = None
            return True
        log.log(logging.INFO if quiet else logging.ERROR, "Could not open audio output: %s", error)
        if not quiet:
            self.error.emit(f"Could not open audio output: {error}")
        return False

    def _restart_portaudio(self) -> None:
        self._stale = False
        audio_devices.restart()

    def _open_output(self, want: str) -> Exception | None:
        """Open the output *want*, or else the default one.  None if that worked."""
        known = audio_devices.endpoints()
        first = audio_devices.labelled_index(want) if self._is_legacy() else known.get(want)
        default = known.get(audio_devices.default_endpoint(), audio_devices.default_index())
        tries: list[int | None] = [dev for dev in dict.fromkeys([first, default]) if dev is not None]
        if not tries or not self.device_name:
            tries.append(None)          # what PortAudio takes by itself: the old MME interface
        error: Exception = RuntimeError("No audio output found")
        for dev in tries:
            try:
                info = sd.query_devices(dev, "output") if dev is not None else sd.query_devices(kind="output")
                name, preferred = info["name"], int(info["default_samplerate"])
                least = float(info["default_low_output_latency"])
            except Exception:
                log.debug("No device %s", dev, exc_info=True)
                continue
            for rate in dict.fromkeys([preferred, 48000, 44100]):
                try:
                    self._use_rate(rate)        # before the first callback
                    stream = sd.OutputStream(samplerate=rate, channels=2, dtype="float32", device=dev,
                                             callback=self._callback, latency=max(self._latency, least))
                    self._last_callback = time.perf_counter()
                    stream.start()
                except Exception as exc:
                    error = exc
                    continue
                self._last_callback = time.perf_counter()
                self._held = max(0.02, float(stream.latency))
                self._stream = stream
                self._endpoint = next((e for e, index in known.items() if index == dev), "")
                log.info("Audio output: %s, %d Hz, %.0f ms", name, rate, self._held * 1000)
                if self.device_name and first is not None and dev != first:
                    self.error.emit(f"The chosen audio output could not be opened; playing on {name}")
                return None
        return error

    def _use_rate(self, rate: int) -> None:
        """Sample rate of the output that is about to open.  What was decoded for another
        one would play at the wrong speed: it is dropped and decoded again."""
        self._dsp.set_rate(rate)
        if rate == self.rate:
            return
        self.rate = rate
        self._ramp_frames = max(1, int(rate * 0.015))
        if self._state != "stopped":
            self._send_position(self._play_pos)

    def _close_stream(self, drain: bool = False) -> None:
        """drain=True plays what the device still holds (natural end of a track)."""
        stream, self._stream = self._stream, None
        if stream is not None:
            try:
                stream.stop() if drain else stream.abort()
            except Exception:
                log.debug("Stopping the stream failed", exc_info=True)
            try:
                stream.close()
            except Exception:
                log.debug("Closing the stream failed", exc_info=True)

    def _check_stream(self) -> None:
        """Keep a playing engine on the right output: Windows may use another one by now,
        or the device is gone (unplugged, switched off, driver restart)."""
        if self._state != "playing":
            return
        now = time.perf_counter()
        if self._stream is None:
            if now >= self._retry_at:
                if self._ensure_stream(quiet=True):
                    self.outputsChanged.emit()
                elif now - (self._lost_at or now) > GIVE_UP_SECONDS:
                    self._give_up("There is no audio output. Playback is paused.")
                else:
                    self._lost_at = self._lost_at or now
                    self._stale = True
                    self._retry_at = time.perf_counter() + RETRY_SECONDS
            return
        try:      # some drivers stay "active" but never call back again
            alive = self._stream.active and now - self._last_callback < 4.0
        except Exception:
            alive = False
        if alive:
            if now - self._looked_at >= FOLLOW_SECONDS:
                self._follow()
            return
        log.warning("Audio output stopped unexpectedly; reopening")
        if len(self._reopened) == self._reopened.maxlen and now - self._reopened[0] < 10.0:
            self._reopened.clear()
            self._give_up("The audio output device stopped responding. Playback is paused.")
            return
        self._reopened.append(now)
        self._stale = True              # PortAudio only notices device changes after a restart
        self._move_output()
        self.outputsChanged.emit()

    def _give_up(self, message: str) -> None:
        """No output: wait at this position for the user to press Play."""
        self._close_stream()
        self._lost_at = None
        self._paused, self._pause_when_silent = True, False
        self._fade_cur = self._gain_cur = 0.0
        self._set_state("paused")
        self.error.emit(message)

    # ------------------------------------------------------------ controls
    @property
    def state(self) -> str:
        return self._state

    @property
    def current_item(self) -> dict | None:
        return self._playing_item

    def position(self) -> float:
        return self._play_pos

    def duration(self) -> float:
        item = self._playing_item
        return float(item.get("duration") or 0.0) if item else 0.0

    def set_volume(self, percent: int) -> None:
        self.volume = (max(0, min(100, percent)) / 100.0) ** 2

    def set_muted(self, muted: bool) -> None:
        self.muted = bool(muted)

    def set_crossfade(self, seconds: float) -> None:
        self.crossfade = max(0.0, min(10.0, float(seconds)))

    def set_fade_ms(self, ms: int) -> None:
        self.fade_ms = max(0, int(ms))

    def _set_state(self, state: str) -> None:
        if state != self._state:
            self._state = state
            self._timer.setInterval(POLL_ACTIVE_MS if state == "playing" else POLL_IDLE_MS)
            self.stateChanged.emit(state)

    def play(self, item: dict, start: float = 0.0) -> bool:
        """Start an item.  False when no audio output could be opened."""
        item = dict(item)
        self._stop_token += 1
        if (self._latency < SAFE_LATENCY and len(self._dropouts) == 3
                and time.perf_counter() - self._dropouts[0] < DROPOUT_WINDOW):
            log.warning("The audio output ran dry several times; using a larger buffer")
            self._latency = SAFE_LATENCY
            self._close_stream()
        if not self._ensure_stream():
            self._hard_stop()
            return False
        with self._lock:
            self._gen += 1
            gen = self._gen
            self._blocks.clear()
            self._buffered = 0
            self._playing_item = None
        self._play_pos = start
        self._last_emitted = None
        self._paused = False
        self._pause_when_silent = False
        self._fade_cur = 0.0
        self._fade_target = 1.0
        self._ramp_frames = max(1, int(self.rate * 0.015))
        self._cmds.put(("play", item, float(start), gen))
        self._set_state("playing")
        self._timer.setInterval(POLL_START_MS)
        return True

    def pause(self) -> None:
        if self._state != "playing":
            return
        if self.fade_ms > 0 and self._stream is not None:
            self._ramp_frames = max(1, int(self.rate * self.fade_ms / 1000))
            self._fade_target = 0.0
            self._pause_when_silent = True
        else:
            self._paused = True
        self._set_state("paused")

    def resume(self) -> None:
        if self._state != "paused":
            return
        if self._stream is None and not self._ensure_stream():
            return
        self._pause_when_silent = False
        self._paused = False
        self._ramp_frames = max(1, int(self.rate * max(self.fade_ms, 15) / 1000))
        self._fade_target = 1.0
        self._set_state("playing")

    def toggle(self) -> None:
        if self._state == "playing":
            self.pause()
        elif self._state == "paused":
            self.resume()

    def stop(self) -> None:
        if self._state == "stopped" and self._playing_item is None:
            return
        token = self._stop_token
        if self._state == "playing" and self.fade_ms > 0 and self._stream is not None:
            self._ramp_frames = max(1, int(self.rate * self.fade_ms / 1000))
            self._fade_target = 0.0
            self._pause_when_silent = True
            self._set_state("stopped")
            QTimer.singleShot(self.fade_ms + 80, lambda: self._stop_if(token))
        else:
            self._hard_stop()

    def _stop_if(self, token: int) -> None:
        if token == self._stop_token:
            self._hard_stop()

    def _hard_stop(self) -> None:
        with self._lock:
            self._gen += 1
            self._blocks.clear()
            self._buffered = 0
            self._playing_item = None
        self._cmds.put(("stop",))
        self._play_pos = 0.0
        self._paused = False
        self._pause_when_silent = False
        self._close_stream()
        self._scope = None
        self._set_state("stopped")

    def release_files(self, timeout: float = 1.5) -> None:
        """Stop at once and wait until the decoder has closed its files, so they
        can be deleted or rewritten (Windows refuses while a handle is open)."""
        self._stop_token += 1
        self._hard_stop()
        done = threading.Event()
        self._cmds.put(("sync", done))
        done.wait(timeout)

    def seek(self, seconds: float) -> None:
        if self._state == "stopped" or self._playing_item is None:
            return
        cur = self._cur
        if cur is not None and cur.live:
            return
        self._play_pos = max(0.0, float(seconds))
        self._send_position(self._play_pos)

    def _send_position(self, seconds: float) -> None:
        """Let the decoder go on at *seconds* of the track that is heard now."""
        with self._lock:
            self._gen += 1
            gen = self._gen
            self._blocks.clear()
            self._buffered = 0
            item = self._playing_item
        self._cmds.put(("seek", seconds, gen, item))

    def queue_next(self, item: dict | None) -> None:
        self._cmds.put(("next", dict(item) if item else None))

    @property
    def wants_next(self) -> bool:
        return self._next_requested

    def shutdown(self) -> None:
        """Silence at once, without a fade, and no waiting: the decoder is a daemon thread
        that only reads files, so one stuck in a slow network read may be left behind."""
        self._quit = True
        self._stop_token += 1
        self._state = "stopped"
        self._timer.stop()
        self._close_stream()
        self._cmds.put(("stop",))
        self._thread.join(timeout=0.05)
        if self._thread.is_alive():
            log.info("Decoder thread is still busy (network read?) at shutdown")

    # ------------------------------------------------------------ spectrum
    def spectrum(self, bands: int = 48) -> np.ndarray:
        if self._state != "playing":
            return np.zeros(bands, dtype=np.float32)
        x = self.scope()
        n = len(x)
        key = (bands, self.rate)
        cached = self._spec_cache.get(key)
        if cached is None:
            freqs = np.fft.rfftfreq(n, 1.0 / self.rate)
            edges = np.geomspace(30.0, min(18000.0, self.rate / 2 - 1), bands + 1)
            idx = np.clip(np.searchsorted(freqs, edges), 1, len(freqs) - 1)
            # strictly increasing starts: narrow low bands share no empty slice
            starts = np.minimum(idx[:-1], len(freqs) - 1)
            stops = np.maximum(idx[1:], starts + 1)
            cached = (starts, stops, np.hanning(n).astype(np.float32))
            self._spec_cache[key] = cached
        starts, stops, window = cached
        mag = np.abs(np.fft.rfft(x * window)) / (n / 4.0)
        out = np.array([mag[a:b].max() for a, b in zip(starts, stops)], dtype=np.float32)
        db = 20.0 * np.log10(np.maximum(out, 1e-9))     # silence stays finite
        return np.nan_to_num(np.clip((db + 72.0) / 72.0, 0.0, 1.0)).astype(np.float32)

    def scope(self) -> np.ndarray:
        """Latest mono samples for the oscilloscope (read-only)."""
        scope = self._scope       # replaced, never modified, by the callback
        return np.zeros(SCOPE_SIZE, dtype=np.float32) if scope is None else scope

    # ------------------------------------------------------------ callback
    def _callback(self, outdata, frames, time_info, status) -> None:
        # An exception escaping a PortAudio callback kills the stream, so a bad
        # block is replaced by silence instead.
        now = time.perf_counter()       # monotonic() only ticks every 16 ms on Windows
        # The device ran dry, which PortAudio does not report for WASAPI.  A gap of more
        # than a second is something else: the computer slept, or the device is gone.
        if self._held < now - self._last_callback < 1.0:
            self._dropouts.append(now)
        self._last_callback = now
        try:
            self._render(outdata, frames)
        except Exception:
            outdata.fill(0)
            self._callback_errors += 1
            if self._callback_errors <= 3:
                log.exception("Audio callback failed")

    def _render(self, outdata, frames) -> None:
        if self._paused:
            outdata.fill(0)
            return
        buf = np.zeros((frames, 2), dtype=np.float32)
        filled = 0
        with self._lock:
            while filled < frames and self._blocks:
                blk = self._blocks[0]
                if blk.arr is None:
                    self._blocks.popleft()
                    self._playing_item = None
                    self._events.append(("finished", None))
                    break
                if blk.item is not self._playing_item:
                    self._playing_item = blk.item
                    self._events.append(("track", blk.item))
                n = min(len(blk.arr) - blk.off, frames - filled)
                buf[filled:filled + n] = blk.arr[blk.off:blk.off + n]
                blk.off += n
                filled += n
                self._buffered -= n
                self._play_pos = blk.pos + blk.off / float(self.rate)
                if blk.off >= len(blk.arr):
                    self._blocks.popleft()
        buf = self._dsp.process(buf)
        mono = buf.mean(axis=1)
        if frames >= SCOPE_SIZE:
            self._scope = mono[-SCOPE_SIZE:].astype(np.float32)
        else:
            self._scope = np.concatenate((self.scope()[frames:], mono)).astype(np.float32)
        target = self._fade_target
        cur = self._fade_cur
        step = frames / float(self._ramp_frames)
        new = min(target, cur + step) if target > cur else max(target, cur - step)
        vol = 0.0 if self.muted else self.volume
        g0, g1 = self._gain_cur, vol * new
        if abs(g0 - g1) < 1e-6:
            if g1 != 1.0:
                buf *= g1
        else:
            buf *= np.linspace(g0, g1, frames, dtype=np.float32)[:, None]
        self._fade_cur = new
        self._gain_cur = g1
        np.clip(buf, -1.0, 1.0, out=buf)
        outdata[:] = buf
        if new <= 0.0 and self._pause_when_silent:
            self._pause_when_silent = False
            self._paused = True

    # ------------------------------------------------------------ main-thread poll
    def _poll(self) -> None:
        if self._events:          # the track has started, or failed to: back to the normal pace
            self._timer.setInterval(POLL_ACTIVE_MS if self._state == "playing" else POLL_IDLE_MS)
        while self._events:
            kind, data = self._events.popleft()
            if kind == "track":
                self.trackStarted.emit(data)
            elif kind == "finished":
                if self._state == "stopped":
                    continue      # a stop request won the race
                self._close_stream(drain=True)
                self._play_pos = 0.0
                self._set_state("stopped")
                self.playbackFinished.emit()
            elif kind == "need_next":
                self.nextNeeded.emit()
            elif kind == "play_failed":
                item, msg = data
                self.playFailed.emit(item, msg)
            elif kind == "error":
                self.error.emit(str(data))
        if self._state != "stopped" and self._playing_item is not None:
            now = (self._play_pos, self.duration())
            if now != self._last_emitted:        # paused: nothing to repaint
                self._last_emitted = now
                self.positionChanged.emit(*now)
        self._check_stream()

    # ------------------------------------------------------------ decoder thread
    def _push(self, arr, item, pos) -> bool:
        with self._lock:
            if self._local_gen != self._gen:
                return False
            self._blocks.append(_Block(arr, item, pos))
            if arr is not None:
                self._buffered += len(arr)
        return True

    def _close_sources(self) -> None:
        for src in (self._cur, self._next_src):
            if src is not None:
                src.close()
        self._cur = None
        self._next_src = None
        self._next_item = None
        self._next_requested = False
        self._next_answered = False
        self._eof_wait_since = None
        self._xfading = False

    def _handle(self, cmd) -> None:
        kind = cmd[0]
        if kind == "play":
            _, item, start, gen = cmd
            self._close_sources()
            self._local_gen = gen
            try:
                src = self._open_source(item, self.rate, start)
            except Exception as exc:
                log.error("Cannot play %s: %s", log_name(item["path"]), _clean(exc))
                self._events.append(("play_failed", (item, _clean(exc))))
                return
            self._dsp.reset()
            self._cur = src
        elif kind == "seek":
            self._seek(*cmd[1:])
        elif kind == "next":
            item = cmd[1]
            if self._xfading:
                return
            if self._next_src is not None:
                self._next_src.close()
                self._next_src = None
            self._next_item = item
            self._next_answered = True
        elif kind == "stop":
            self._close_sources()
        elif kind == "sync":
            cmd[1].set()

    def _seek(self, seconds: float, gen: int, item: dict | None) -> None:
        """*item* is the track that is heard.  The decoder is up to 0.6 s ahead of it: it may
        already be in the next track, or have closed the last one."""
        self._local_gen = gen
        if self._xfading and self._next_src is not None and self._next_src.item is item:
            self._switch_to_next()
        self._xfading = False
        if self._next_src is not None:
            self._next_src.close()
            self._next_src = None
        if item is None or (self._cur is not None and self._cur.item is item):
            if self._cur is not None:
                self._cur.seek(seconds, self.rate)
                self._eof_wait_since = None
            return
        self._close_sources()
        try:
            self._cur = self._open_source(item, self.rate, seconds)
        except Exception as exc:
            log.error("Cannot play %s: %s", log_name(item["path"]), _clean(exc))
            self._events.append(("play_failed", (item, _clean(exc))))

    @staticmethod
    def _open_source(item: dict, rate: int, start: float = 0.0) -> Source:
        """Open and verify an item; raises for missing, empty or corrupt files."""
        path = item["path"]
        if not is_url(path):
            if not os.path.isfile(path):
                raise RuntimeError("File not found")
            if os.path.getsize(path) == 0:
                raise RuntimeError("File is empty (0 bytes)")
        src = Source(item, rate)
        try:
            src.prime()
            if start > 0:
                src.seek(start)
        except Exception:
            src.close()
            raise
        return src

    def _start_open_next(self) -> None:
        item = self._next_item
        if item is None or self._opening is item:
            return
        self._opening = item
        rate = self.rate

        def work():
            try:
                src = self._open_source(item, rate)
            except Exception as exc:
                self._open_results.append((item, None, _clean(exc)))
            else:
                self._open_results.append((item, src, None))

        threading.Thread(target=work, name="Aura-open-next", daemon=True).start()

    def _collect_open_result(self) -> None:
        item, src, err = self._open_results.popleft()
        if self._opening is item:
            self._opening = None
        # The answer may be stale (another track was queued meanwhile) or a
        # duplicate; never leave its file handle open.
        if item is not self._next_item or self._next_src is not None:
            if src is not None:
                src.close()
            return
        if src is not None and src.rate != self.rate:
            src.close()         # the output has changed meanwhile; _produce() opens it again
        elif src is not None:
            self._next_src = src
        else:
            log.error("Cannot play %s: %s", log_name(item["path"]), err)
            self._next_item = None
            self._next_answered = False
            self._eof_wait_since = None      # the replacement gets its own time limit
            self._events.append(("play_failed", (item, err)))

    def _switch_to_next(self) -> None:
        if self._cur is not None:
            self._cur.close()
        self._cur = self._next_src
        self._next_src = None
        self._next_item = None
        self._next_requested = False
        self._next_answered = False
        self._eof_wait_since = None
        self._xfading = False

    def _request_next(self) -> None:
        if not self._next_requested:
            self._next_requested = True
            self._next_answered = False
            self._events.append(("need_next", None))

    def _produce(self) -> None:
        cur = self._cur
        rate = float(self.rate)
        remaining = (cur.duration - cur.pos) if cur.duration > 0 and not cur.live else None
        xf = self.crossfade if (remaining is not None and self.crossfade > 0) else 0.0
        if remaining is not None and remaining <= xf + 10.0:
            self._request_next()
        if (self._next_item is not None and self._next_src is None and remaining is not None
                and remaining <= xf + 8.0):
            self._start_open_next()
        nxt = self._next_src
        if nxt is not None and xf > 0 and remaining is not None and remaining <= xf and nxt.duration > xf:
            self._xfading = True
            a = cur.read(BLOCK)
            n = len(a)
            if n == 0:
                self._switch_to_next()
                return
            b = nxt.read(n)
            b_pos = nxt.pos - len(b) / rate
            if len(b) < n:
                b = np.vstack([b, np.zeros((n - len(b), 2), dtype=np.float32)])
            t0 = cur.pos - n / rate
            t = 1.0 - (cur.duration - (t0 + np.arange(n) / rate)) / xf
            t = np.clip(t, 0.0, 1.0).astype(np.float32)[:, None]
            mixed = a * np.cos(t * (math.pi / 2)) + b * np.sin(t * (math.pi / 2))
            self._push(mixed.astype(np.float32), nxt.item, b_pos)
            if cur.exhausted:
                self._switch_to_next()
            return
        a = cur.read(BLOCK)
        if len(a):
            self._push(a, cur.item, cur.pos - len(a) / rate)
        if not cur.exhausted:
            return
        # current source finished: gapless hand-over, wait for an answer, or end
        if self._next_src is not None:
            self._switch_to_next()
            return
        if not self._next_requested:
            self._request_next()
        if self._eof_wait_since is None:
            self._eof_wait_since = time.monotonic()
        waited = time.monotonic() - self._eof_wait_since
        if self._next_item is not None:
            self._start_open_next()
            if waited < 30.0:
                time.sleep(0.005)
                return
        elif not self._next_answered and waited < 5.0:
            time.sleep(0.005)
            return
        # nothing more to play
        cur.close()
        self._cur = None
        self._next_item = None
        self._next_requested = False
        self._next_answered = False
        self._eof_wait_since = None
        self._push(None, None, 0.0)

    def _producer(self) -> None:
        while not self._quit:
            need = self._cur is not None and self._buffered < self.rate * BUFFER_SECONDS
            # commands wake the queue at once; the timeout only paces refills
            idle = self._cur is None or self._state != "playing"
            try:
                cmd = self._cmds.get_nowait() if need else self._cmds.get(timeout=0.25 if idle else 0.02)
            except queue.Empty:
                cmd = None
            while self._open_results:
                self._collect_open_result()
            if cmd is not None:
                try:
                    self._handle(cmd)
                except Exception as exc:
                    log.exception("Engine command failed")
                    self._events.append(("error", str(exc)))
                continue
            if not need:
                continue
            try:
                self._produce()
            except Exception as exc:
                log.exception("Decoder failure")
                self._events.append(("error", f"Playback error: {exc}"))
                self._close_sources()
                self._push(None, None, 0.0)
        self._close_sources()
