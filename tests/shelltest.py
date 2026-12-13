"""Header, sidebar, output picker, About, keyboard shortcuts, notifications and log viewer.

Runs offscreen on a temporary profile with made-up music.  Every check prints OK or FAIL.
"""
import ctypes
import os
import sys
import tempfile
import time
import wave

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
tmp = tempfile.mkdtemp(prefix="aura_shell_")
os.environ["APPDATA"] = os.path.join(tmp, "appdata")
os.environ["LOCALAPPDATA"] = os.path.join(tmp, "local")
os.environ["QT_QPA_PLATFORM"] = "offscreen"
os.environ["QT_QPA_FONTDIR"] = os.path.join(os.environ.get("WINDIR", "C:\\Windows"), "Fonts")     # widths as on the screen

import numpy as np
from PySide6.QtCore import QPoint, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLabel, QMessageBox, QStyle

failed = []


def check(name: str, ok, detail="") -> None:
    print(("OK   " if ok else "FAIL ") + name + (f"  [{detail}]" if detail != "" else ""))
    if not ok:
        failed.append(name)


import tagging
for k in range(8):
    path = os.path.join(tmp, "Music", f"{k + 1:02d}.wav")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tone = (0.1 * np.sin(2 * np.pi * 440 * np.arange(44100 * 30) / 44100) * 32767).astype("<i2")
    with wave.open(path, "wb") as f:
        f.setnchannels(2)
        f.setsampwidth(2)
        f.setframerate(44100)
        f.writeframes(np.repeat(tone[:, None], 2, 1).tobytes())
    tagging.write_tags(path, {"title": f"Song {k}", "artist": f"Artist {k % 2}", "album": "Album", "track": str(k + 1)})

import logging

import logger
logger.start()
app = QApplication(sys.argv[:1])
logging.getLogger("main").info("Starting the shell test")
import shortcuts
import styles
import ui_main
from brand import APP_NAME, VERSION
from database import Database
from lyrics_and_meta import shutdown_workers
from shortcuts import ACTIONS, DEFAULTS, manager

db = Database()
check("notifications are off in a new profile", db.get("track_notifications") == "off")
db.set_many({"muted": False, "volume": 50, "media_keys": False, "minimize_to_tray": False, "lyrics_autofetch": False,
             "artist_info_autofetch": False, "covers_autofetch": False, "library_folders": [os.path.join(tmp, "Music")]})
styles.apply_theme(app, db.get("theme"))
w = ui_main.MainWindow(db)
w.engine.set_muted(True)
w.engine.set_muted = lambda muted: None         # the buttons work, the speakers stay silent
w.resize(1360, 860)
w.show()
w.activateWindow()


def pump(sec: float, until=None) -> bool:
    end = time.time() + sec
    while time.time() < end:
        app.processEvents()
        if until is not None and until():
            return True
        time.sleep(0.003)
    return until is None or bool(until())


def focus(widget) -> None:
    """Make the window of *widget* the active one, as a click would, and give it the focus:
    window shortcuts only work in the active window."""
    window = widget.window()
    window.activateWindow()
    pump(1, lambda: app.activeWindow() is window)
    widget.setFocus()
    pump(0.02)


dialogs = []
w._run_dialog = lambda dialog: (styles.tint_dialog(dialog), dialogs.append(dialog), dialog.show(), pump(0.1))
pump(15, lambda: len(w.collection.tracks) == 8)
w.add_paths([os.path.join(tmp, "Music")], "replace_play")
pump(6, lambda: w.engine.state == "playing")
model = w.current_view().pmodel
check("plays", w.engine.state == "playing" and len(model.items) == 8, f"{len(model.items)} tracks")

# ---------------------------------------------------------------- header
titles = [a.text() for a in w.menu_bar.actions()]


def all_items(menu):
    for action in menu.actions():
        if action.menu():
            yield from all_items(action.menu())
        yield action


items = [a for top in w.menu_bar.actions() for a in all_items(top.menu())]
check("five menus", titles == ["File", "Playback", "Tools", "View", "Help"], titles)
check('no "&" in any menu text', not any("&" in a.text() for a in items) and not any("&" in t for t in titles),
      f"{len(items)} items")
hint = QStyle.StyleHint.SH_UnderlineShortcut
check("no underlines", app.style().styleHint(hint) == 0 and w.menu_bar.style().styleHint(hint, None, w.menu_bar) == 0)
for theme in styles.THEMES:
    w.set_theme(theme)
