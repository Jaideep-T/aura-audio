"""Output devices: following Windows, switching, unplugging, other sample rates, seeking.

Part 1 uses made-up devices, so nothing on this PC is touched.  The samples of the test
music say where in the track they are: what a device receives shows position and speed.
Part 2 compares the lists of Windows, Qt and PortAudio.  With parts of device names as
arguments it also moves a muted track between these real outputs:

    venv\\Scripts\\python.exe tests\\devicetest.py "Speakers (Realtek" "Headphones"
"""
import os
import sys
import tempfile
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
tmp = tempfile.mkdtemp(prefix="aura_dev_")
os.environ["APPDATA"] = os.path.join(tmp, "appdata")
os.environ["QT_QPA_PLATFORM"] = "offscreen"

import numpy as np
from PySide6.QtWidgets import QApplication

app = QApplication(sys.argv[:1])
import audio_devices
import audio_engine
from audio_devices import Output

failed = []


def check(name: str, ok, detail="") -> None:
    print(("OK   " if ok else "FAIL ") + name + (f"  [{detail}]" if detail != "" else ""), flush=True)
    if not ok:
        failed.append(name)


def pump(sec: float, until=None) -> bool:
    end = time.perf_counter() + sec
    while time.perf_counter() < end:
        app.processEvents()
        if until is not None and until():
            return True
        time.sleep(0.002)
    return until is None or bool(until())


# ---------------------------------------------------------------- made-up devices
class World:
    """Windows: what is connected and what is the default.  PortAudio only sees the
    devices of its last start, like the real one."""
    all = {"A": ("Speakers", 48000), "B": ("Headphones", 48000), "C": ("Soundbar", 44100), "D": ("USB DAC", 96000)}

    def __init__(self):
        self.connected = ["A", "B", "C"]
        self.default = "A"
        self.broken: set[str] = set()
        self.snapshot = list(self.connected)
        self.restarts = 0
        self.open: "Stream | None" = None
        self.opened: list[str] = []

    def restart(self):
        assert self.open is None, "PortAudio restarted under an open stream"
        self.snapshot = list(self.connected)
        self.restarts += 1

    def unplug(self, key, default=""):
        self.connected.remove(key)
        self.default = default
        if self.open is not None and self.open.key == key:
            self.open.active = False


class Stream:
    """Takes sound at the speed of a real device and keeps it."""
    latency = 0.06

    def __init__(self, samplerate, channels, dtype, device, callback, latency):
        self.key = world.snapshot[device % 100] if device is not None else "A"        # 100 + n: through MME
        if self.key not in world.connected or self.key in world.broken or samplerate != World.all[self.key][1]:
            raise RuntimeError("Invalid device or sample rate")
        self.rate, self.callback, self.active, self.heard = samplerate, callback, False, []
        self.born = time.perf_counter()

    def start(self):
        assert world.open is None, "two streams at once"
        world.open, self.active = self, True
        world.opened.append(self.key)
        threading.Thread(target=self.run, daemon=True).start()

    def run(self):
        done = 0
        while self.active:
            frames = int((time.perf_counter() - self.born) * self.rate) - done
            if frames > 0:
                out = np.empty((frames, 2), dtype=np.float32)
                self.callback(out, frames, None, None)
                self.heard.append(out[:, 0].copy())
                done += frames
            time.sleep(0.008)

    def abort(self):
        self.active = False
        if world.open is self:
            world.open = None
            streams.append(self)
        time.sleep(0.02)

    stop = abort

    def close(self):
        pass

    def samples(self):
        return np.concatenate(self.heard) if self.heard else np.zeros(0)


class FakeSd:
    OutputStream = Stream

    @staticmethod
    def query_hostapis():
        return []

    @staticmethod
    def query_devices(device=None, kind=None):
        name, rate = World.all[world.snapshot[(device or 0) % 100]]
        return {"name": name, "default_samplerate": rate, "default_low_output_latency": 0.003}


real = {n: getattr(audio_devices, n) for n in
        ("outputs", "endpoints", "default_endpoint", "default_index", "labelled_index", "restart")}
