"""Keyboard shortcuts: every command of the program, its default keys and the user's own.

ACTIONS is the only place where keys are written down.  Menus, the stage, the mini-player,
tooltips, the command palette, Settings and the About dialog all ask manager(), and follow
at once when the user changes something.

A command may have two default keys ("Ctrl+Right or N"); a key that the user records
replaces both.  The setting custom_shortcuts holds only what differs from the defaults:
    {"mute": ["Ctrl+0"], "stop": []}          [] = no key
"""
from __future__ import annotations

import logging
import time
from typing import NamedTuple

from PySide6.QtCore import QEvent, QObject, Qt, Signal
from PySide6.QtGui import QAction, QKeySequence, QShortcut
from PySide6.QtWidgets import (QAbstractButton, QAbstractItemView, QAbstractSlider, QAbstractSpinBox, QApplication,
                               QComboBox, QKeySequenceEdit, QLineEdit, QMenuBar, QPlainTextEdit, QTabBar, QTextEdit,
                               QWidget)
from shiboken6 import isValid

import automix

log = logging.getLogger(__name__)

PLAYBACK, VIEWS, LIBRARY, AUDIO = "Playback", "Navigation & Views", "Library & Queue", "Audio & DSP"
CATEGORIES = (PLAYBACK, VIEWS, LIBRARY, AUDIO)


class Action(NamedTuple):
    id: str
    name: str
    category: str
    keys: tuple[str, ...] = ()
    repeats: bool = False           # goes on while the key is held down


ACTIONS = [
    Action("play_pause", "Play / Pause", PLAYBACK, ("Space",)),
    Action("next_track", "Next Track", PLAYBACK, ("Ctrl+Right", "N")),
    Action("prev_track", "Previous Track", PLAYBACK, ("Ctrl+Left", "P")),
    Action("stop", "Stop", PLAYBACK, ("Ctrl+S",)),
    Action("seek_forward", "Seek Forward 5 s", PLAYBACK, ("Right",), True),
    Action("seek_back", "Seek Backward 5 s", PLAYBACK, ("Left",), True),
    Action("volume_up", "Volume Up", PLAYBACK, ("Up",), True),
    Action("volume_down", "Volume Down", PLAYBACK, ("Down",), True),
    Action("mute", "Mute", PLAYBACK, ("M",)),
    Action("shuffle", "Toggle Shuffle", PLAYBACK, ("S",)),
    Action("repeat", "Cycle Repeat", PLAYBACK, ("R",)),
    *(Action(f"mix_{kind}", f"Auto-Mix: {label}", PLAYBACK, (f"Ctrl+Shift+{i}",))
      for i, (kind, (label, _icon, _tip)) in enumerate(automix.MIXES.items(), 1)),

    Action("palette", "Command Palette", VIEWS, ("Ctrl+K",)),
    Action("stage", "Full-Screen Stage Mode", VIEWS, ("F11",)),
    Action("mini", "Mini-Player Dock", VIEWS, ("Ctrl+M",)),
    Action("equalizer", "Studio Pro Equalizer", VIEWS, ("Ctrl+E",)),
    Action("search", "Focus Search Bar", VIEWS, ("Ctrl+F",)),
    Action("view_context", "Switch to Now Playing", VIEWS, ("Alt+1",)),
    Action("view_collection", "Switch to Library", VIEWS, ("Alt+2",)),
    Action("view_playlists", "Switch to Playlists", VIEWS, ("Alt+3",)),
    Action("view_files", "Switch to Files", VIEWS, ("Alt+4",)),
    Action("view_streaming", "Switch to Streaming", VIEWS, ("Alt+5",)),
    Action("view_insights", "Switch to Insights", VIEWS, ("Alt+6",)),
    Action("library_layout", "Library: List / Album Grid", VIEWS, ("Ctrl+G",)),
    Action("jump_to_playing", "Jump to Playing Track", VIEWS, ("Ctrl+J",)),
    Action("next_theme", "Next Theme", VIEWS, ("Ctrl+Shift+T",)),
    Action("settings", "Settings", VIEWS, ("Ctrl+,",)),
    Action("logs", "Diagnostic Logs", VIEWS),
    Action("quit", "Quit", VIEWS, ("Ctrl+Q",)),

    Action("add_library_folder", "Add Music Folder", LIBRARY, ("Ctrl+O",)),
    Action("edit_tags", "Edit Track Tags", LIBRARY, ("F2",)),
    Action("cover_manager", "Open Cover Manager", LIBRARY, ("Ctrl+Shift+C",)),
    Action("clear_playlist", "Clear Playlist", LIBRARY, ("Ctrl+Shift+Del",)),
    Action("add_files", "Add Files to Playlist", LIBRARY, ("Ctrl+Shift+F",)),
    Action("add_folder", "Add Folder to Playlist", LIBRARY, ("Ctrl+Shift+O",)),
    Action("add_url", "Add Stream URL", LIBRARY),
    Action("new_playlist", "New Playlist", LIBRARY, ("Ctrl+N",)),
    Action("import_playlist", "Import Playlist", LIBRARY),
    Action("save_playlist", "Save Playlist As", LIBRARY, ("Ctrl+Shift+S",)),
    Action("rescan", "Rescan Library", LIBRARY, ("F5",)),

    Action("dsp", "Equalizer and DSP On / Off", AUDIO),
    Action("output", "Choose Audio Output", AUDIO),
    Action("visualizer", "Next Visualizer Style", AUDIO, ("Ctrl+B",)),
]
BY_ID = {a.id: a for a in ACTIONS}