check("none after switching through the themes either", app.style().styleHint(hint) == 0
      and w.menu_bar.style().styleHint(hint, None, w.menu_bar) == 0)
w.set_theme("obsidian")
sources = {f: open(os.path.join(ROOT, f), encoding="utf-8").read() for f in os.listdir(ROOT)
           if f.endswith((".py", ".iss", ".bat", ".txt"))}
check('"Pro Music Collection" is gone', not any("pro music collection" in t.lower() for t in sources.values())
      and not any("pro music" in x.text().lower() for x in w.findChildren(QLabel)))

top = w.top
row = [top.logo, top.menu_bar, top.search, top.themes, top.b_eq, top.b_visual, top.b_mini, top.b_stage]
for width in (820, 980, 1360, 1900):
    w.resize(width, 860)
    pump(0.15)
    boxes = [x.geometry() for x in row]
    centres = {b.y() + b.height() / 2 for b in boxes}
    gaps = [b.x() - (a.x() + a.width()) for a, b in zip(boxes, boxes[1:])]
    off = boxes[2].x() + boxes[2].width() / 2 - top.width() / 2
    check(f"top row at {width}: one line, nothing overlaps", max(centres) - min(centres) <= 0.5 and min(gaps) >= 8
          and all(g == 8 for g in gaps[3:]) and gaps[0] == 8, f"gaps {gaps}, centres {sorted(centres)}")
    if width >= 1300:
        check(f"command bar in the middle at {width}", abs(off) <= 1, f"{off:+.1f} px, {boxes[2].width()} wide")
    header = w.header
    right = header.b_output.mapTo(header, QPoint(header.b_output.width(), 0)).x()
    check(f"output button visible at {width}", header.b_output.isVisible() and right <= header.width() - 8)
w.resize(1360, 860)
pump(0.1)

QTest.mouseClick(top.logo, Qt.LeftButton)
about = dialogs.pop()
texts = [x.text() for x in about.findChildren(QLabel)]
check("a click on the logo opens About", type(about).__name__ == "AboutDialog" and "Made by Jaideep" in texts
      and f"Version {VERSION}" in texts and APP_NAME in texts)
check("About: logo, formats, keys", not about.logo.pixmap().isNull() and any("FLAC" in t for t in texts)
      and "Ctrl+K" in texts and any("kHz" in t for t in texts))
about.close()

# ---------------------------------------------------------------- sidebar
rail = w.rail
places = [(b.geometry().x(), b.geometry().y(), b.width(), b.height()) for b in rail.buttons.values()]
check("six entries of 68 x 62", len(places) == 6 and all(p[2:] == (68, 62) for p in places)
      and len({b[1] - a[1] for a, b in zip(places, places[1:])}) == 1, places[:2])


def shape(button):
    """First and last row and column in which icon or text are."""
    image = button.grab().toImage()
    back = image.pixelColor(34, 3)

    def ink(x, y):
        c = image.pixelColor(x, y)
        return abs(c.red() - back.red()) + abs(c.green() - back.green()) + abs(c.blue() - back.blue()) > 90

    dots = [(x, y) for y in range(3, image.height() - 3) for x in range(6, image.width() - 3) if ink(x, y)]
    return (min(y for _, y in dots), max(y for _, y in dots), min(x for x, _ in dots), max(x for x, _ in dots))


moved = []
for key, button in rail.buttons.items():
    other = "collection" if key != "collection" else "context"
    w.show_panel(other)
    pump(0.05)
    before = shape(button)
    w.show_panel(key)
    pump(0.05)
    now = shape(button)
    if max(abs(a - b) for a, b in zip(now, before)) > 1 or [(b.geometry().x(), b.geometry().y(), b.width(), b.height())
                                   for b in rail.buttons.values()] != places:
        moved.append((key, before, now))
check("nothing moves when the tab changes", not moved, moved)
w.resize(820, 560)
pump(0.15)
last = rail.buttons["insights"]
check("all six fit into the smallest window", (w.width(), w.height()) == (820, 560)
      and last.geometry().bottom() < rail.height() and len({b.height() for b in rail.buttons.values()}) == 1,
      f"{w.width()}x{w.height()}, cards {last.height()} high")
w.resize(1360, 860)
w.show_panel("collection")
pump(0.1)

