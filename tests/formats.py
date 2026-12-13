import io, os, sys, tempfile, time, traceback
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import numpy as np, av
from PIL import Image

tmp = tempfile.mkdtemp(prefix="aura_fmt_")
buf = io.BytesIO(); Image.new("RGB", (64, 64), (200, 40, 40)).save(buf, "PNG"); PNG = buf.getvalue()

def encode(path, codec_names, container=None, rate=44100, secs=3.0, options=None):
    codec = next((c for c in codec_names if c in av.codecs_available), None)
    if codec is None:
        return None
    out = av.open(path, "w", format=container) if container else av.open(path, "w")
    s = out.add_stream(codec, rate=rate, options=options or {})
    s.layout = "stereo"
    s.bit_rate = 128000
    cc = s.codec_context
    fmt = cc.format.name if cc.format else "s16"
    res = av.AudioResampler(format=fmt, layout="stereo", rate=rate)
    fifo = av.AudioFifo()
    t = np.arange(int(secs * rate)) / rate
    pcm = (0.3 * np.sin(2 * np.pi * 330 * t) * 32767).astype(np.int16)
    arr = np.repeat(pcm[None, :], 2, axis=0).T.reshape(1, -1).copy()
    fr = av.AudioFrame.from_ndarray(arr, format="s16", layout="stereo"); fr.sample_rate = rate
    for f in res.resample(fr): fifo.write(f)
    size = cc.frame_size or 1024
    while fifo.samples >= size:
        for p in s.encode(fifo.read(size)): out.mux(p)
    if fifo.samples:
        for p in s.encode(fifo.read()): out.mux(p)
    for p in s.encode(None): out.mux(p)
    out.close()
    return codec

specs = [
    ("t.ogg", ["libvorbis", "vorbis"], None, 44100, {"strict": "experimental"}),
    ("t.opus", ["libopus", "opus"], None, 48000, {"strict": "experimental"}),
    ("t_aac.m4a", ["aac"], "ipod", 44100, None),
    ("t_alac.m4a", ["alac"], "ipod", 44100, None),
    ("t.wv", ["wavpack"], None, 44100, None),
    ("t.aiff", ["pcm_s16be"], "aiff", 44100, None),
    ("t.wma", ["wmav2"], "asf", 44100, None),
]
import tagging
from audio_engine import Source
ok = True
for name, codecs, cont, rate, opts in specs:
    p = os.path.join(tmp, name)
    try:
        used = encode(p, codecs, cont, rate, options=opts)
        if used is None:
            print(f"{name}: NO ENCODER available ({codecs})"); continue
        tagging.write_tags(p, {"title": "Title " + name, "artist": "Art", "album": "Alb", "albumartist": "AA",
                               "year": "1999", "track": "7", "disc": "2", "genre": "Gen", "rating": 4,
                               "lyrics": "[00:01.00]la"})
        tagging.write_cover(p, PNG)
        r = tagging.read_file(p); t = tagging.read_tags(p); cov = tagging.read_cover(p)
        src = Source({"path": p}, 48000); n = 0
        while True:
            b = src.read(8192)
            if not len(b): break
            n += len(b)
        src.close()
        checks = {"title": r["title"] == "Title " + name, "artist": r["artist"] == "Art", "aa": r["albumartist"] == "AA",
                  "year": r["year"] == 1999, "track": r["track"] == 7, "disc": r["disc"] == 2, "genre": r["genre"] == "Gen",
                  "rating": t["rating"] == 4, "lyrics": "la" in (t["lyrics"] or ""), "cover": cov == PNG,
                  "decode": abs(n / 48000 - 3.0) < 0.15}
        bad = [k for k, v in checks.items() if not v]
        ok &= not bad
        print(f"{name:12} enc={used:10} fmt={r['format']:10} sr={r['samplerate']} br={r['bitrate']} dur={r['duration']:.2f} decoded={n/48000:.2f}s  {'OK' if not bad else 'FAIL ' + str(bad)}")
    except Exception:
        ok = False
        print(f"{name}: EXCEPTION"); traceback.print_exc()
print("FORMAT MATRIX", "PASS" if ok else "HAS FAILURES")

# ---- live services
from lyrics_and_meta import fetch_lrclib, parse_lrc, musicbrainz_search, fetch_cover_art, fetch_artist_info
from subsonic_client import resolve_stream_url
def live(name, fn):
    try:
        t0 = time.time(); res = fn(); print(f"{name}: {res}  ({time.time()-t0:.1f}s)")
    except Exception as e:
        print(f"{name}: ERROR {type(e).__name__}: {e}")
live("lrclib", lambda: (lambda r: (len(parse_lrc(r['synced'])), len(r['plain'])))(fetch_lrclib("Radiohead", "Karma Police", "OK Computer", 264)))
live("musicbrainz", lambda: [(c['score'], c['artist'], c['album'], c['year']) for c in musicbrainz_search("Radiohead", "Karma Police", "OK Computer")[:2]])
def cover():
    from PySide6.QtGui import QImage
    data = fetch_cover_art("Radiohead", "OK Computer")
    return None if data is None else (len(data), not QImage.fromData(data).isNull())
live("coverart", cover)
live("wikipedia", lambda: (lambda i: (i.get('title'), i.get('description'), len(i.get('extract', ''))))(fetch_artist_info("Radiohead")))
for url in ("https://stream.radioparadise.com/flac", "https://somafm.com/groovesalad.pls"):
    def radio(url=url):
        u = resolve_stream_url(url)
        s = Source({"path": u}, 48000); a = s.read(48000); s.close()
        return (u, round(len(a) / 48000, 2), "live" if s.live else "fixed")
    live("radio " + url, radio)