real_sd, real_watcher = audio_engine.sd, audio_devices.watcher
audio_engine.sd = FakeSd
audio_devices.outputs = lambda: [Output(k, World.all[k][0]) for k in world.connected]
audio_devices.endpoints = lambda: {k: i for i, k in enumerate(world.snapshot)}
audio_devices.default_endpoint = lambda: world.default
audio_devices.default_index = lambda: None
audio_devices.labelled_index = lambda label: 100 + world.snapshot.index("B") if label == "Headphones [MME]" else None
audio_devices.restart = lambda: world.restart()

SECONDS, SCALE = 60.0, 0.9


def clock(name: str, secs: float = SECONDS) -> str:
    """Music whose level is its own position: 0.9 = 60 s.  32-bit, so that 1 ms counts."""
    import av
    path = os.path.join(tmp, name)
    if not os.path.exists(path):
        x = (np.arange(int(48000 * secs)) / 48000 / SECONDS * SCALE).astype(np.float32)
        box = av.open(path, "w")
        out = box.add_stream("pcm_f32le", rate=48000)
        out.layout = "stereo"
        for at in range(0, len(x), 4800):
            frame = av.AudioFrame.from_ndarray(np.repeat(x[at:at + 4800], 2)[None, :].copy(), "flt", "stereo")
            frame.sample_rate, frame.pts = 48000, at
            for packet in out.encode(frame):
                box.mux(packet)
        for packet in out.encode(None):
            box.mux(packet)
        box.close()
    return path


def seconds(samples) -> np.ndarray:
    return np.asarray(samples, dtype=np.float64) / SCALE * SECONDS


def make(next_item=None, **options):
    """A new world and an engine that plays in it.  signals: what the window would see."""
    global world, streams, signals
    world, streams, signals = World(), [], []
    e = audio_engine.AudioEngine()
    e.set_volume(100)
    e._media = object()             # events come from this test
    e.stateChanged.connect(lambda s: signals.append(s))
    e.trackStarted.connect(lambda i: signals.append(os.path.basename(i["path"])))
    e.playbackFinished.connect(lambda: signals.append("finished"))
    e.error.connect(lambda m: signals.append(("error", m)))
    e.nextNeeded.connect(lambda: e.queue_next({"path": next_item} if next_item else None))
    for key, value in options.items():
        getattr(e, "set_" + key)(value)
    return e


def playing_on(key):
    return lambda: world.open is not None and world.open.key == key


def jump(old: Stream, new: Stream) -> float:
    """Seconds of music between the last sample of one device and the first of the next."""
    a, b = seconds(old.samples()), seconds(new.samples())
    skip = int(new.rate * 0.05)             # the fade-in hides the first 15 ms
    return float(b[skip] - skip / new.rate - a[-1] - 1 / old.rate)


def speed(stream: Stream, last: float = 0.0) -> float:
    """Music seconds per second, of everything but the fade-in or of the *last* seconds."""
    s = seconds(stream.samples())[-int(stream.rate * last) if last else int(stream.rate * 0.05):]
    return float((s[-1] - s[0]) / ((len(s) - 1) / stream.rate))


music = clock("clock.wav")

# --- Windows switches to another device
e = make()
e.play({"path": music}, 10.0)
pump(0.6)
signals.clear()
world.default = "B"
t = time.perf_counter()
ok = pump(1, playing_on("B"))
ms = (time.perf_counter() - t) * 1000
check("follows the Windows default within 200 ms", ok and ms < 200, f"{ms:.0f} ms")
pump(0.4)
check("no restart of PortAudio for a known device", world.restarts == 0)
check("the window sees no stop and no new track", signals == [], signals)
a, b = streams[0], world.open
check("the new device goes on where the old one stopped", abs(jump(a, b)) < 0.002, f"{jump(a, b) * 1000:+.2f} ms")
check("position()", abs(e.position() - 10 - 1.0) < 0.15, f"{e.position():.3f} s after about 1.0 s")

# --- to a device with another sample rate
world.default = "C"
pump(1, playing_on("C"))
pump(0.5)
b, c = streams[1], world.open
check("48 to 44.1 kHz: same position", abs(jump(b, c)) < 0.002, f"{jump(b, c) * 1000:+.2f} ms")
check("48 to 44.1 kHz: right speed", abs(speed(c) - 1) < 0.002 and e.rate == 44100, f"{speed(c):.4f}")