Keys = dict[str, tuple[str, ...]]           # action id -> key combinations, "Ctrl+Right"
DEFAULTS: Keys = {a.id: a.keys for a in ACTIONS}


# ------------------------------------------------------------------- key combinations
def normal(text) -> str:
    """One key combination in the spelling Qt uses for files, "" if it is none."""
    sequence = QKeySequence.fromString(text, QKeySequence.PortableText) if isinstance(text, str) else QKeySequence()
    if sequence.count() != 1 or sequence[0].key() in (Qt.Key_unknown, Qt.Key(0)):
        return ""
    return sequence.toString(QKeySequence.PortableText)


def shown(keys) -> str:
    """For the screen: "Ctrl+Right or N"."""
    return " or ".join(QKeySequence.fromString(k, QKeySequence.PortableText).toString(QKeySequence.NativeText)
                       for k in keys)


MODIFIERS = {Qt.Key_Control, Qt.Key_Shift, Qt.Key_Alt, Qt.Key_AltGr, Qt.Key_Meta, Qt.Key_Super_L, Qt.Key_Super_R,
             Qt.Key_CapsLock, Qt.Key_NumLock, Qt.Key_ScrollLock, Qt.Key_unknown, Qt.Key(0)}
RESERVED = {Qt.Key_Escape: "closes windows", Qt.Key_Tab: "moves between controls", Qt.Key_Backtab: "moves between controls",
            Qt.Key_Return: "opens what is selected", Qt.Key_Enter: "opens what is selected",
            Qt.Key_Delete: "removes selected tracks", Qt.Key_Backspace: "deletes text"}
WINDOWS_OWN = {"Alt+F4", "Alt+Space", "Ctrl+Alt+Del", "Ctrl+Esc", "Alt+Esc", "Alt+Tab", "Ctrl+Shift+Esc"}


def from_event(event) -> tuple[str, str]:
    """(key combination, "") of a key press, ("", why not) for one that cannot be used and
    ("", "") as long as only Ctrl, Shift or Alt are held."""
    key, held = Qt.Key(event.key()), event.modifiers() & ~Qt.KeypadModifier
    if key in MODIFIERS:
        return "", ""
    if held & Qt.MetaModifier:
        return "", "Combinations with the Windows key belong to Windows"
    if key in RESERVED and not held & ~Qt.ShiftModifier:
        name = QKeySequence(key).toString(QKeySequence.NativeText) or "This key"
        return "", f"{name} {RESERVED[key]} and cannot be a shortcut"
    digit = event.nativeVirtualKey()
    if 0x30 <= digit <= 0x39 and held & (Qt.ControlModifier | Qt.AltModifier):
        key = Qt.Key(digit)         # Ctrl+Shift+1, not Ctrl+Shift+! or what else is printed there
    elif held & Qt.ShiftModifier and event.text() and event.text().isprintable() and not event.text().isalnum() \
            and not event.text().isspace():
        held &= ~Qt.ShiftModifier   # "?" already says that Shift is held
    text = normal(QKeySequence(held.value | key.value).toString(QKeySequence.PortableText))
    if text in WINDOWS_OWN:
        return "", f"{shown([text])} belongs to Windows"
    return text, "" if text else "This key cannot be used"


