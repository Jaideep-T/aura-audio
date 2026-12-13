import os, sys, time, glob, shutil, tempfile, wave, ctypes
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
tmp = tempfile.mkdtemp(prefix="aura_app_")
os.environ["APPDATA"] = os.path.join(tmp, "appdata")
os.environ["LOCALAPPDATA"] = os.path.join(tmp, "local")         # the log must not go to the user's own
import numpy as np
from PySide6.QtWidgets import QApplication, QMessageBox
from PySide6.QtCore import QEventLoop
QMessageBox.warning = staticmethod(lambda *a, **k: print("  [warning box]", a[2] if len(a) > 2 else a))
QMessageBox.information = staticmethod(lambda *a, **k: print("  [info box]", a[2] if len(a) > 2 else a))
app = QApplication(sys.argv)
from database import Database
import styles
from ui_main import MainWindow

music = os.path.join(tmp, "Music", "A", "B"); os.makedirs(music)
def make_wav(path, secs=3.0, rate=44100):
    t = np.arange(int(secs * rate)) / rate
    d = (0.3 * np.sin(2 * np.pi * 440 * t) * 32767).astype("<i2")
    with wave.open(path, "wb") as w:
        w.setnchannels(2); w.setsampwidth(2); w.setframerate(rate); w.writeframes(np.repeat(d[:, None], 2, 1).tobytes())
for i in range(3):
    make_wav(os.path.join(music, f"{i+1:02d} Song.wav"))

db = Database()
db.set("muted", True)
db.set("library_folders", [os.path.join(tmp, "Music")])
styles.apply_theme(app, True)
w = MainWindow(db); w.show()
def pump(sec):
    end = time.time() + sec
    while time.time() < end:
        app.processEvents(QEventLoop.AllEvents, 30); time.sleep(0.005)
pump(3)
print("initial library:", db.track_count())

# ---------- watcher
make_wav(os.path.join(music, "04 New.wav")); pump(5)
print("watcher add ->", db.track_count(), "(expect 4)")
import tagging
p1 = os.path.join(music, "01 Song.wav")
time.sleep(1.1); tagging.write_tags(p1, {"title": "Retitled"}); pump(5)
print("watcher modify ->", db.get_track(p1)["title"], "(expect Retitled)")
os.remove(os.path.join(music, "04 New.wav")); pump(5)
print("watcher delete ->", db.track_count(), "(expect 3)")

# ---------- media keys via WM_HOTKEY
calls = []
w._media_key = lambda a: calls.append(a)
w.media_keys.callback = w._media_key
print("hotkeys registered:", w.media_keys.registered)
ctypes.windll.user32.PostMessageW(int(w.winId()), 0x0312, 0xB3, 0)
ctypes.windll.user32.PostMessageW(int(w.winId()), 0x0312, 0xB0, 0)
pump(0.5)
print("media key callbacks:", calls, "(expect ['playpause', 'next'])")

# ---------- dialog actions
from ui_tag_editor import TagEditorDialog
paths = sorted(glob.glob(os.path.join(music, "*.wav")))
w.add_paths(paths, "replace_play"); pump(1.5)
print("now playing:", (w.play_item or {}).get("title"), "| engine:", w.engine.state, "| muted:", w.engine.muted)
te = TagEditorDialog(paths[:2], w)
te.tagsSaved.connect(w.on_tags_saved)
te.edits["album"].setText("New Album"); te._dirty.add("album")
te.rating.setCurrentIndex(4); te._dirty.add("rating")
te.save(); pump(0.5)
print("tag save ->", [tagging.read_tags(p)["album"] for p in paths[:2]], db.get_track(paths[0])["rating"],
      [it["album"] for it in w.current_view().pmodel.items[:2]])
w.context.set_track(db.get_track(paths[0])); w.context._show_lyrics("[00:00.50]one\n[00:01.00]two", "test")
w.context._save("lrc"); print("lrc save ->", os.path.exists(os.path.splitext(paths[0])[0] + ".lrc"))
w.context.update_position(1.2); print("lyrics highlighted line:", w.context._current_line, "(expect 1)")
from ui_cover_manager import CoverManagerDialog
cm = CoverManagerDialog(db, w); pump(0.3)
from PySide6.QtGui import QImage
import io; from PIL import Image; b = io.BytesIO(); Image.new("RGB", (50, 50), (0, 90, 200)).save(b, "JPEG")
errs = cm._set_cover(cm.list.item(0), b.getvalue())
print("cover set ->", errs, tagging.read_cover(paths[0]) == b.getvalue(), os.path.exists(os.path.join(music, "cover.jpg")))
w.stop(); pump(0.5)

# ---------- scale: 20k synthetic tracks
rows = []
for i in range(20000):
    rows.append({"path": f"Z:\\fake\\Artist {i % 400}\\Album {i % 1500}\\{i:05d}.flac", "title": f"Song {i}",
                 "artist": f"Artist {i % 400}", "album": f"Album {i % 1500}", "albumartist": "", "track": i % 12 + 1,
                 "disc": 1, "year": 1970 + i % 50, "genre": ["Rock", "Jazz", "Pop", "Ambient"][i % 4], "duration": 200.0,
                 "format": "FLAC", "bitrate": 900, "samplerate": 44100, "bitdepth": 16, "channels": 2,
                 "filesize": 1, "mtime": 1, "rg_track_gain": None, "rg_album_gain": None,
                 "rg_track_peak": None, "rg_album_peak": None, "has_cover": 0})
db.upsert_tracks(rows)
def timed(label, fn):
    t0 = time.perf_counter(); fn(); print(f"  {label}: {(time.perf_counter()-t0)*1000:.0f} ms")
print("scale (20k tracks):")
timed("collection.reload", w.collection.reload)
timed("grouping -> genre/artist/album", lambda: w.collection.grouping.setCurrentIndex(2))
timed("grouping -> folder", lambda: w.collection.grouping.setCurrentIndex(4))
w.collection.grouping.setCurrentIndex(0)
w.collection.search.setText("artist:\"Artist 7\""); timed("search rebuild", w.collection.rebuild)
items = db.all_tracks()
timed("open 20k playlist tab", lambda: w.new_playlist_tab("Big", items)); pump(0.2)
w.pl_filter.blockSignals(True); w.pl_filter.setText("jazz"); w.pl_filter.blockSignals(False)
timed("playlist filter", w._apply_playlist_filter)
w.pl_filter.setText("")
timed("sort by title", lambda: w.current_view().pmodel.sort(1))
pump(2)

# ---------- restart persistence
tabs_before = [(w.tabs.tabText(i), len(w.tabs.widget(i).pmodel.items)) for i in range(w.tabs.count())]
w.quit_app(); pump(0.5)
db2 = Database()
w2 = MainWindow(db2); pump(1)
tabs_after = [(w2.tabs.tabText(i), len(w2.tabs.widget(i).pmodel.items)) for i in range(w2.tabs.count())]
print("tabs before:", tabs_before); print("tabs after: ", tabs_after)
w2.quit_app(); pump(0.3)
print("APP TEST DONE")
