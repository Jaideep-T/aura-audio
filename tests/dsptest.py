"""Sound checks of the DSP chain on synthetic blocks: no window, no audio device."""
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
t0 = time.perf_counter()
import numpy as np
t_np = time.perf_counter()
import dsp
print(f"import dsp: {(time.perf_counter() - t_np) * 1000:.0f} ms (numpy {1000 * (t_np - t0):.0f} ms), "
      f"scipy loaded: {'scipy' in sys.modules}")
assert "scipy" not in sys.modules
from dataclasses import replace

from dsp import DspChain, DspSettings, EQ_BANDS, N, PRO_PRESETS, equalizer_curve, fit_gains

RATE, BLOCK = 48000, 2400
rng = np.random.default_rng(7)


def sine(freq, secs, amp=0.25, rate=RATE):
    t = np.arange(int(secs * rate)) / rate
    return np.repeat((amp * np.sin(2 * np.pi * freq * t))[:, None], 2, 1).astype(np.float32)


def run(chain, x, size=BLOCK, at=None):
    """Feed x block by block; *at* maps a block number to new settings."""
    out = []
    for i, pos in enumerate(range(0, len(x), size)):
        if at and i in at:
            chain.configure(at[i])
        out.append(chain.process(x[pos:pos + size]))
    return np.concatenate(out)