# --- a device that PortAudio has never seen
world.connected.append("D")
world.default = "D"
t = time.perf_counter()
ok = pump(1, playing_on("D"))
ms = (time.perf_counter() - t) * 1000
pump(0.4)
check("a device that was just plugged in", ok and world.restarts == 1 and ms < 200, f"{ms:.0f} ms, {e.rate} Hz")
check("its position and speed", abs(jump(c, world.open)) < 0.002 and abs(speed(world.open) - 1) < 0.002)

# --- unplugged
world.unplug("D", default="A")
t = time.perf_counter()
ok = pump(1, playing_on("A"))
check("unplugged: the music goes on at the next default", ok, f"{(time.perf_counter() - t) * 1000:.0f} ms")
check("still no signal to the window", signals == [], signals)
e.shutdown()

# --- a chosen device
e = make()
e.set_device("Headphones [Windows WASAPI]", "B")
e.play({"path": music}, 5.0)
pump(0.5)
check("plays on the chosen device", playing_on("B")())
world.default = "C"
pump(0.4)
check("a chosen device ignores the Windows default", playing_on("B")() and len(world.opened) == 1)
world.unplug("B", default="C")
e._devices_changed()
pump(0.5)
check("it disappears: the default takes over", playing_on("C")() and e.device_name != "", e.output_name())
world.connected.append("B")
e._devices_changed()
pump(0.5)
check("it comes back: it is used again", playing_on("B")(), e.output_name())
opened = len(world.opened)
e.set_device("")
pump(0.3)
check("back to System Default", playing_on("C")() and len(world.opened) == opened + 1)
e.set_device("Soundbar [Windows WASAPI]", "C")
pump(0.3)
check("choosing the device that plays already changes nothing", len(world.opened) == opened + 1)
e.set_device("Headphones [Windows WASAPI]")
pump(0.3)
check("a label without an id (settings of 3.0)", playing_on("B")())
e.set_device("Headphones [MME]")
pump(0.3)
opened = len(world.opened)
e._devices_changed()
pump(0.3)
check("an old MME choice still works", playing_on("B")() and len(world.opened) == opened, e.output_name())
world.broken.add("A")
signals.clear()
e.set_device("Speakers [Windows WASAPI]", "A")
opened = len(world.opened)
pump(0.6)
check("a device that does not open: the default plays instead, and the user is told",
      playing_on("C")() and len(world.opened) == opened and any("could not be opened" in str(s) for s in signals), signals)
check("play state is kept through all of this", e.state == "playing")
e.shutdown()

# --- paused
e = make()
e.play({"path": music}, 20.0)
pump(0.5)
e.pause()
pump(0.5)
at = e.position()
e.set_device("Soundbar [Windows WASAPI]", "C")
pump(0.2)
check("paused: the old device is let go, nothing plays", world.open is None and e.state == "paused" and e.position() == at)
e.resume()
pump(0.6)
first = seconds(world.open.samples())
check("resumed on the new device at the same position", playing_on("C")() and 0 < e.position() - at < 0.8
      and abs(first[int(44100 * 0.5)] - 0.5 - at) < 0.05, f"{at:.3f} -> {e.position():.3f} s")
e.shutdown()

# --- no output at all
e = make()
world.connected = ["A"]
world.snapshot = ["A"]
e.play({"path": music}, 30.0)
pump(0.5)
signals.clear()
world.unplug("A")
pump(1.0)
at = e.position()
check("the only device is gone: wait", e.state == "playing" and world.open is None and signals == [], f"{at:.3f} s")
world.connected.append("A")
world.default = "A"
ok = pump(1, playing_on("A"))
pump(0.3)
check("it returns: the music goes on", ok and 0 < e.position() - at < 0.6, f"{e.position():.3f} s")
world.unplug("A")
pump(7, lambda: e.state == "paused")
check("gone for 5 s: paused at the position, with a message", e.state == "paused" and e.position() > at
      and any("no audio output" in str(s) for s in signals), signals)
world.connected.append("A")
world.default = "A"
e._devices_changed()
at = e.position()
e.resume()
pump(0.5)
check("Play continues there", playing_on("A")() and 0 < e.position() - at < 0.7, f"{e.position():.3f} s")
signals.clear()
for _ in range(4):
    if world.open is not None:
        world.open.active = False
    pump(0.15)