# ---------------------------------------------------------------- output picker
real_run, shown = ui_main.Menu.run, []
ui_main.Menu.run = lambda menu, pos: shown.append(menu)
QTest.mouseClick(w.header.b_output, Qt.LeftButton)
menu = shown.pop()
entries = [a for a in menu.actions() if a.text()]
outputs = w.engine.outputs()
check("picker: Windows default, every output, refresh", entries[0].text() == "System Default (Auto-Follow Windows)"
      and entries[0].isChecked() and len(entries) == max(1, len(outputs)) + 2 and entries[-1].text() == "Refresh Devices",
      f"{len(outputs)} outputs")
check("the output in use is in the tooltip", w.engine.output_name() in w.header.b_output.toolTip(), w.header.b_output.toolTip())
if outputs:
    at = w.engine.position()
    entries[1].trigger()
    pump(0.4)
    picked = outputs[0]
    check("picking one stores it and goes on playing", (db.get("output_device"), db.get("output_endpoint")) == picked[::-1]
          or db.get("output_endpoint") == picked.endpoint, db.get("output_device"))
    check("without a jump", w.engine.state in ("playing", "paused") and at <= w.engine.position() < at + 1.5,
          f"{at:.2f} -> {w.engine.position():.2f}")
    w.show_outputs()
    marks = [a.isChecked() for a in shown.pop().actions() if a.text()]
    check("the check mark has moved", marks[1] and sum(marks) == 1)
    w.show_settings("Playback")
    dialog = dialogs.pop()
    check("Settings shows the same output", dialog.device.currentData() == (picked.label, picked.endpoint)
          and dialog.device.itemText(0) == "System Default (Auto-Follow Windows)", dialog.device.currentText())
    dialog.device.setCurrentIndex(0)
    dialog.device.activated.emit(0)
    dialog.save()
    pump(0.3)
    check("Settings switches back to following Windows", db.get("output_device") == "" and not w.engine.device_name)
    dialog.close()
db.set_many({"output_device": "Old Headset", "output_endpoint": "{gone}"})
w.show_settings("Playback")
dialog = dialogs.pop()
dialog.save()
check("a missing output stays the choice", "not connected" in dialog.device.currentText()
      and db.get("output_endpoint") == "{gone}", dialog.device.currentText())
dialog.close()
w.set_output()
ui_main.Menu.run = real_run
pump(0.2)
if w.engine.state != "playing":
    w.play_pause()
    pump(1, lambda: w.engine.state == "playing")

# ---------------------------------------------------------------- shortcuts: at work
used = [k for a in ACTIONS for k in a.keys]
check("no key twice in the defaults", len(used) == len(set(used)), f"{len(ACTIONS)} commands, {len(used)} keys")
focus(w.current_view())


def title() -> str:
    return (w.play_item or {}).get("title", "")


def press(target, key, held=Qt.NoModifier, wait=0.06) -> None:
    QTest.keyClick(target, key, held)
    pump(wait)


view = w.current_view()
before = title()
press(view, Qt.Key_N, wait=0.5)
check("N: next track", title() != before, f"{before} -> {title()}")
after = title()
press(view, Qt.Key_Right, Qt.ControlModifier, 0.5)
check("Ctrl+Right as well", title() != after)
press(view, Qt.Key_M)
check("M mutes", w.b_mute.isChecked())
press(view, Qt.Key_M)
press(view, Qt.Key_S)
check("S shuffles", w.shuffle and w.act_shuffle.isChecked())
press(view, Qt.Key_S)
mode = w.repeat_mode
press(view, Qt.Key_R)
check("R changes the repeat mode", w.repeat_mode == (mode + 1) % 4)
w.set_repeat(mode)
at = w.engine.position()
press(view, Qt.Key_Right, wait=0.3)
check("Right: 5 s further in the playlist too", at + 4.5 < w.engine.position() < at + 6.5, f"{at:.1f} -> {w.engine.position():.1f}")
press(view, Qt.Key_Space, wait=0.6)
check("Space pauses", w.engine.state == "paused")
press(view, Qt.Key_Space, wait=0.4)
check("Space goes on", w.engine.state == "playing")
for i, key in enumerate(("context", "collection", "playlists", "files", "streaming"), 1):
    press(view, Qt.Key(Qt.Key_0.value + i), Qt.AltModifier)
    if not rail.buttons[key].isChecked():
        check(f"Alt+{i}", False, key)
press(view, Qt.Key_2, Qt.AltModifier)

