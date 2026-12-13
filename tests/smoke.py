import os, sys, time, tempfile, wave
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
tmp = tempfile.mkdtemp(prefix="aura_")
os.environ["APPDATA"] = os.path.join(tmp, "appdata")
os.environ["LOCALAPPDATA"] = os.path.join(tmp, "local")         # the log must not go to the user's own
os.environ["QT_QPA_PLATFORM"] = "offscreen"
music = os.path.join(tmp, "Music", "Artist X", "Album Y")
os.makedirs(music)

import numpy as np, av

def make_wav(path, secs=4.0, freq=440, rate=44100):
    t = np.arange(int(secs * rate)) / rate
    data = (0.3 * np.sin(2 * np.pi * freq * t) * 32767).astype("<i2")
    stereo = np.repeat(data[:, None], 2, axis=1)
    with wave.open(path, "wb") as w:
        w.setnchannels(2); w.setsampwidth(2); w.setframerate(rate); w.writeframes(stereo.tobytes())

def make_encoded(path, codec, secs=4.0, rate=44100, fmt="s16"):
    c = av.open(path, "w")
    s = c.add_stream(codec, rate=rate)
    s.layout = "stereo"
    t = np.arange(int(secs * rate)) / rate
    pcm = (0.3 * np.sin(2 * np.pi * 330 * t) * 32767).astype(np.int16)
    arr = np.repeat(pcm[None, :], 2, axis=0).T.reshape(1, -1).copy()
    frame = av.AudioFrame.from_ndarray(arr, format="s16", layout="stereo")
    frame.sample_rate = rate
    for p in s.encode(frame): c.mux(p)
    for p in s.encode(None): c.mux(p)
    c.close()

wav = os.path.join(music, "01 Tone.wav"); make_wav(wav)
flac = os.path.join(music, "02 Tone.flac"); make_encoded(flac, "flac")
mp3 = os.path.join(music, "03 Tone.mp3"); make_encoded(mp3, "libmp3lame", fmt="s16p") if "libmp3lame" in av.codecs_available else None
print("files:", os.listdir(music))

# ---- tagging
import tagging
for p in [x for x in (wav, flac, mp3) if os.path.exists(x)]:
    tagging.write_tags(p, {"title": "T " + os.path.basename(p), "artist": "Artist X", "album": "Album Y",
                           "year": "2001", "track": "2", "genre": "Test", "rating": 4, "lyrics": "[00:01.00]hello\n[00:02.00]world"})
    tagging.write_cover(p, open(os.path.join(ROOT, "app.ico"), "rb").read() if os.path.exists(os.path.join(ROOT, "app.ico")) else b"\x89PNG\r\n\x1a\n" + b"0" * 100)
    r = tagging.read_file(p); t = tagging.read_tags(p)
    print(os.path.basename(p), r["format"], r["samplerate"], r["bitdepth"], r["bitrate"], r["title"], r["year"], r["track"], t["rating"], bool(t["lyrics"]), r["has_cover"])

# ---- lrc
from lyrics_and_meta import parse_lrc
print("lrc:", parse_lrc("[00:01.00]hello\n[00:02.50][00:03.00]world"))

# ---- playlist io
import playlist_io
items = [{"path": wav, "title": "a", "artist": "b", "duration": 4}, {"path": "http://x/stream", "title": "radio"}]
for ext in (".m3u", ".m3u8", ".pls", ".xspf"):
    f = os.path.join(tmp, "pl" + ext); playlist_io.write_playlist(f, items)
    back = playlist_io.read_playlist(f)
    assert [b["path"] for b in back] == [wav, "http://x/stream"], (ext, back)
print("playlist io OK")

# ---- Qt app
from PySide6.QtWidgets import QApplication
from PySide6.QtCore import QEventLoop
app = QApplication(sys.argv)
from database import Database
import styles
db = Database()
db.set("muted", True)
db.set("library_folders", [os.path.join(tmp, "Music")])
styles.apply_theme(app, True)
from ui_main import MainWindow
w = MainWindow(db)
w.show()

def pump(sec):
    end = time.time() + sec
    while time.time() < end:
        app.processEvents(QEventLoop.AllEvents, 50); time.sleep(0.01)

pump(4)
print("library tracks:", db.track_count())
print("collection rows:", w.collection.model.rowCount())
print("smart top rated:", len(db.evaluate_smart({"match": "all", "rules": [{"field": "Rating", "op": "at least", "value": "4"}], "order": "Artist"})))
for g in range(w.collection.grouping.count()):
    w.collection.grouping.setCurrentIndex(g); pump(0.1)
w.collection.search.setText('artist:"Artist X" format:flac'); pump(0.6)
print("search rows:", w.collection.model.rowCount())

# add to playlist and play
w.add_paths([os.path.join(tmp, "Music")], "replace_play"); pump(2)
m = w.current_view().pmodel
print("playlist items:", len(m.items), "state:", w.engine.state, "rate:", w.engine.rate, "err-state")
pump(2)
print("pos after 2s:", round(w.engine.position(), 2), "playing:", (w.play_item or {}).get("title"))
print("spectrum max:", float(w.engine.spectrum(40).max()))
w.engine.seek(3.0); pump(1.5)
print("after seek pos:", round(w.engine.position(), 2), "item:", (w.play_item or {}).get("title"))
pump(3)
print("after gapless transition:", (w.play_item or {}).get("title"), round(w.engine.position(), 2))
w.engine.set_crossfade(2.0)
w.engine.pause(); pump(0.6); print("paused:", w.engine.state)
w.engine.resume(); pump(0.4); print("resumed:", w.engine.state)
w.stop(); pump(0.6); print("stopped:", w.engine.state)

# dialogs construct

from ui_settings import SettingsDialog
from ui_smart_playlist import SmartPlaylistDialog
from ui_cover_manager import CoverManagerDialog
from ui_tag_editor import TagEditorDialog
w.show_equalizer(); w.studio.choose("Rock"); print("eq:", w.engine.dsp_settings.enabled, w.engine.dsp_settings.gains[:3])
assert w.engine.dsp_settings.enabled and w.engine.dsp_settings.gains[0] > 0
w.show_panel("collection"); w.collection.switch.set_current("grid"); pump(1); print("grid albums:", len(w.collection.grid.amodel.albums))
SettingsDialog(db, w.engine, w.scanner, w.scrobbler, w)
sp = SmartPlaylistDialog(db, parent=w); sp._apply_template(1); sp.update_preview(); print("smart preview:", sp.preview.text())
cm = CoverManagerDialog(db, w); pump(0.5); print("cover albums:", cm.list.count(), cm.count.text())
te = TagEditorDialog([wav, flac], w); print("tag editor title field:", repr(te.edits["title"].text()), te.edits["album"].text())
w.apply_settings()
db.set("theme", "light"); w.apply_settings()
w.quit_app(); pump(0.5)
print("SMOKE TEST DONE", flush=True)
os._exit(0)
