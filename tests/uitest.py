"""Album grid, Studio Pro panel, stage volume, cursors, tooltips and the quick exit.

Runs offscreen on a temporary profile with made-up music.  Every check prints OK or FAIL.
"""
import io
import os
import sys
import tempfile
import time
import wave

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
tmp = tempfile.mkdtemp(prefix="aura_ui_")
os.environ["APPDATA"] = os.path.join(tmp, "appdata")
os.environ["LOCALAPPDATA"] = os.path.join(tmp, "local")         # the log must not go to the user's own
os.environ["QT_QPA_PLATFORM"] = "offscreen"

import numpy as np
from PIL import Image
from PySide6.QtCore import QEvent, QObject, QPoint, QPointF, Qt
from PySide6.QtGui import QHelpEvent, QWheelEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QToolTip, QWidget

failed = []


def check(name: str, ok, detail="") -> None:
    print(("OK   " if ok else "FAIL ") + name + (f"  [{detail}]" if detail != "" else ""))
    if not ok:
        failed.append(name)


# ---------------------------------------------------------------- music
ALBUMS = [("Short", "Anna", 2001, 3), ("An Album With A Very Long Name That Never Fits On A Card", "Anna", 2005, 2),
          ("Short", "Boris", 1999, 2), ("Everybody", "", 2010, 3)]