state = (title(), w.engine.state, w.b_mute.isChecked(), w.shuffle, w.repeat_mode, w.volume.value())
for field in (w.pl_filter, w.collection.search):
    field.setFocus()
    for char in "m s r n p ":
        QTest.keyClick(field, char)
    for key in (Qt.Key_Up, Qt.Key_Down, Qt.Key_Left, Qt.Key_Right):
        QTest.keyClick(field, key)
    pump(0.1)
    now = (title(), w.engine.state, w.b_mute.isChecked(), w.shuffle, w.repeat_mode, w.volume.value())
    check("typing into a search field changes nothing else", field.text() == "m s r n p " and now == state, repr(field.text()))
    field.clear()
pump(0.6)
tree = w.collection.tree
tree.setFocus()
tree.setCurrentIndex(tree.model().index(0, 0))
row_before = tree.currentIndex()
QTest.keyClick(tree, Qt.Key_Down)
check("Down in the library moves the row, not the volume", tree.currentIndex() != row_before and w.volume.value() == state[5])
w.open_palette()
pump(0.1)
palette = w._palette
field = palette.input
for char in "nm s":
    QTest.keyClick(field, char)
pump(0.1)
check("typing into the command palette changes nothing else", palette.isVisible() and field.text() == "nm s"
      and (title(), w.engine.state, w.b_mute.isChecked(), w.shuffle, w.repeat_mode, w.volume.value()) == state)
QTest.keyClick(field, Qt.Key_K, Qt.ControlModifier)
pump(0.1)
check("Ctrl+K closes the palette again", not palette.isVisible())

# ---------------------------------------------------------------- shortcuts: changing them
focus(w.current_view())
w.show_settings("Keyboard Shortcuts")
dialog = dialogs.pop()
page, table = dialog.shortcuts, dialog.shortcuts.table
focus(dialog.shortcuts.filter)
check("the tab is there, with three columns", dialog.tabs.tabText(dialog.tabs.currentIndex()) == "Keyboard Shortcuts"
      and [table.horizontalHeaderItem(i).text() for i in range(table.columnCount())] == ["Action", "Category", "Shortcut"]
      and table.rowCount() == len(ACTIONS))
page.filter.setFocus()
visible = lambda: [ACTIONS[r].id for r in range(table.rowCount()) if not table.isRowHidden(r)]
QTest.keyClicks(page.filter, "volume")
check("filter by name", visible() == ["volume_up", "volume_down"], visible())
page.filter.clear()
QTest.keyClicks(page.filter, "ctrl+k")
check("filter by key", visible() == ["palette"], visible())
page.filter.clear()
check("no filter: everything", len(visible()) == len(ACTIONS))


