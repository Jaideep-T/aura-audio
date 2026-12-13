"""Settings > Keyboard Shortcuts: look up, record, clear and reset the key of every command.

Changes are collected in ShortcutsPage.keys; SettingsDialog.save() hands them over to
shortcuts.manager(), which puts them on every menu and window at once.
"""
from __future__ import annotations

from PySide6.QtCore import QEvent, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QPainter, QPen
from PySide6.QtWidgets import (QAbstractItemView, QCheckBox, QFrame, QHBoxLayout, QHeaderView, QLabel, QLineEdit,
                               QPushButton, QStyledItemDelegate, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget)

import styles
from shortcuts import ACTIONS, BY_ID, DEFAULTS, Keys, from_event, manager, shown
from ui_widgets import IconButton, WrapLabel

ROW, KEYS_WIDTH = 38, 292


def amber() -> str:
    return "#f5b301" if styles.current()["dark"] else "#8a5a00"


class _RowDelegate(QStyledItemDelegate):
    """Amber behind the rows of *lit*; a colour in the item itself loses against the style sheet."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.lit: set[int] = set()

    def paint(self, painter, option, index) -> None:
        if index.row() in self.lit:
            painter.fillRect(option.rect, styles.rgba(amber(), 0.20))
        super().paint(painter, option, index)


class KeyCell(QWidget):
    """The keys of one command, drawn as key caps.  A click (or the pencil) records new ones."""
    started = Signal(str)               # action id
    recorded = Signal(str, str)         # action id, key combination
    refused = Signal(str)               # why a key cannot be used
    stopped = Signal()
    cleared = Signal(str)
    resetRequested = Signal(str)

    def __init__(self, action_id: str, parent=None):
        super().__init__(parent)
        self.action_id = action_id
        self.keys: tuple[str, ...] = ()
        self.recording = False
        self.warn = ""                  # the key that another command has, until the user has decided
        self.setCursor(Qt.PointingHandCursor)
        self.setFocusPolicy(Qt.ClickFocus)
        h = QHBoxLayout(self)
        h.setContentsMargins(8, 0, 6, 0)
        h.setSpacing(2)
        h.addStretch(1)
        self.b_clear = QPushButton("None")
        self.b_clear.setObjectName("Chip")
        self.b_clear.setToolTip("Leave this command without a shortcut")
        self.b_edit = IconButton("edit", "Change", size=28)
        self.b_reset = IconButton("undo", "Back to the default", size=28)
        name = BY_ID[action_id].name
        for b in (self.b_clear, self.b_reset, self.b_edit):
            b.setFocusPolicy(Qt.NoFocus)            # recording goes on while the mouse is on its way to "None"
            b.setAccessibleName(f"{name}: {b.text() or b.toolTip()}")
            h.addWidget(b)
        self.b_clear.clicked.connect(self._clear)
        self.b_edit.clicked.connect(lambda: self.stop() if self.recording else self.start())
        self.b_reset.clicked.connect(lambda: self.resetRequested.emit(self.action_id))
        styles.accents().changed.connect(self.update)
        self._sync()

    def set_keys(self, keys: tuple[str, ...]) -> None:
        self.keys = keys
        self.setAccessibleName(f"{BY_ID[self.action_id].name}: {shown(keys) or 'no shortcut'}")
        self._sync()

    def _sync(self) -> None:
        self.b_clear.setVisible(self.recording)
        self.b_edit.set_kind("close" if self.recording else "edit")
        self.b_edit.setToolTip("Cancel (Esc)" if self.recording else "Change")
        self.b_reset.setVisible(not self.recording and self.keys != DEFAULTS[self.action_id])
        self.b_reset.setToolTip(f"Back to the default: {shown(DEFAULTS[self.action_id]) or 'none'}")
        self.update()

    # --- recording
    def start(self) -> None:
        if not self.recording:
            self.started.emit(self.action_id)
            self.recording = True
            self._sync()
        self.setFocus(Qt.OtherFocusReason)

    def stop(self) -> None:
        if self.recording:
            self.recording = False
            self._sync()
            self.stopped.emit()

    def _clear(self) -> None:
        self.stop()
        self.cleared.emit(self.action_id)

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.LeftButton:
            self.start()

    def focusOutEvent(self, event) -> None:
        super().focusOutEvent(event)
        self.stop()

    def event(self, event) -> bool:
        kind = event.type()
        if self.recording and kind == QEvent.ShortcutOverride:
            event.accept()                  # not even the keys of the dialog get through
            return True
        if self.recording and kind == QEvent.KeyPress:      # here, because Tab never reaches keyPressEvent()
            self._key(event)
            return True
        return super().event(event)

    def _key(self, event) -> None:
        event.accept()
        if event.isAutoRepeat():
            return
        if event.key() == Qt.Key_Escape and not event.modifiers():
            self.stop()
            return
        key, problem = from_event(event)
        if problem:
            self.refused.emit(problem)
        elif key:
            self.stop()
            self.recorded.emit(self.action_id, key)

    # --- painting
    def paintEvent(self, event) -> None:
        c = styles.current()
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setFont(styles.ui_font(9, 600))
        metrics, height = p.fontMetrics(), 24
        y = (self.height() - height) / 2
        if self.recording:
            box = QRectF(6.5, y - 0.5, self.b_clear.x() - 13, height + 1)
            p.setPen(QPen(QColor(c["accent"]), 1))
            p.setBrush(styles.rgba(c["accent"], 0.12))
            p.drawRoundedRect(box, 6, 6)
            p.setFont(styles.ui_font(8.5))
            p.setPen(QColor(c["text"]))
            p.drawText(box, Qt.AlignCenter, "Press new key combination…")
            return
        keys = (self.warn,) if self.warn else self.keys
        if not keys:
            p.setFont(styles.ui_font(9))
            p.setPen(QColor(c["dim"]))
            p.drawText(QRectF(8, y, 80, height), Qt.AlignLeft | Qt.AlignVCenter, "None")
            return
        x = 8.5
        for i, key in enumerate(keys):
            if i:
                p.setPen(QColor(c["dim"]))
                p.drawText(QRectF(x, y, 26, height), Qt.AlignCenter, "or")
                x += 26
            text = shown([key])
            width = max(26, metrics.horizontalAdvance(text) + 16)
            p.setPen(QPen(QColor(amber() if self.warn else c["spec_hi"]), 1))
            p.setBrush(QColor(c["raised"]))
            p.drawRoundedRect(QRectF(x, y + 0.5, width, height - 1), 6, 6)
            p.setPen(QColor(c["text"]))
            p.drawText(QRectF(x, y, width, height), Qt.AlignCenter, text)
            x += width


class ShortcutsPage(QWidget):
    def __init__(self, media_keys: bool, parent=None):
        super().__init__(parent)
        self.keys: Keys = dict(manager().keys)
        self._pending: tuple[str, tuple[str, ...]] | None = None       # what waits for an answer of the user
        v = QVBoxLayout(self)
        v.setSpacing(10)
        self.filter = QLineEdit()
        self.filter.setPlaceholderText("Filter by action or key, e.g. volume or Ctrl+K")
        self.filter.setClearButtonEnabled(True)
        self.filter.setAccessibleName("Filter shortcuts")
        self.filter.textChanged.connect(self._filter)
        self.filter.installEventFilter(self)
        v.addWidget(self.filter)

        table = self.table = QTableWidget(len(ACTIONS), 3)
        table.setHorizontalHeaderLabels(["Action", "Category", "Shortcut"])
        table.verticalHeader().setVisible(False)
        table.verticalHeader().setSectionResizeMode(QHeaderView.Fixed)
        table.verticalHeader().setDefaultSectionSize(ROW)
        table.setShowGrid(False)
        table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        table.setSelectionMode(QAbstractItemView.SingleSelection)
        table.setSelectionBehavior(QAbstractItemView.SelectRows)
        table.setVerticalScrollMode(QAbstractItemView.ScrollPerPixel)
        table.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        table.setAccessibleName("Shortcuts")
        self._delegate = _RowDelegate(table)
        table.setItemDelegate(self._delegate)
        table.viewport().setCursor(Qt.CursorShape.ArrowCursor)
        header = table.horizontalHeader()
        header.setHighlightSections(False)
        header.setSectionsClickable(False)
        header.setDefaultAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        for column, mode in enumerate((QHeaderView.Stretch, QHeaderView.ResizeToContents, QHeaderView.Fixed)):
            header.setSectionResizeMode(column, mode)
        table.setColumnWidth(2, KEYS_WIDTH)
        self.cells: dict[str, KeyCell] = {}
        self._rows = {a.id: row for row, a in enumerate(ACTIONS)}
        for row, action in enumerate(ACTIONS):
            table.setItem(row, 0, QTableWidgetItem(action.name))
            table.setItem(row, 1, QTableWidgetItem(action.category))
            cell = self.cells[action.id] = KeyCell(action.id)
            cell.set_keys(self.keys[action.id])
            cell.started.connect(self._started)
            cell.recorded.connect(lambda action_id, key: self._want(action_id, (key,)))
            cell.refused.connect(self._say)
            cell.stopped.connect(lambda: self._say(""))
            cell.cleared.connect(lambda action_id: self._want(action_id, ()))
            cell.resetRequested.connect(lambda action_id: self._want(action_id, DEFAULTS[action_id]))
            table.setCellWidget(row, 2, cell)
        table.itemActivated.connect(lambda item: self.cells[ACTIONS[item.row()].id].start())       # Enter
        v.addWidget(table, 1)

        # --- question about a key that is in use
        self.banner = QFrame()
        self.banner.setObjectName("SubCard")
        b = QHBoxLayout(self.banner)
        b.setContentsMargins(12, 8, 8, 8)
        b.setSpacing(8)
        self.question = WrapLabel("", 3)
        self.b_take = QPushButton("Reassign")
        self.b_swap = QPushButton("Swap")
        self.b_keep = QPushButton("Cancel")
        b.addWidget(self.question, 1)
        for button, slot in ((self.b_take, lambda: self._answer(False)), (self.b_swap, lambda: self._answer(True)),
                             (self.b_keep, self.cancel)):
            button.setAutoDefault(False)
            button.clicked.connect(slot)
            b.addWidget(button)
        self.banner.hide()
        v.addWidget(self.banner)

        self.media_keys = QCheckBox("Global media keys: Play/Pause, Next, Previous and Stop also work while "
                                    "the program is minimized")
        self.media_keys.setChecked(media_keys)
        v.addWidget(self.media_keys)
        row = QHBoxLayout()
        self.note = QLabel("")
        self.note.setObjectName("Dim")
        self.b_reset_all = QPushButton("Reset All to Defaults")
        self.b_reset_all.setAutoDefault(False)
        self.b_reset_all.clicked.connect(self.reset_all)
        row.addWidget(self.note, 1)
        row.addWidget(self.b_reset_all)
        v.addLayout(row)
        self._show()

    def minimumSizeHint(self) -> QSize:
        return QSize(600, 320)

    def eventFilter(self, obj, event) -> bool:
        if obj is self.filter and event.type() == QEvent.KeyPress and event.key() in (Qt.Key_Return, Qt.Key_Enter):
            return True             # would press OK
        return False

    # --- showing
    def _show(self) -> None:
        for action_id, cell in self.cells.items():
            cell.set_keys(self.keys[action_id])
        self.b_reset_all.setEnabled(self.keys != DEFAULTS)
        self._filter()

    def _say(self, text: str) -> None:
        self.note.setText(text)

    def _filter(self) -> None:
        wanted = " ".join(self.filter.text().lower().split()).replace(" + ", "+")
        for row, action in enumerate(ACTIONS):
            hay = f"{action.name} {action.category} {shown(self.keys[action.id])}".lower()
            self.table.setRowHidden(row, not all(word in hay for word in wanted.split()))

    def _light(self, action_ids=()) -> None:
        """Mark the commands that have the wanted key already."""
        self._delegate.lit = {self._rows[action_id] for action_id in action_ids}
        self.table.viewport().update()

    # --- changing
    def _started(self, action_id: str) -> None:
        self.cancel()
        self.table.setCurrentCell(self._rows[action_id], 0)
        self._say("Esc cancels")

    def _want(self, action_id: str, keys: tuple[str, ...]) -> None:
        """New keys for a command, unless another one has them: then the user decides."""
        self.cancel()
        owners = [a.id for a in ACTIONS if a.id != action_id and set(self.keys[a.id]) & set(keys)]
        if not owners:
            self.keys[action_id] = keys
            self._show()
            return
        self._pending = (action_id, keys)
        used = [k for k in keys if any(k in self.keys[o] for o in owners)]
        names = " and ".join(f'"{BY_ID[o].name}"' for o in owners)
        old = shown(self.keys[action_id])
        self.question.setText(f"{shown(used)} is already used by {names}.")
        self.b_take.setToolTip(f"Use it for \"{BY_ID[action_id].name}\"; {names} will have no such shortcut any more")
        self.b_swap.setVisible(bool(old) and len(owners) == 1)
        self.b_swap.setToolTip(f"{names} gets {old} instead")
        self.cells[action_id].warn = used[0]
        self._light(owners)
        for owner in owners:
            self.table.setRowHidden(self._rows[owner], False)
        self.banner.show()
        self.table.scrollToItem(self.table.item(self._rows[owners[0]], 0))
        self.b_take.setFocus()

    def _answer(self, swap: bool) -> None:
        if self._pending is None:
            return
        action_id, keys = self._pending
        old = self.keys[action_id]
        for other in self.keys:
            if other != action_id and set(self.keys[other]) & set(keys):
                left = tuple(k for k in self.keys[other] if k not in keys)
                self.keys[other] = tuple(k for k in old if k not in keys) + left if swap else left
        self.keys[action_id] = keys
        self.cancel()
        self._show()

    def cancel(self) -> None:
        """Leave everything as it is: the question is withdrawn."""
        if self._pending is None:
            return
        self.cells[self._pending[0]].warn = ""
        self._pending = None
        self._light()
        self.banner.hide()
        self._filter()

    def reset_all(self) -> None:
        self.cancel()
        self.keys = dict(DEFAULTS)
        self._show()
        self._say("All shortcuts are back to the defaults")