def level(y):
    return 20 * np.log10(np.sqrt(np.mean(np.square(y[len(y) // 2:], dtype=np.float64))) + 1e-12)


# --- same result as scipy itself
sos = dsp._bands(RATE).sections(np.array([3.0, -4, 2, 0, 5, -6, 1, 2, 3, -2, 4]), 1.41)
noise = rng.standard_normal((3000, 2))
mine, zi = dsp.sosfilt(sos, noise, np.zeros((2, N, 2)))
from scipy.signal import sosfilt
ref, zf = sosfilt(sos, noise, axis=0, zi=np.zeros((N, 2, 2)))
assert np.array_equal(mine, ref) and np.allclose(zi.transpose(1, 2, 0), zf)
print("filter kernel: identical to scipy.signal.sosfilt")

# --- switched off means untouched
c = DspChain()
c.set_rate(RATE)
x = (rng.standard_normal((BLOCK, 2)) * 0.1).astype(np.float32)
assert c.process(x) is x
c.configure(DspSettings(enabled=True))
y = run(c, np.tile(x, (4, 1)))
assert np.abs(y - np.tile(x, (4, 1))).max() < 1e-6
print("off: block passed through; on but flat: unchanged")

# --- faders do what they say, measured with real tones through the running chain
cases = {"all +6": [6.0] * N, "one +12": [0, 0, 0, 0, 0, 12.0, 0, 0, 0, 0, 0],
         "smile": [9, 7, 3, 0, -3, -4, -2, 1, 5, 8, 9.0], "zigzag": [6, -6] * 5 + [6],
         "old Jazz": fit_gains([3, 2, 1, 2, -1, -1, 0, 1, 2, 3])}
worst_all = 0.0
for rate in (44100, 48000, 96000):
    for q in (dsp.Q_MIN, dsp.Q_DEFAULT, dsp.Q_MAX):
        for name, gains in cases.items():
            s = DspSettings(enabled=True, gains=fit_gains(gains), q=q)
            curve = equalizer_curve(s, np.array(EQ_BANDS, float), rate)
            err = float(np.abs(curve - np.array(s.gains)).max())
            if name != "zigzag" or q >= dsp.Q_DEFAULT:
                worst_all = max(worst_all, err)
                if err > 0.5:
                    print(f"  {name} q={q} rate={rate}: off by {err:.2f} dB")
print(f"faders vs response at the band centres: worst {worst_all:.2f} dB")
assert worst_all < 1.0
for f, want in zip(EQ_BANDS, cases["smile"]):
    c = DspChain()
    c.set_rate(RATE)
    c.configure(DspSettings(enabled=True, gains=fit_gains(cases["smile"])))
    tone = sine(f, 1.5, 0.05)
    got = level(run(c, tone)) - level(tone)
    assert abs(got - want) < 0.4, (f, want, got)
print("tones through the chain hit the fader values within 0.4 dB")

# --- clicks: the steepest step may not grow when something is switched or dragged
base = DspSettings(enabled=True)
tone = sine(220, 2.0, 0.2)
loud = replace(base, preamp=-3.0, gains=fit_gains([9, 8, 6, 2, 0, 0, 2, 4, 6, 8, 9]), sub_bass=60.0, width=150.0,
               crossfeed=50.0)


def roughness(y):
    """Energy above 6 kHz of a 220 Hz tone: a click is broadband, the tone is not."""
    worst = 0.0
    for pos in range(4800, len(y) - 2048, 512):
        mag = np.abs(np.fft.rfft(y[pos:pos + 2048, 0] * np.blackman(2048))) / 1024
        worst = max(worst, mag[int(6000 / RATE * 2048):].max())
    return 20 * np.log10(worst + 1e-12)


def scenario(name, at, limit):
    c = DspChain()
    c.set_rate(RATE)
    c.configure(at.get(-1, base))
    r = roughness(run(c, tone, at={k: v for k, v in at.items() if k >= 0}))
    print(f"  {name}: {r:.0f} dB")
    assert r < limit, (name, r)


hard = tone.copy()
hard[40800 + 55:] *= 0.5
print("clicks (for comparison, a hard -6 dB step:", f"{roughness(hard):.0f} dB)")
scenario("steady", {-1: loud}, -95)
scenario("A/B switch", {-1: loud, 10: replace(loud, enabled=False), 20: loud, 30: replace(loud, enabled=False)}, -70)
scenario("preset change", {-1: loud, 12: PRO_PRESETS["Vocal Presence"].__class__(**{**PRO_PRESETS["Vocal Presence"].__dict__, "enabled": True}), 25: loud}, -70)
scenario("drag a node", {-1: base, **{i: replace(base, gains=fit_gains([0, 0, 12 * np.sin(i / 4), 0, 0, 0, 0, 0, 0, 0, 0])) for i in range(3, 38)}}, -70)
scenario("turn the Q knob", {-1: loud, **{i: replace(loud, q=0.7 + (i % 16) / 5) for i in range(3, 38)}}, -70)
scenario("trim and width", {-1: base, **{i: replace(base, trim=(-12 if i % 2 else 12) / 2, width=200.0 * (i % 2)) for i in range(5, 35, 3)}}, -70)

# --- effects
left = sine(300, 1.0)
left[:, 1] = 0
c = DspChain(); c.set_rate(RATE); c.configure(replace(base, crossfeed=100.0))
y = run(c, left)
sep = level(y[:, :1]) - level(y[:, 1:])
mono = sine(300, 1.0)
c = DspChain(); c.set_rate(RATE); c.configure(replace(base, crossfeed=100.0))
print(f"crossfeed: 300 Hz left only -> {sep:.1f} dB to the right ear; centred tone changes by {level(run(c, mono)) - level(mono):+.2f} dB")
assert 2 < sep < 12
c = DspChain(); c.set_rate(RATE); c.configure(replace(base, width=0.0))
y = run(c, left)
assert np.allclose(y[-100:, 0], y[-100:, 1], atol=1e-6)
c = DspChain(); c.set_rate(RATE); c.configure(replace(base, width=180.0))
assert np.abs(run(c, mono) - mono).max() < 1e-6
print("width: 0 % is mono, a mono signal is never changed")
c = DspChain(); c.set_rate(RATE); c.configure(replace(base, sub_bass=100.0))
y = run(c, sine(50, 1.0, 0.2))[-RATE // 2:, 0]
mag = 20 * np.log10(np.abs(np.fft.rfft(y * np.hanning(len(y)))) / len(y) * 4 + 1e-9)
print("sub-bass: 50 Hz tone ->", {f: round(float(mag[f // 2]), 1) for f in (50, 100, 150, 200)}, "dB (harmonics = warmth)")
assert mag[25] > 20 * np.log10(0.2) and mag[50] > -50

# --- bad input, odd sizes, rate change
c = DspChain(); c.configure(loud); c.set_rate(96000)
for n in (1, 0, 7, 4096, 480, 15):
    assert c.process(np.zeros((n, 2), np.float32)).shape == (n, 2)
c.set_rate(44100)
assert np.isfinite(run(c, sine(100, 0.3, 1.0, 44100))).all()
assert DspSettings.make({"gains": "x", "q": "nan", "width": 1e9, "preamp": None}) == DspSettings(width=200.0)
assert fit_gains([5, 4, 3, 1, -1, -1, 1, 3, 4, 5])[:9] == (5, 4, 3, 1, -1, -1, 1, 3, 4)

# --- speed: a block lasts 50 ms at 48 kHz
for name, s in (("flat", base), ("everything on", loud)):
    c = DspChain(); c.set_rate(RATE); c.configure(s)
    run(c, tone)
    b = tone[:BLOCK]
    t = time.perf_counter()
    for _ in range(300):
        c.process(b)
    steady = (time.perf_counter() - t) / 300 * 1000
    took, conf = [], []
    for i in range(300):
        t = time.perf_counter()
        c.configure(replace(s, gains=fit_gains([np.sin(i / 9) * 12] * 4 + [0] * 7)))
        conf.append(time.perf_counter() - t)
        t = time.perf_counter()
        c.process(b)
        took.append(time.perf_counter() - t)
    print(f"speed, {name}: {steady:.2f} ms per 50 ms block, while dragging {np.mean(took) * 1000:.2f} ms "
          f"(max {max(took) * 1000:.1f}); GUI side {np.mean(conf) * 1000:.2f} ms per move")
    assert np.mean(took) < 0.010
print("DSP TEST DONE")
