"""Smart playlist builder dialog."""
from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QComboBox, QDialog, QDialogButtonBox, QFormLayout, QHBoxLayout,
                               QLineEdit, QMessageBox, QPushButton, QScrollArea, QSpinBox,
                               QVBoxLayout, QWidget)

from database import SMART_FIELDS, SMART_OPS, SMART_ORDERS, Database
from ui_widgets import ElidedLabel, IconButton

TEMPLATES: dict[str, dict] = {
    "Top Rated": {"match": "all", "rules": [{"field": "Rating", "op": "at least", "value": "4"}],
                  "order": "Rating (highest first)", "limit": 0},
    "Recently Added": {"match": "all", "rules": [{"field": "Date Added", "op": "in the last N days", "value": "30"}],
                       "order": "Date Added (newest first)", "limit": 200},
    "Most Played": {"match": "all", "rules": [{"field": "Play Count", "op": "greater than", "value": "0"}],
                    "order": "Play Count (most first)", "limit": 100},
    "Never Played": {"match": "all", "rules": [{"field": "Last Played", "op": "never", "value": ""}],
                     "order": "Random", "limit": 100},
    "Genre equals…": {"match": "all", "rules": [{"field": "Genre", "op": "equals", "value": "Rock"}],
                      "order": "Artist", "limit": 0},
    "Bitrate > 320 kbps": {"match": "all", "rules": [{"field": "Bitrate (kbps)", "op": "greater than", "value": "320"}],
                           "order": "Artist", "limit": 0},
    "Hi-Res (> 48 kHz)": {"match": "all", "rules": [{"field": "Sample Rate (Hz)", "op": "greater than", "value": "48000"}],
                          "order": "Artist", "limit": 0},
}


NO_VALUE = {"never"}


class RuleRow(QWidget):
    def __init__(self, rule: dict | None = None, parent=None):
        super().__init__(parent)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        self.field = QComboBox()
        self.field.addItems(list(SMART_FIELDS.keys()))
        self.op = QComboBox()
        self.value = QLineEdit()
        self.remove = IconButton("close", "Remove rule", size=28)
        lay.addWidget(self.field, 2)
        lay.addWidget(self.op, 2)
        lay.addWidget(self.value, 3)
        lay.addWidget(self.remove)
        for box in (self.field, self.op):
            box.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
            box.setMinimumContentsLength(12)
        self.field.currentTextChanged.connect(self._field_changed)
        self.op.currentTextChanged.connect(self._op_changed)
        self._field_changed(self.field.currentText())
        if rule:
            self.field.setCurrentText(rule.get("field", "Artist"))
            self.op.setCurrentText(rule.get("op", ""))
            self.value.setText(str(rule.get("value", "")))

    def _field_changed(self, name: str) -> None:
        kind = SMART_FIELDS.get(name, ("", "text"))[1]
        current = self.op.currentText()
        self.op.clear()
        self.op.addItems(SMART_OPS[kind])
        if current in SMART_OPS[kind]:
            self.op.setCurrentText(current)
        hints = {"text": "text", "num": "number", "date": "days"}
        self.value.setPlaceholderText(hints[kind])
        self._hint = hints[kind]
        self._op_changed(self.op.currentText())

    def _op_changed(self, op: str) -> None:
        """"never" needs no value: show that instead of an input that is ignored."""
        needs = op not in NO_VALUE
        self.value.setEnabled(needs)
        self.value.setPlaceholderText(getattr(self, "_hint", "") if needs else "no value needed")

    def rule(self) -> dict:
        return {"field": self.field.currentText(), "op": self.op.currentText(),
                "value": self.value.text().strip()}