# ------------------------------------------------------------------- the user's own keys
def parse(stored) -> Keys:
    """The setting custom_shortcuts without anything unusable: an unknown command, a
    damaged key or a key that appears twice."""
    out: Keys = {}
    seen: set[str] = set()
    for action_id, keys in stored.items() if isinstance(stored, dict) else ():
        if action_id not in BY_ID or not isinstance(keys, (list, tuple)):
            continue
        usable = tuple(k for k in dict.fromkeys(map(normal, keys)) if k and k not in seen)
        if usable or not keys:
            out[action_id] = usable
            seen.update(usable)
    return out


def effective(custom: Keys) -> Keys:
    """What is in force.  A key the user has given away is no longer anybody's default."""
    taken = {k for keys in custom.values() for k in keys}
    return {a.id: custom[a.id] if a.id in custom else tuple(k for k in a.keys if k not in taken) for a in ACTIONS}


def customized(keys: Keys) -> Keys:
    """The part of *keys* that differs from the defaults."""
    return {a.id: keys[a.id] for a in ACTIONS if keys[a.id] != a.keys}


class ShortcutManager(QObject):
    """Holds the keys in force and puts them on everything that was bound to a command."""
    changed = Signal()

    def __init__(self):
        super().__init__()
        self.keys: Keys = dict(DEFAULTS)
        self._bound: list[tuple[QObject, str, str]] = []       # object, action id, tooltip text

    def load(self, db) -> None:
        self.apply(effective(parse(db.get("custom_shortcuts"))))

    def save(self, db, keys: Keys) -> None:
        """Store *keys* and use them from now on."""
        db.set("custom_shortcuts", {k: list(v) for k, v in customized(keys).items()})
        if keys != self.keys:
            log.info("Keyboard shortcuts changed: %d differ from the defaults", len(customized(keys)))
            self.apply(dict(keys))

    def apply(self, keys: Keys) -> None:
        self.keys = keys
        self._bound = [entry for entry in self._bound if isValid(entry[0])]
        for entry in self._bound:
            self._update(*entry)
        self.changed.emit()

    def text(self, action_id: str) -> str:
        return shown(self.keys[action_id])

    def matches(self, event, action_id: str) -> bool:
        """For widgets that look at key presses themselves."""
        return from_event(event)[0] in self.keys[action_id]

    # --- binding
    def _bind(self, obj: QObject, action_id: str, text: str = "") -> None:
        entry = (obj, BY_ID[action_id].id, text)
        self._bound.append(entry)
        self._update(*entry)

    def _update(self, obj: QObject, action_id: str, text: str) -> None:
        if isinstance(obj, QWidget):
            keys = self.text(action_id)
            obj.setToolTip(f"{text} ({keys})" if keys else text)
            return
        sequences = [QKeySequence.fromString(k, QKeySequence.PortableText) for k in self.keys[action_id]]
        if isinstance(obj, QAction):
            obj.setShortcuts(sequences)
        else:
            obj.setKeys(sequences)

    def attach(self, action: QAction, action_id: str) -> QAction:
        """Put the keys on a menu item, where they are shown as well."""
        action.setAutoRepeat(BY_ID[action_id].repeats)     # holding F11 must not open and close the stage in turns
        self._bind(action, action_id)
        return action

    def bind(self, window: QWidget, action_id: str, slot) -> QShortcut:
        """Run *slot* when the keys are pressed in *window*."""
        shortcut = QShortcut(window)
        shortcut.activated.connect(slot)
        shortcut.setAutoRepeat(BY_ID[action_id].repeats)
        self._bind(shortcut, action_id)
        return shortcut

    def describe(self, widget: QWidget, text: str, action_id: str) -> None:
        """Tooltip with the keys behind it: "Next (Ctrl+Right or N)".  Can be called again
        when the text changes."""
        self._bound = [entry for entry in self._bound if entry[0] is not widget]
        self._bind(widget, action_id, text)