check("a device that dies again and again: paused, not an endless loop", e.state == "paused" and signals[0] == "paused", signals)
e.shutdown()
e = make()
world.connected, world.default = [], ""
check("play without any device: refused, stopped", not e.play({"path": music}) and e.state == "stopped", signals)
e.shutdown()

# --- transitions and seeking
short, after = clock("short.wav", 6.0), clock("after.wav", 30.0)
e = make(after)
e.play({"path": short}, 2.0)
pump(0.5)
world.default = "C"         # before the next track is opened for the old rate
pump(4.5, lambda: "after.wav" in signals)
pump(0.8)
check("gapless transition after a change of the rate", e.rate == 44100 and abs(speed(world.open, 0.4) - 1) < 0.002
      and 0.5 < e.position() < 1.2, f"{e.position():.2f} s")
e.shutdown()
e = make(after, crossfade=3.0)
e.play({"path": short}, 1.0)
pump(6, lambda: "after.wav" in signals)
pump(0.5)
world.default = "C"
pump(0.8)
check("a switch in the middle of a crossfade", playing_on("C")() and os.path.basename(e.current_item["path"]) == "after.wav"
      and 0.9 < e.position() < 1.8, f"{e.position():.2f} s")
e.shutdown()
e = make()
e.play({"path": short}, 5.5)
pump(1, lambda: e._cur is None and e.current_item is not None)
e.seek(1.0)
pump(1.0)
check("seeking back in the last half second of the last track", 1.7 < e.position() < 2.3, f"{e.position():.2f} s")
e.seek(5.5)
ok = pump(3, lambda: e.state == "stopped")
check("and it still ends", ok and "finished" in signals, signals)
e.shutdown()
e = make(after)
e.play({"path": short}, 5.4)
pump(1, lambda: e._cur is not None and e._cur.item["path"] == after)
e.seek(2.0)
pump(0.6)
check("seeking back while the decoder is in the next track already",
      os.path.basename(e.current_item["path"]) == "short.wav" and 2.3 < e.position() < 2.9, f"{e.position():.2f} s")
pump(5, lambda: "after.wav" in signals)
check("the next track follows", signals.count("after.wav") == 1, signals)
e.shutdown()

# ---------------------------------------------------------------- the devices of this PC
for name, function in real.items():
    setattr(audio_devices, name, function)
audio_engine.sd = real_sd
e = audio_engine.AudioEngine()
e.set_muted(True)
e.warm_up()
found = audio_devices.outputs()
print(f"\n{len(found)} outputs of this PC:")
for o in found:
    print("    " + o.name + ("   <- Windows default" if o.endpoint == audio_devices.default_endpoint() else ""))
check("Qt and PortAudio list the same devices", {o.endpoint for o in found} == set(audio_devices.endpoints()))
check("Windows names one of them as the default", not found or audio_devices.default_endpoint() in {o.endpoint for o in found})
import ctypes
check("Qt did not load an FFmpeg of its own", not ctypes.windll.kernel32.GetModuleHandleW("ffmpegmediaplugin.dll"))
t = time.perf_counter()
e.refresh_outputs()
check("Refresh Devices", audio_devices.outputs() == found, f"{(time.perf_counter() - t) * 1000:.0f} ms")
wanted = [o for part in sys.argv[1:] for o in found if part.lower() in o.name.lower()]
if len(wanted) > 1:
    signals = []
    e.play({"path": music}, 10.0)
    pump(0.8)
    e.stateChanged.connect(signals.append)
    for o in wanted + wanted[:1]:
        before, t = e.position(), time.perf_counter()
        e.set_device(o.label, o.endpoint)
        ms, after_ = (time.perf_counter() - t) * 1000, e.position()
        pump(0.7)
        check(f"muted music moved to {o.name}", e._endpoint == o.endpoint and e.state == "playing" and signals == []
              and abs(after_ - before) < 0.02 and 0.4 < e.position() - before < 0.9,
              f"{ms:.0f} ms, {e.rate} Hz, {before:.3f} -> {after_:.3f} s")
    e.refresh_outputs()
    pump(0.3)
    check("Refresh Devices while playing", e.state == "playing" and signals == [])
e.shutdown()
print("DEVICE TEST", "FAILED: " + ", ".join(failed) if failed else "DONE", flush=True)
os._exit(bool(failed))
