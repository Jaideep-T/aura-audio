"""Read-only test against the user's D:\\Music. Never writes to the music folder."""
import os, sys, time, tempfile, glob, random, collections
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
tmp = tempfile.mkdtemp(prefix="aura_real_")
os.environ["APPDATA"] = os.path.join(tmp, "appdata")
os.environ["LOCALAPPDATA"] = os.path.join(tmp, "local")         # the log must not go to the user's own
os.environ["QT_QPA_PLATFORM"] = "offscreen"
from PySide6.QtWidgets import QApplication
from PySide6.QtCore import QEventLoop
app = QApplication(sys.argv)
from database import Database
from scanner import ScanThread
db = Database()
db.set("watch_folders", False)
ROOT = r"D:\Music"

t0 = time.time()
th = ScanThread(db, [ROOT], True)
done = {}
th.finishedScan.connect(lambda a, b: done.update(updated=a, removed=b))
th.start()
while th.isRunning() or not done:
    app.processEvents(QEventLoop.AllEvents, 50); time.sleep(0.02)
    if time.time() - t0 > 600: break
print(f"scan: {done} in {time.time()-t0:.1f}s, library={db.track_count()}")

tracks = db.all_tracks()
spec = collections.Counter((t["format"], t["bitdepth"], t["samplerate"]) for t in tracks)
print("format/bitdepth/rate:", spec.most_common(6))
print("artists:", len({t['albumartist'] or t['artist'] for t in tracks}), "albums:", len(db.albums()))
print("with cover:", sum(t["has_cover"] for t in tracks), "| ReplayGain tagged:", sum(t["rg_track_gain"] is not None for t in tracks))
print("missing title tag (fell back to filename):", sum(1 for t in tracks if t["title"] == os.path.splitext(os.path.basename(t["path"]))[0]))
print("zero duration:", sum(1 for t in tracks if not t["duration"]))

# rescan should be a no-op (mtime unchanged)
t0 = time.time(); th2 = ScanThread(db, [ROOT], True); res = {}
th2.finishedScan.connect(lambda a, b: res.update(u=a, r=b)); th2.start()
while th2.isRunning() or not res:
    app.processEvents(QEventLoop.AllEvents, 50); time.sleep(0.02)
print(f"incremental rescan: {res} in {time.time()-t0:.1f}s")

# decode a random sample
from audio_engine import Source
random.seed(1)
sample = random.sample(tracks, min(25, len(tracks)))
bad = []
t0 = time.time()
for t in sample:
    try:
        s = Source(dict(t), 48000); a = s.read(48000 * 2); s.seek(max(0, t["duration"] / 2)); b = s.read(4800); s.close()
        if len(a) < 48000 or len(b) == 0: bad.append((t["path"], "short read"))
    except Exception as e:
        bad.append((t["path"], str(e)))
print(f"decode+seek sample of {len(sample)}: {len(sample)-len(bad)} OK in {time.time()-t0:.1f}s", bad[:3])

# cover + lyrics reading on a sample
import tagging
from lyrics_and_meta import read_sidecar_lyrics
covers = sum(1 for t in sample if tagging.read_cover(t["path"]))
lyr = sum(1 for t in sample if tagging.read_lyrics(t["path"]) or read_sidecar_lyrics(t["path"]))
print(f"sample: covers readable {covers}/{len(sample)}, lyrics present {lyr}/{len(sample)}")

# m3u import
from ui_main import build_items
m3us = glob.glob(os.path.join(ROOT, "**", "*.m3u"), recursive=True)
ok_m3u = 0; missing = 0
for m in m3us:
    items = build_items(db, [m])
    missing += sum(1 for i in items if i.get("_failed"))
    ok_m3u += 1 if items else 0
print(f"m3u import: {ok_m3u}/{len(m3us)} playlists produced items; missing entries: {missing}")

# UI timings with the real library
from ui_main import MainWindow
import styles
db.set("muted", True); db.set("library_folders", [ROOT])
styles.apply_theme(app, True)
w = MainWindow(db)
w.scanner.scan_all = lambda: None
t0 = time.perf_counter(); w.collection.reload(); print(f"collection reload: {(time.perf_counter()-t0)*1000:.0f} ms, top-level rows: {w.collection.model.rowCount()}")
w.add_paths([sample[0]["path"]], "replace_play")
end = time.time() + 3
while time.time() < end:
    app.processEvents(QEventLoop.AllEvents, 30); time.sleep(0.01)
print("muted playback:", w.engine.state, "|", w.np_title.text(), "|", w.np_badge.text(), "| pos", round(w.engine.position(), 2))
w.engine.shutdown()
print("REAL LIBRARY TEST DONE")