_manager: ShortcutManager | None = None


def manager() -> ShortcutManager:
    global _manager
    if _manager is None:
        _manager = ShortcutManager()
    return _manager


# ------------------------------------------------------------------- typing comes first
ARROWS = {Qt.Key_Left, Qt.Key_Right, Qt.Key_Up, Qt.Key_Down}
MOVES = ARROWS | {Qt.Key_Home, Qt.Key_End, Qt.Key_PageUp, Qt.Key_PageDown}


def _is_input(w: QWidget) -> bool:
    """A field to type into."""
    if isinstance(w, QComboBox):
        return w.isEditable()
    return isinstance(w, (QLineEdit, QTextEdit, QPlainTextEdit, QAbstractSpinBox)) and not w.isReadOnly()


class FocusGuard(QObject):
    """Keys that the focused widget needs itself do not reach the shortcuts.

    Before a shortcut runs, Qt offers the key to the focused widget (ShortcutOverride) and
    leaves it alone if that accepts.  Qt's own widgets do so for letters in a text field,
    but not for the arrow keys of a list or a spin box.  Only the widget that has the focus
    is watched: a filter on the whole application would see every mouse move and paint."""

    def __init__(self, app: QApplication):
        super().__init__(app)
        self._typed = 0.0           # last letter that went into the search of a list
        self._widget: QWidget | None = None
        app.focusChanged.connect(self._moved)

    def _moved(self, _old, new) -> None:
        if self._widget is not None and isValid(self._widget):
            self._widget.removeEventFilter(self)
        self._widget = new
        if new is not None:
            new.installEventFilter(self)

    def eventFilter(self, w, event) -> bool:
        kind = event.type()
        if kind == QEvent.ShortcutOverride and self.wants(w, event):
            event.accept()
            return True
        if kind == QEvent.KeyPress and isinstance(w, QAbstractItemView) and event.text().isprintable() and event.text():
            self._typed = time.monotonic()
        return False

    def wants(self, w: QWidget, event) -> bool:
        if isinstance(w, QKeySequenceEdit):
            return True
        key, held, text = event.key(), event.modifiers(), event.text()
        command = bool(held & (Qt.ControlModifier | Qt.AltModifier | Qt.MetaModifier))
        if command and held & Qt.ControlModifier and held & Qt.AltModifier and text and text.isprintable():
            command = False         # AltGr: "@" on a German keyboard
        if command:
            return False            # text fields claim Ctrl+Left, Ctrl+Z and the like themselves
        if _is_input(w):
            return not Qt.Key_F1 <= key <= Qt.Key_F35
        if isinstance(w, (QTextEdit, QPlainTextEdit, QLineEdit, QAbstractSlider, QTabBar, QMenuBar)):
            return key in MOVES or (isinstance(w, QMenuBar) and key == Qt.Key_Space)
        if isinstance(w, QAbstractItemView):
            if key in (Qt.Key_Left, Qt.Key_Right) and w.property("rowsOnly"):
                return False        # whole rows are selected there: nothing to the left or right
            searching = time.monotonic() - self._typed < QApplication.keyboardInputInterval() / 1000 * 1.5
            return key in MOVES or (searching and bool(text) and text.isprintable())
        if isinstance(w, QComboBox):
            return key in MOVES or key == Qt.Key_Space
        if isinstance(w, QAbstractButton):
            return key == Qt.Key_Space or (w.autoExclusive() and key in ARROWS)
        return False


_guard: FocusGuard | None = None


def protect_typing(app: QApplication) -> None:
    global _guard
    if _guard is None:
        _guard = FocusGuard(app)
        _guard._moved(None, app.focusWidget())