def record(action_id: str, key, held=Qt.NoModifier):
    cell = page.cells[action_id]
    QTest.mouseClick(cell, Qt.LeftButton, Qt.NoModifier, QPoint(20, cell.height() // 2))
    assert cell.recording
    QTest.keyClick(cell, key, held)
    pump(0.02)
    return cell


cell = record("mute", Qt.Key_0, Qt.ControlModifier)
check("a click records the next combination", page.keys["mute"] == ("Ctrl+0",) and not cell.recording, page.keys["mute"])
check("a changed row has a reset button, others do not", cell.b_reset.isVisibleTo(cell)
      and not page.cells["stop"].b_reset.isVisibleTo(page.cells["stop"]))
cell = record("stop", Qt.Key_Escape)
check("Esc only ends the recording", page.keys["stop"] == ("Ctrl+S",) and not cell.recording and dialog.isVisible())
cell = record("stop", Qt.Key_Tab)
check("Tab is refused with a reason", cell.recording and "Tab" in page.note.text(), page.note.text())
QTest.keyClick(cell, Qt.Key_Control)
check("a modifier alone does not end it", cell.recording)
QTest.keyClick(cell, Qt.Key_Return)
check("Enter does not close the dialog", cell.recording and dialog.isVisible())
cell.stop()
record("stop", Qt.Key_Space)
check("conflict: nothing changes before the answer", page.banner.isVisible() and "Play / Pause" in page.question.text()
      and page.keys["stop"] == ("Ctrl+S",) and page._delegate.lit == {page._rows["play_pause"]}, page.question.text())
QTest.mouseClick(page.b_keep, Qt.LeftButton)
check("Cancel leaves both", page.keys["stop"] == ("Ctrl+S",) and page.keys["play_pause"] == ("Space",)
      and not page.banner.isVisible() and not page._delegate.lit)
record("stop", Qt.Key_Space)
QTest.mouseClick(page.b_swap, Qt.LeftButton)
check("Swap exchanges them", page.keys["stop"] == ("Space",) and page.keys["play_pause"] == ("Ctrl+S",))
record("shuffle", Qt.Key_N)
QTest.mouseClick(page.b_take, Qt.LeftButton)
check("Reassign takes one key, the other one stays", page.keys["shuffle"] == ("N",)
      and page.keys["next_track"] == ("Ctrl+Right",))
cell = page.cells["repeat"]
QTest.mouseClick(cell.b_edit, Qt.LeftButton)
QTest.mouseClick(cell.b_clear, Qt.LeftButton)
check("None removes the shortcut", page.keys["repeat"] == () and not cell.recording)
QTest.mouseClick(page.cells["stop"].b_reset, Qt.LeftButton)
check("Reset asks if the default is in use by now", page.banner.isVisible() and "Play / Pause" in page.question.text())
QTest.mouseClick(page.b_swap, Qt.LeftButton)
check("after the swap both are defaults", page.keys["stop"] == ("Ctrl+S",) and page.keys["play_pause"] == ("Space",))
record("stage", Qt.Key_F9)
record("seek_forward", Qt.Key_Period, Qt.ControlModifier)

w.toggle_stage()
pump(0.2)
stage = w.stage
dialog.save()
pump(0.05)
check("menus show the new keys at once", [s.toString() for s in next(a for a in items if a.text() == "Stage Mode").shortcuts()]
      == ["F9"] and not next(a for a in items if a.text() == "Next Mode").shortcuts())
check("tooltips as well", "(Ctrl+0)" in w.b_mute.toolTip() and "(F9)" in top.b_stage.toolTip()
      and "(Ctrl+0)" in stage.b_mute.toolTip(), w.b_mute.toolTip())
focus(stage)
muted = w.b_mute.isChecked()
press(stage, Qt.Key_M)
check("the old key is dead in the stage", w.b_mute.isChecked() == muted)
press(stage, Qt.Key_0, Qt.ControlModifier)
check("the new one works in the stage", w.b_mute.isChecked() != muted)
press(stage, Qt.Key_F9, wait=0.3)
check("F9 closes the stage", not stage.isVisible())
dialog.close()
focus(view)
press(view, Qt.Key_0, Qt.ControlModifier)
check("and in the main window", w.b_mute.isChecked() == muted)
press(view, Qt.Key_R)
check("R does nothing any more", w.repeat_mode == mode)
check("only the differences are stored", set(db.get("custom_shortcuts")) ==
      {"mute", "shuffle", "next_track", "repeat", "stage", "seek_forward"}, db.get("custom_shortcuts"))
fresh = shortcuts.ShortcutManager()
fresh.load(Database())
check("they survive a restart", fresh.keys == manager().keys)
w.show_settings("Keyboard Shortcuts")
dialog = dialogs.pop()
QTest.mouseClick(dialog.shortcuts.b_reset_all, Qt.LeftButton)
dialog.shortcuts.media_keys.setChecked(False)
dialog.save()
check("Reset All", manager().keys == DEFAULTS and db.get("custom_shortcuts") == {})
dialog.close()
focus(view)

# ---------------------------------------------------------------- clear the playlist
asked = []
QMessageBox.question = staticmethod(lambda *a, **k: asked.append(a[-1]) or QMessageBox.No)
press(view, Qt.Key_Delete, Qt.ControlModifier | Qt.ShiftModifier)
check("Clear Playlist asks, and No is preselected", asked == [QMessageBox.No] and len(model.items) == 8)

# ---------------------------------------------------------------- notifications
toasts = []


class Tray:
    """Stands in for the icon: no message must reach the desktop of the user."""

    def __init__(self, real):
        self.real, self.tip = real, ""

    def isVisible(self):
        return True

    def showMessage(self, *args):
        toasts.append(args[:2])

    def setToolTip(self, text):
        self.tip = text

    def __getattr__(self, name):
        return getattr(self.real, name)


w.tray = Tray(w.tray)


def skip(times: int, every: float) -> None:
    for _ in range(times):
        w.next_track()
        pump(every)


w.set_repeat(2)
skip(5, 0.12)
check("the tooltip of the tray follows at once", w.tray.tip == f"{title()} — {w.play_item['artist']}", w.tray.tip)
pump(2.0)
check("off: five quick skips and 2 s of waiting, no message", not toasts)
db.set("track_notifications", "always")
skip(5, 0.12)
check("always: none while skipping", not toasts)
pump(2.0)
check("always: one, for the track that stays", len(toasts) == 1 and toasts[0][0] == title(), toasts)
toasts.clear()
w.next_track()
pump(0.3)
w.stop()
pump(1.8)
check("none after Stop", not toasts)
db.set("track_notifications", "tray")
w.play_pause()
pump(2.2)
check("tray: none while the window is visible", w.engine.state == "playing" and not toasts)
w.hide()
skip(5, 0.12)
pump(2.0)
check("tray: one while it is hidden", len(toasts) == 1, toasts)
w.show()
w.show_settings()
dialog = dialogs.pop()
check("Settings has the three choices", [dialog.notify.itemText(i) for i in range(dialog.notify.count())]
      == ["Off", "Only When Minimized to Tray", "Always"] and dialog.notify.currentData() == "tray")
dialog.close()

# ---------------------------------------------------------------- log
logging.getLogger("scanner").warning("Skipped a file: %s", "http://server/rest?u=me&t=secret&s=salt&id=5")
try:
    raise ValueError("made up for the test")
except ValueError:
    logging.getLogger("audio_engine").exception("Playback failed")
pump(0.3)
w.show_logs()
viewer = dialogs.pop()
text = viewer.view.toPlainText()
disk = open(logger.log_file(), encoding="utf-8").read()
check("viewer: start, output, warning and error, the same as on the disk", text.strip() == disk.strip()
      and all(x in text for x in ("Starting the shell test", "Audio output:", "Library scan finished", " WARNING ", " ERROR ")))
check("tokens are masked", "secret" not in disk and "salt" not in disk and "id=5" in disk)
check("the path is the one that was asked for", logger.log_file().endswith(os.path.join("AuraAudio", "logs", "aura_audio.log")))
buttons = list(viewer.filter.buttons.values())
check("three filters", [b.text() for b in buttons] == ["All", "Warnings & Errors", "Errors Only"])
QTest.mouseClick(buttons[2], Qt.LeftButton)
text = viewer.view.toPlainText()
check("Errors Only keeps the traceback with its error", " INFO " not in text and " WARNING " not in text
      and text.count("\n") >= 3 and "ValueError: made up" in text)
QTest.mouseClick(buttons[1], Qt.LeftButton)
text = viewer.view.toPlainText()
check("Warnings & Errors", " WARNING " in text and " ERROR " in text and " INFO " not in text)
logging.getLogger("x").warning("new line")
pump(2.5, lambda: "new line" in viewer.view.toPlainText())
check("follows what is written", viewer.view.toPlainText().endswith("new line"), viewer.count.text())
viewer.copy.click()
check("copy", app.clipboard().text().endswith("new line") and app.clipboard().text() == viewer.view.toPlainText())
for i in range(40):
    logging.getLogger("x").info("filler %d %s", i, "x" * 60000)
pump(3)
logging.getLogger("x").error("after the new file")
pump(3, lambda: viewer.view.toPlainText().endswith("after the new file"))
check("goes on when a new file is begun", os.path.exists(logger.log_file() + ".1")
      and viewer.view.toPlainText().endswith("after the new file"))
viewer.close()

# ---------------------------------------------------------------- icon
from PIL import Image
with Image.open(os.path.join(ROOT, "app.ico")) as ico:
    sizes = {s[0] for s in ico.ico.sizes()}
raw = open(os.path.join(ROOT, "app.ico"), "rb").read()
count = int.from_bytes(raw[4:6], "little")
png = sum(raw[int.from_bytes(raw[6 + 16 * i + 12:6 + 16 * i + 16], "little"):][:8] == b"\x89PNG\r\n\x1a\n" for i in range(count))
check("app.ico: all sizes, all PNG", {16, 24, 32, 48, 64, 128, 256} <= sizes and png == count, sorted(sizes))
if sys.platform == "win32":
    ctypes.windll.user32.PrivateExtractIconsW.restype = ctypes.c_uint
    handle = ctypes.c_void_p()
    got = ctypes.windll.user32.PrivateExtractIconsW(os.path.join(ROOT, "app.ico"), 0, 256, 256, ctypes.byref(handle), None, 1, 0)
    check("Windows can read it", got == 1 and handle.value)

w.quit_app()
shutdown_workers()
db.close()
logger.stop()
print("SHELL TEST", "FAILED: " + ", ".join(failed) if failed else "DONE")
sys.stdout.flush()
os._exit(bool(failed))