def tone(path: str) -> None:
    t = np.arange(44100 * 8) / 44100
    d = (0.1 * np.sin(2 * np.pi * 440 * t) * 32767).astype("<i2")
    with wave.open(path, "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(44100)
        w.writeframes(np.repeat(d[:, None], 2, 1).tobytes())


import tagging
for i, (album, artist, year, n) in enumerate(ALBUMS):
    folder = os.path.join(tmp, "Music", f"{i} {artist or 'Various'}")
    os.makedirs(folder)
    pic = io.BytesIO()
    Image.new("RGB", (700, 700), (40 * i + 30, 90, 200 - 40 * i)).save(pic, "PNG")
    for k in range(n):
        path = os.path.join(folder, f"{k + 1:02d}.wav")
        tone(path)
        tagging.write_tags(path, {"title": f"Song {i}{k}", "artist": artist or f"Guest {k}", "album": album,
                                  "year": str(year), "track": str(k + 1)})
        if i != 2:
            tagging.write_cover(path, pic.getvalue())

app = QApplication(sys.argv[:1])
import styles
from database import Database
from lyrics_and_meta import shutdown_workers
from ui_main import MainWindow

db = Database()
db.set_many({"muted": False, "volume": 50, "media_keys": False, "minimize_to_tray": False,
             "lyrics_autofetch": False, "artist_info_autofetch": False, "covers_autofetch": False,
             "library_folders": [os.path.join(tmp, "Music")], "library_view": "list"})
styles.apply_theme(app, db.get("theme"))


class Windows(QObject):
    """Every window that appears: a part shown before it has a parent flashes up as one."""
    seen: set[str] = set()

    def eventFilter(self, obj, event) -> bool:
        if event.type() == QEvent.Show and isinstance(obj, QWidget) and obj.isWindow():
            self.seen.add(type(obj).__name__ if not obj.inherits("QTipLabel") else "QTipLabel")
        return False


windows = Windows()
app.installEventFilter(windows)
w = MainWindow(db)
w.engine.set_muted(True)
w.engine.set_muted = lambda muted: None         # the buttons work, the speakers stay silent
w.resize(1360, 860)
w.show()


def pump(sec: float, until=None) -> bool:
    end = time.time() + sec
    while time.time() < end:
        app.processEvents()
        if until is not None and until():
            return True
        time.sleep(0.003)
    return until is None or bool(until())


pump(15, lambda: len(w.collection.tracks) == 10)
check("library scanned", len(w.collection.tracks) == 10, len(w.collection.tracks))
check("window title", "AURA AUDIO" in w.windowTitle(), w.windowTitle())
pump(1.5)

# ---------------------------------------------------------------- album grid
panel = w.collection
w.show_panel("collection")
QTest.mouseClick(panel.switch.buttons["grid"], Qt.LeftButton)
g = panel.grid
pump(6, lambda: sum(v[0] is not None for v in g.thumbs._items.values()) == 3)
check("grid replaces the list", g.isVisible() and not panel.tree.isVisible())
names = [(a.title, a.artist, a.year, len(a.tracks)) for a in g.amodel.albums]
check("albums", [n[:2] for n in names] == [("Short", "Anna"), (ALBUMS[1][0], "Anna"), ("Short", "Boris"),
                                          ("Everybody", "Various Artists")], names)
check("covers loaded, one album has none", sum(v[0] is not None for v in g.thumbs._items.values()) == 3)
pm = next(v[0] for v in g.thumbs._items.values() if v[0] is not None)
check("thumbnail has the size it is drawn in", pm.width() == g.cover_px(), f"{pm.width()} px")
check("uniform sizes, pixel scrolling, only wanted columns",
      g.uniformItemSizes() and g.verticalScrollMode() == g.ScrollMode.ScrollPerPixel
      and g.visualRect(g.amodel.index(0)).y() == g.visualRect(g.amodel.index(1)).y(), f"{g.columns} columns")


def click(view, row, kind=QTest.mouseClick, button=Qt.LeftButton):
    kind(view.viewport(), button, Qt.NoModifier, view.visualRect(view.model().index(row, 0)).center())


model = w.current_view().pmodel
click(g, 0)
pump(0.9)
check("single click shows the tracks", panel.preview.isVisible() and panel.preview.list.count() == 3
      and not model.items, panel.preview.title.text())
click(g, 0, QTest.mouseClick)
click(g, 0, QTest.mouseDClick)
pump(4, lambda: w.engine.state == "playing")
first = [it["path"] for it in model.items]
check("double click loads the album and plays it", first == g.amodel.albums[0].paths()
      and w.play_item is model.items[0] and w.engine.state == "playing", f"{len(first)} tracks")
click(g, 0, QTest.mouseDClick)
pump(1)
check("a second double click adds nothing twice", len(model.items) == 3)

menu_texts = []
import ui_main
real_run = ui_main.Menu.run


def fake_run(menu, _pos):
    menu_texts[:] = [a.text() for a in menu.actions() if a.text()]
    fake_run.menu = menu


ui_main.Menu.run = fake_run
g.setCurrentIndex(g.amodel.index(2))
panel._album_menu(QPoint(5, 5))
check("context menu", {"Play Now", "Queue Next", "Edit Tags…", "Fetch Cover Art"} <= set(menu_texts), menu_texts)
next(a for a in fake_run.menu.actions() if a.text() == "Queue Next").trigger()
pump(2, lambda: len(model.items) == 5)
check("Queue Next puts the album behind the playing track",
      [it["album"] for it in model.items] == ["Short"] * 5 and model.items[1]["artist"] == "Boris"
      and len(w.user_queue) == 2)
ui_main.Menu.run = real_run

panel.search.setText("Song 31")
pump(1)
check("search filters the cards, each still the whole album",
      [(a.title, len(a.tracks)) for a in g.amodel.albums] == [("Everybody", 3)], panel.count.text())
g.setCurrentIndex(g.amodel.index(0))
g._clicked(g.amodel.index(0))
pump(0.9)
check("the found song is selected in the preview", [p[-6:] for p in panel.preview.list.selected_paths()] == ["02.wav"])
QTest.mouseClick(panel.switch.buttons["list"], Qt.LeftButton)
pump(0.2)
check("the search works in the list as well", panel.tree.isVisible() and "1 track " in panel.count.text()
      and not panel.preview.isVisible(), panel.count.text())
panel.search.clear()
QTest.mouseClick(panel.switch.buttons["grid"], Qt.LeftButton)
pump(0.6)
check("cleared search shows everything", len(g.amodel.albums) == 4)
check("the view is remembered", db.get("library_view") == "grid")


# ---------------------------------------------------------------- tooltips and cursors
def tip(view, pos: QPoint) -> str:
    """The tooltip that resting the mouse at *pos* brings up."""
    event = QHelpEvent(QEvent.ToolTip, pos, view.viewport().mapToGlobal(pos))
    app.sendEvent(view.viewport(), event)
    pump(0.02)
    return QToolTip.text() if QToolTip.isVisible() else ""


long_row = next(i for i, a in enumerate(g.amodel.albums) if len(a.title) > 30)
check("tooltip for a name that does not fit", ALBUMS[1][0] in tip(g, g.visualRect(g.amodel.index(long_row)).center()))
check("the next card with a short name hides it", tip(g, g.visualRect(g.amodel.index(0)).center()) == ""
      and not QToolTip.isVisible())
tip(g, g.visualRect(g.amodel.index(long_row)).center())
app.sendEvent(g.viewport(), QEvent(QEvent.Leave))
check("no tooltip beside the cards", tip(g, QPoint(g.viewport().width() - 2, g.viewport().height() - 2)) == "")
QTest.mouseClick(panel.switch.buttons["list"], Qt.LeftButton)
pump(0.3)
tree = panel.tree
panel._expand_all(panel.model.invisibleRootItem())
pump(0.1)
rows = []


def walk(parent):
    for r in range(tree.model().rowCount(parent)):
        index = tree.model().index(r, 0, parent)
        rows.append(index)
        walk(index)


walk(tree.rootIndex())
short = next(i for i in rows if i.data() == "Short (2001)")
check("list: no tooltip for text that fits", tip(tree, tree.visualRect(short).center()) == "", short.data())
check("list: no ToolTipRole in the model", all(i.data(Qt.ToolTipRole) is None for i in rows))
w.splitter.setSizes([230, 1000])
pump(0.2)
long_index = next(i for i in rows if "Very Long" in i.data())
check("list: tooltip for text that is cut off", "Very Long" in tip(tree, tree.visualRect(long_index).center()
                                                                  if tree.visualRect(long_index).width() < 400 else
                                                                  QPoint(120, tree.visualRect(long_index).center().y())))
view = w.current_view()
empty = QPoint(view.viewport().width() // 2, view.viewport().height() - 10)
check("playlist: empty area has no tooltip", tip(view, empty) == "" and not QToolTip.isVisible())
check("arrow cursor over list, grid and playlist",
      all(v.viewport().cursor().shape() == Qt.ArrowCursor and v.viewport().testAttribute(Qt.WA_SetCursor)
          for v in (tree, g, view, panel.preview.list)))

# ---------------------------------------------------------------- Studio Pro
QTest.keyClick(w, Qt.Key_E, Qt.ControlModifier)
pump(0.2)
s = w.studio
check("Ctrl+E opens the panel inside the window", s is not None and s.isVisible() and s.window() is w
      and w.b_eq.isChecked())
check("12 faders and 5 knobs", len(s.faders) + 1 == 12 and len(s.knobs) == 5)
from dsp import EQ_PRESETS, PRO_PRESETS
check("presets of the order", {"Audiophile Reference (Flat)", "Studio Master", "Harman Curve", "Acoustic Clarity",
                               "Deep Bass", "Vocal Presence"} <= {s.preset.itemText(i) for i in range(s.preset.count())},
      list(PRO_PRESETS))
for name in EQ_PRESETS:
    s.choose(name)
    if s.preset.currentText() != name or not s.sound.same_sound(EQ_PRESETS[name]):
        check(f"preset {name}", False)
s.choose("Audiophile Reference (Flat)")
start, target = s.curve.node(4).toPoint(), QPointF(s.curve.node(4).x(), s.curve._y(8)).toPoint()
QTest.mousePress(s.curve, Qt.LeftButton, Qt.NoModifier, start)
from PySide6.QtGui import QMouseEvent
app.sendEvent(s.curve, QMouseEvent(QEvent.MouseMove, QPointF(target), QPointF(s.curve.mapToGlobal(target)),
                                   Qt.NoButton, Qt.LeftButton, Qt.NoModifier))
QTest.mouseRelease(s.curve, Qt.LeftButton, Qt.NoModifier, target)
check("dragging a node moves its fader and the sound", abs(s.faders[4].value() - 80) <= 4
      and abs(w.engine.dsp_settings.gains[4] - 8) < 0.5 and s.preset.currentText() == "Custom",
      f"{s.faders[4].value() / 10} dB")
s.faders[7].setValue(-60)
check("moving a fader moves its node", abs(s.curve.node(7).y() - s.curve._y(-6)) < 0.01
      and w.engine.dsp_settings.gains[7] == -6)
s.k_width.setValue(150)
s.k_feed.setValue(30)
s.k_sub.setValue(40)
s.k_trim.setValue(-35)
s.k_q.setValue(200)
d = w.engine.dsp_settings
check("knobs", (d.width, d.crossfeed, d.sub_bass, d.trim, d.q) == (150, 30, 40, -3.5, 2.0))
QTest.mouseClick(s.power, Qt.LeftButton)
check("ENABLE DSP off", not w.engine.dsp_settings.enabled and not s.fader_box.lit)
QTest.mouseClick(s.power, Qt.LeftButton)
s.save_preset("My Room")
check("custom preset", s.preset.currentText() == "My Room" and "My Room" in db.eq_presets()
      and s.b_delete.isEnabled())
s.flush()
import dsp
check("settings survive a restart", dsp.load_settings(db) == w.engine.dsp_settings and w.engine.dsp_settings.enabled)
t0 = time.perf_counter()
for i in range(200):
    s.faders[3].setValue(-120 + i)
    s.curve.repaint()
ms = (time.perf_counter() - t0) / 200 * 1000
check("one step of a drag, painted", ms < 8, f"{ms:.2f} ms")
QTest.keyClick(w, Qt.Key_E, Qt.ControlModifier)
pump(0.1)
check("Ctrl+E closes it again", not s.isVisible() and w.body.isVisible() and not w.b_eq.isChecked())

# ---------------------------------------------------------------- stage
w.toggle_stage()
pump(0.6)
st = w.stage
check("stage shows the volume", st.volume.value() == 50 and st.vol_label.text().startswith("50%\n−12.0 dB"),
      st.vol_label.text().replace("\n", " "))
QTest.keyClick(st, Qt.Key_Up)
pump(0.05)
check("Up: louder, with the display on the screen", w.volume.value() == 52 and st.volume.value() == 52
      and st.hud.isVisible())
for _ in range(3):
    QTest.keyClick(st, Qt.Key_Down)
check("Down: quieter", w.volume.value() == 46 == st.volume.value() and w.vol_label.text() == "46%")
at = QPointF(st.volume.rect().center())
app.sendEvent(st.volume, QWheelEvent(at, QPointF(st.volume.mapToGlobal(at.toPoint())), QPoint(), QPoint(0, 120),
                                     Qt.NoButton, Qt.NoModifier, Qt.NoScrollPhase, False))
check("wheel over the slider", w.volume.value() == 48 == st.volume.value(), w.volume.value())
QTest.keyClick(st, Qt.Key_M)
check("M mutes", w.b_mute.isChecked() and st.b_mute.isChecked() and "muted" in st.vol_label.text())
QTest.keyClick(st, Qt.Key_Up)
check("louder again ends the mute", not w.b_mute.isChecked() and not st.b_mute.isChecked())
QTest.mouseClick(st.volume, Qt.LeftButton, Qt.NoModifier, QPoint(st.volume.width() - 1, st.volume.height() // 2))
check("a click at the end of the slider", w.volume.value() == 100 and "0.0 dB" in st.vol_label.text())
pump(2, lambda: not st.hud.isVisible())
check("the display disappears by itself", not st.hud.isVisible())
st.setCursor(Qt.BlankCursor)            # as after some seconds without a movement
st.close()
pump(0.2)
check("pointer is visible after the stage", st.cursor().shape() != Qt.BlankCursor and app.overrideCursor() is None)

for key in ("insights", "files", "streaming", "context"):
    w.show_panel(key)
    pump(0.2)
check("no part of the window flashed up as a window of its own",
      windows.seen <= {"MainWindow", "StageWindow", "QTipLabel"}, sorted(windows.seen))

# ---------------------------------------------------------------- source rules
text = {f: open(os.path.join(ROOT, f), encoding="utf-8").read() for f in os.listdir(ROOT) if f.endswith(".py")}
check("no graphics effects", not any("QGraphicsDropShadowEffect(" in t or "setGraphicsEffect" in t for t in text.values()))
check("no window cursor left over", app.overrideCursor() is None)

# ---------------------------------------------------------------- exit
t0 = time.perf_counter()
w.quit_app()
shutdown_workers()
db.close()
done = tagging.writes.finish(5.0)
ms = (time.perf_counter() - t0) * 1000
check("everything saved and closed in under 150 ms", ms < 150 and done and not w.isVisible(), f"{ms:.0f} ms")
print("UI TEST", "FAILED: " + ", ".join(failed) if failed else "DONE")
sys.stdout.flush()
os._exit(bool(failed))