class SmartPlaylistDialog(QDialog):
    def __init__(self, db: Database, name: str = "", definition: dict | None = None, parent=None):
        super().__init__(parent)
        self.db = db
        self.setWindowTitle("Smart Playlist")
        self.resize(640, 460)
        root = QVBoxLayout(self)

        form = QFormLayout()
        self.name = QLineEdit(name)
        self.template = QComboBox()
        self.template.addItem("(choose a template)")
        self.template.addItems(list(TEMPLATES.keys()))
        self.match = QComboBox()
        self.match.addItems(["all rules", "any rule"])
        form.addRow("Name:", self.name)
        form.addRow("Template:", self.template)
        form.addRow("Match:", self.match)
        root.addLayout(form)

        self.rules_box = QWidget()
        self.rules_layout = QVBoxLayout(self.rules_box)
        self.rules_layout.setContentsMargins(0, 0, 0, 0)
        self.rules_layout.addStretch(1)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setMinimumHeight(76)
        scroll.setWidget(self.rules_box)
        root.addWidget(scroll, 1)
        add = QPushButton("Add Rule")
        add.clicked.connect(lambda: self.add_rule())
        root.addWidget(add, 0, Qt.AlignLeft)

        bottom = QFormLayout()
        self.order = QComboBox()
        self.order.addItems(list(SMART_ORDERS.keys()))
        self.limit = QSpinBox()
        self.limit.setRange(0, 100000)
        self.limit.setSpecialValueText("No limit")
        bottom.addRow("Sort by:", self.order)
        bottom.addRow("Limit:", self.limit)
        root.addLayout(bottom)

        preview_row = QHBoxLayout()
        self.preview = ElidedLabel("")
        self.preview.setObjectName("Dim")
        test = QPushButton("Preview")
        test.clicked.connect(self.update_preview)
        preview_row.addWidget(test)
        preview_row.addWidget(self.preview, 1)
        root.addLayout(preview_row)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self._accept)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)

        self.template.activated.connect(self._apply_template)
        self.load(definition or {"match": "all", "rules": [{"field": "Artist", "op": "contains", "value": ""}],
                                 "order": "Artist", "limit": 0})

    def rows(self) -> list[RuleRow]:
        out = []
        for i in range(self.rules_layout.count()):
            w = self.rules_layout.itemAt(i).widget()
            if isinstance(w, RuleRow):
                out.append(w)
        return out

    def add_rule(self, rule: dict | None = None) -> None:
        row = RuleRow(rule)
        row.remove.clicked.connect(lambda: self._remove(row))
        self.rules_layout.insertWidget(self.rules_layout.count() - 1, row)

    def _remove(self, row: RuleRow) -> None:
        row.setParent(None)
        row.deleteLater()

    def load(self, definition: dict) -> None:
        for row in self.rows():
            self._remove(row)
        for rule in definition.get("rules", []):
            self.add_rule(rule)
        self.match.setCurrentIndex(0 if definition.get("match", "all") == "all" else 1)
        self.order.setCurrentText(definition.get("order", "Artist"))
        self.limit.setValue(int(definition.get("limit", 0) or 0))

    def _apply_template(self, index: int) -> None:
        if index <= 0:
            return
        name = self.template.itemText(index)
        self.load(TEMPLATES[name])
        if not self.name.text().strip():
            self.name.setText(name.replace("…", ""))
        self.update_preview()

    def definition(self) -> dict:
        return {"match": "all" if self.match.currentIndex() == 0 else "any",
                "rules": [r.rule() for r in self.rows()],
                "order": self.order.currentText(), "limit": self.limit.value()}

    def update_preview(self) -> None:
        try:
            tracks = self.db.evaluate_smart(self.definition())
        except Exception as exc:
            self.preview.setText(f"Error: {exc}")
            return
        total = sum(float(t.get("duration") or 0) for t in tracks)
        self.preview.setText(f"{len(tracks)} track(s), {total / 3600:.1f} hours")

    def _accept(self) -> None:
        if not self.name.text().strip():
            QMessageBox.warning(self, "Smart Playlist", "Please enter a name.")
            return
        self.accept()
