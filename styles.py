"""Themes, adaptive accent state, painted vector icons and formatting helpers.

Four themes share one token set (see THEMES).  The application style sheet only
uses the static tokens of the active theme, so it is applied once per theme
switch.  The accent that follows the album cover lives in AccentState: it
cross-fades the accent roles in the dict returned by current() and tells the
QPainter-based widgets to repaint, which costs nothing compared with
re-polishing every widget on each track change.

All icons are drawn with QPainter; the only image files are the two that
icon_generator.py makes from the emblem.
"""
from __future__ import annotations

import hashlib
import logging
import math
import os
import sys
import weakref
from functools import lru_cache
from html import escape
from string import Template

from PySide6.QtCore import (QEasingCurve, QObject, QPointF, QRectF, Qt, QVariantAnimation, Signal)
from PySide6.QtGui import (QColor, QFont, QIcon, QPainter, QPainterPath, QPalette, QPen, QPixmap, QPolygonF,
                           Qt as GuiQt)
from PySide6.QtWidgets import QApplication, QProxyStyle, QStyle, QWidget
from shiboken6 import isValid

from color_engine import derive_accents, ensure_contrast, mix

log = logging.getLogger(__name__)

# ------------------------------------------------------------------- themes
# spec / spec_hi : borders of cards, buttons and fields; spec_hi while hovered.  Solid
#                  colours: Qt draws the corners of a style sheet border from two
#                  overlapping arcs, which shows as specks with a translucent one
# menu_hover     : behind a menu title under the mouse
# theme_accent   : used when the cover has no usable colour
THEMES: dict[str, dict] = {
    "obsidian": {
        "name": "Adaptive Obsidian", "dark": True,
        "window": "#0a0d12", "base": "#0d1117", "alt": "#141922", "panel": "#11151c",
        "raised": "#1a202a", "hover": "#222a37", "sel": "#263146", "button": "#1a202a",
        "border": "#2a313d", "text": "#e8edf5", "dim": "#a0adc1",
        "spec": "#2a313d", "spec_hi": "#3d4757", "menu_hover": "#1a212d",
        "theme_accent": "#00e5ff", "theme_glow": "#2b5bff",
    },
    "oled": {
        "name": "Pure OLED Black", "dark": True,
        "window": "#000000", "base": "#000000", "alt": "#08080a", "panel": "#0a0a0c",
        "raised": "#141417", "hover": "#1c1c21", "sel": "#26262d", "button": "#141417",
        "border": "#2a2a31", "text": "#f3f3f6", "dim": "#a9a9b5",
        "spec": "#28282e", "spec_hi": "#3b3b43", "menu_hover": "#1a212d",
        "theme_accent": "#00e5ff", "theme_glow": "#5b3bff",
    },
    "slate": {
        "name": "Frosted Slate", "dark": True,
        "window": "#1c232d", "base": "#202834", "alt": "#242d3a", "panel": "#28313f",
        "raised": "#313c4c", "hover": "#394557", "sel": "#405065", "button": "#313c4c",
        "border": "#465468", "text": "#f0f4fa", "dim": "#b9c5d6",
        "spec": "#455062", "spec_hi": "#5b687d", "menu_hover": "#313c4c",
        "theme_accent": "#7cc4ff", "theme_glow": "#7a6cff",
    },
    "daylight": {
        "name": "Clean Daylight", "dark": False,
        "window": "#f3f5f9", "base": "#ffffff", "alt": "#f7f9fc", "panel": "#ffffff",
        "raised": "#edf1f7", "hover": "#e4e9f2", "sel": "#d9e1ee", "button": "#edf1f7",
        "border": "#c9d1de", "text": "#131822", "dim": "#4d5769",
        "spec": "#d3d9e3", "spec_hi": "#b3bccb", "menu_hover": "#e4e9f2",
        "theme_accent": "#0b63ce", "theme_glow": "#7a5cff",
    },
}
for _t in THEMES.values():
    # faint  : disabled text and icons; below "dim", yet readable (3:1) on every surface it is used on
    # scroll : scroll bar handles
    _t["faint"] = ensure_contrast(mix(_t["panel"], _t["dim"], 0.45), [_t["panel"], _t["raised"], _t["base"]],
                                  3.0, _t["dark"])
    _t["scroll"] = mix(_t["border"], _t["dim"], 0.40)
DEFAULT_THEME = "obsidian"
ACCENT_ROLES = ("accent", "accent2", "hl_text", "glow1", "glow2")


def normalize_theme(value) -> str:
    """Accept a theme key, the legacy "dark"/"light" values or a bool."""
    if isinstance(value, bool):
        return "obsidian" if value else "daylight"
    value = {"dark": "obsidian", "light": "daylight"}.get(str(value), str(value))
    return value if value in THEMES else DEFAULT_THEME


def _with_accents(theme: dict, palette: dict | None) -> dict:
    tokens = dict(theme)
    tokens.update(derive_accents(palette, theme))
    return tokens


_current: dict = _with_accents(THEMES[DEFAULT_THEME], None)
_stage: dict = _with_accents(THEMES["obsidian"], None)
_theme_key = DEFAULT_THEME


def current() -> dict:
    """Live tokens of the active theme (accent roles follow the cover)."""
    return _current


def stage_tokens() -> dict:
    """Stage mode is always dark; same accent, derived for the obsidian surfaces."""
    return _stage


def theme_key() -> str:
    return _theme_key


class AccentState(QObject):
    """Cross-fades the accent roles of current() and stage_tokens()."""
    changed = Signal()        # every animation frame
    settled = Signal()        # once, after the final frame
    themeChanged = Signal()   # surfaces changed as well

    def __init__(self):
        super().__init__()
        self._palette: dict | None = None
        self._from: list[dict] = []
        self._to: list[dict] = []
        self._anim = QVariantAnimation(self)
        self._anim.setStartValue(0.0)
        self._anim.setEndValue(1.0)
        self._anim.setDuration(550)
        self._anim.setEasingCurve(QEasingCurve.InOutCubic)
        self._anim.valueChanged.connect(self._step)
        self._anim.finished.connect(self.settled)

    @property
    def palette(self) -> dict | None:
        return self._palette

    def set_palette(self, palette: dict | None, animate: bool = True) -> None:
        """palette comes from color_engine.extract_palette(); None = theme accent."""
        self._palette = palette
        targets = [derive_accents(palette, _current), derive_accents(palette, _stage)]
        self._anim.stop()
        self._from = [{k: t[k] for k in ACCENT_ROLES} for t in (_current, _stage)]
        self._to = targets
        if self._from == targets:
            return
        if animate and any(w.isVisible() and not w.isMinimized() for w in QApplication.topLevelWidgets()):
            self._anim.start()
        else:
            self._step(1.0)
            self.settled.emit()

    def _step(self, t) -> None:
        if not self._to:
            return
        t = float(t)
        for live, a, b in zip((_current, _stage), self._from, self._to):
            for role in ACCENT_ROLES:
                live[role] = b[role] if t >= 1.0 or role == "hl_text" else mix(a[role], b[role], t)
        self.changed.emit()

    def retheme(self) -> None:
        """Re-derive everything after the surfaces changed (no animation)."""
        self._anim.stop()
        for live in (_current, _stage):
            live.update(derive_accents(self._palette, live))
        self.themeChanged.emit()
        self.changed.emit()
        self.settled.emit()


_accents: AccentState | None = None


def accents() -> AccentState:
    global _accents
    if _accents is None:
        _accents = AccentState()
        _accents.settled.connect(_retint_dialogs)
    return _accents


# ---------------------------------------------------------------- style sheet
FONT = '"Segoe UI Variable Text", "Segoe UI", sans-serif'

QSS = Template("""
QWidget { color: $text; font-family: $font; font-size: 9.5pt; }
QMainWindow, QDialog, QMessageBox { background: $window; }
QToolTip { background: $raised; color: $text; border: 1px solid $border; padding: 5px 8px; font-size: 9pt; }

QFrame#TopBar { background: $window; border: none; }
QFrame#Card { background: $panel; border: 1px solid $spec; border-radius: 10px; }
QFrame#SubCard { background: $raised; border: 1px solid $spec; border-radius: 8px; }
QFrame#Tile, QFrame#Studio { background: $panel; border: 1px solid $spec; border-radius: 6px; }
QStackedWidget, QScrollArea, QScrollArea > QWidget > QWidget { background: transparent; border: none; }

QLabel { background: transparent; }
QLabel#HeroTitle { font-size: 17pt; font-weight: 700; }
QLabel#NowTitle { font-size: 12pt; font-weight: 600; }
QLabel#NowArtist { color: $dim; font-size: 10pt; }
QLabel#SpecBadge { background: $raised; border: 1px solid $spec_hi; border-radius: 6px;
    padding: 2px 8px; font-size: 8.5pt; font-family: Consolas, monospace; }
QLabel#TimeLabel { font-family: Consolas, monospace; color: $dim; }
QLabel#SectionTitle { font-size: 10.5pt; font-weight: 600; padding: 2px 0; }
QLabel#Dim { color: $dim; }
QPlainTextEdit#Log { font-family: Consolas, monospace; font-size: 9pt; }

QToolButton { background: transparent; border: 1px solid transparent; border-radius: 6px; padding: 4px; }
QToolButton:hover { background: $hover; }
QToolButton:checked { background: $sel; border-color: $spec_hi; }
QPushButton { background: $button; border: 1px solid $spec; border-radius: 6px; min-height: 20px; padding: 5px 14px; }
QPushButton[hasMenu="true"] { padding-right: 22px; }
QPushButton:hover { background: $hover; border-color: $spec_hi; }
QPushButton:pressed { background: $sel; }
QPushButton:disabled { color: $faint; background: $panel; }
QPushButton:focus { border-color: $dim; }
QPushButton#Chip { min-height: 16px; padding: 4px 12px; font-size: 9pt; }
QPushButton#SearchPill { text-align: left; color: $dim; background: $base; min-height: 0; padding: 0 14px; }
QPushButton#SearchPill:hover { color: $text; background: $raised; }

QLineEdit, QComboBox, QSpinBox, QDoubleSpinBox, QPlainTextEdit, QTextEdit, QTextBrowser {
    background: $base; border: 1px solid $spec; border-radius: 6px; padding: 5px 9px;
    selection-background-color: $sel; selection-color: $text; placeholder-text-color: $dim; }
QLineEdit:hover, QComboBox:hover, QSpinBox:hover, QDoubleSpinBox:hover { border-color: $spec_hi; }
QLineEdit:focus, QComboBox:focus, QSpinBox:focus, QDoubleSpinBox:focus,
QPlainTextEdit:focus, QTextEdit:focus { border-color: $dim; }
QLineEdit:disabled, QComboBox:disabled, QSpinBox:disabled, QDoubleSpinBox:disabled,
QPlainTextEdit:disabled, QTextEdit:disabled { color: $faint; background: $panel; }
QLabel:disabled, QCheckBox:disabled, QGroupBox:disabled { color: $faint; }
$combo_images

QTreeView, QTableView, QListView, QListWidget, QTreeWidget, QTableWidget {
    background: transparent; alternate-background-color: $alt; border: none;
    selection-background-color: $sel; selection-color: $text; outline: 0; }
QDialog QTreeView, QDialog QTableView, QDialog QListView, QDialog QTableWidget, QDialog QListWidget {
    background: $base; border: 1px solid $spec; border-radius: 6px; }
QComboBox QAbstractItemView, QDialog QComboBox QAbstractItemView { background: $raised; border: 1px solid $border;
    border-radius: 0; padding: 4px; selection-background-color: $sel; selection-color: $text; }
QTreeView::item, QListView::item { padding: 4px 4px; border: none; }
QTableView::item { padding: 0 5px; border: none; }
QAbstractScrollArea::corner { background: transparent; border: none; }
QTreeView::item:hover, QListView::item:hover, QTableView::item:hover { background: $hover; }
QTableView#Tracks::item:hover:!selected { background: transparent; }
QTreeView::item:selected, QListView::item:selected, QTableView::item:selected { background: $sel; color: $text; }
QTreeView::branch { background: transparent; }
$tree_images
QHeaderView { background: transparent; border: none; }
QHeaderView::section { background: $panel; color: $dim; border: none; border-bottom: 1px solid $spec;
    padding: 7px 8px; font-weight: 600; }
QHeaderView::section:hover { color: $text; background: $raised; }
QTableCornerButton::section { background: $panel; border: none; }

QTabWidget::pane { border: none; background: transparent; }
QTabBar { background: transparent; border: none; qproperty-drawBase: 0; }
QTabBar::tab { background: transparent; color: $dim; border: 1px solid transparent; border-radius: 6px;
    padding: 6px 14px; margin: 3px 2px; }
QTabBar::tab:selected { background: $raised; color: $text; border-color: $spec; }
QTabBar::tab:hover:!selected { background: $hover; color: $text; }
QTabBar::tab:selected:focus { border-color: $dim; }
QTabWidget#PlaylistTabs QTabBar::tab { min-width: 88px; max-width: 200px; }
QTabBar::scroller { width: 48px; }
QTabBar QToolButton { background: $raised; border: 1px solid $spec; border-radius: 6px; padding: 2px; margin: 3px 1px; }
QTabBar QToolButton:hover { background: $sel; }
QTabBar QToolButton:disabled { background: transparent; }
$tab_images
QDialog QTabWidget::pane { border: 1px solid $spec; border-radius: 8px; background: $panel; }

QScrollBar:vertical { background: transparent; width: 10px; margin: 2px; }
QScrollBar::handle:vertical { background: $scroll; border-radius: 3px; min-height: 36px; }
QScrollBar:horizontal { background: transparent; height: 10px; margin: 2px; }
QScrollBar::handle:horizontal { background: $scroll; border-radius: 3px; min-width: 36px; }
QScrollBar::handle:hover { background: $dim; }
QScrollBar::add-line, QScrollBar::sub-line { width: 0; height: 0; }
QScrollBar::add-page, QScrollBar::sub-page { background: transparent; }
QSplitter::handle { background: transparent; }

QGroupBox { background: $panel; border: 1px solid $spec; border-radius: 8px; margin-top: 18px; padding: 12px 8px 8px 8px; }
QDialog QTabWidget QGroupBox { background: $raised; }
QGroupBox::title { subcontrol-origin: margin; left: 10px; padding: 0 4px; color: $dim; font-weight: 600; }

QMenuBar { background: transparent; border: none; padding: 0; spacing: 0; }
QMenuBar::item { background: transparent; color: $dim; padding: 6px 12px; border-radius: 6px; text-decoration: none; }
QMenuBar::item:selected, QMenuBar::item:pressed { background: $menu_hover; color: $text; }
QMenu { background: $raised; border: 1px solid $border; padding: 6px; }
Menu { border-radius: 8px; }
QMenu::item { padding: 7px 26px 7px 22px; border-radius: 5px; color: $text; }
QMenu::item:selected { background: $sel; }
QMenu::item:disabled { color: $faint; }
QMenu::item:disabled:selected { background: transparent; }
QMenu::separator { height: 1px; background: $border; margin: 5px 8px; }

QStatusBar { background: $window; border: none; color: $dim; }
QStatusBar::item { border: none; }
QStatusBar QLabel { color: $dim; }
QSizeGrip { background: transparent; }
""")

# Parts of the style sheet that carry the accent.  Included in the application
# sheet with the theme accent, and re-applied per dialog (tint_dialog) with the
# live album accent.
ACCENT_QSS = Template("""
QPushButton:default, QPushButton#Primary { background: $accent; color: $hl_text; border-color: transparent; font-weight: 600; }
QPushButton:default:hover, QPushButton#Primary:hover { background: $accent2; color: $hl2_text; }
QPushButton:default:focus, QPushButton#Primary:focus { border-color: $text; }
QPushButton:default:disabled, QPushButton#Primary:disabled { background: $raised; color: $faint; border-color: $spec; }
QSlider::groove:horizontal { height: 4px; background: $border; border-radius: 2px; }
QSlider::sub-page:horizontal { background: $accent; border-radius: 2px; }
QSlider::handle:horizontal { background: $text; width: 14px; height: 14px; margin: -5px 0; border-radius: 7px; }
QSlider::groove:vertical { width: 4px; background: $border; border-radius: 2px; }
QSlider::add-page:vertical { background: $accent; border-radius: 2px; }
QSlider::handle:vertical { background: $text; width: 16px; height: 16px; margin: 0 -6px; border-radius: 8px; }
QSlider::handle:focus { border: 2px solid $accent; }
QSlider::sub-page:horizontal:disabled, QSlider::add-page:vertical:disabled { background: $border; }
QSlider::handle:disabled { background: $faint; }
QProgressBar { border: none; border-radius: 5px; background: $raised; text-align: center; min-height: 12px; }
QProgressBar::chunk { background: $accent; border-radius: 5px; }
$check_images
""")


def _asset_dir(tokens: dict) -> str | None:
    """Render the handful of glyphs Qt style sheets can only take as files."""
    from database import app_data_dir
    glyphs = {"chev_down": tokens["dim"], "chev_up": tokens["dim"], "chev_right": tokens["dim"],
              "chev_left": tokens["dim"],
              "close": tokens["dim"], "check": tokens["hl_text"]}
    key = hashlib.md5(repr(sorted(glyphs.items())).encode()).hexdigest()[:12]
    folder = os.path.join(app_data_dir(), "cache", "glyphs", key)
    try:
        os.makedirs(folder, exist_ok=True)
        for name, color in glyphs.items():
            target = os.path.join(folder, name + ".png")
            if not os.path.exists(target):
                pm = QPixmap(48, 48)
                pm.fill(Qt.transparent)
                p = QPainter(pm)
                draw_icon(p, name, QRectF(0, 0, 48, 48), color)
                p.end()
                if not pm.save(target, "PNG"):
                    return None
    except OSError as exc:
        log.warning("Could not write style glyphs: %s", exc)
        return None
    return folder.replace("\\", "/")


def _accent_sheet(tokens: dict) -> str:
    from color_engine import text_on
    folder = _asset_dir(tokens)
    check = ""
    if folder:
        check = Template("""
QCheckBox, QRadioButton { spacing: 8px; background: transparent; }
QCheckBox::indicator, QTableView::indicator, QListView::indicator, QMenu::indicator {
    width: 16px; height: 16px; border-radius: 5px; border: 1px solid $dim; background: $base; }
QCheckBox::indicator:hover, QCheckBox::indicator:focus { border-color: $text; }
QCheckBox::indicator:checked, QTableView::indicator:checked, QListView::indicator:checked, QMenu::indicator:checked {
    background: $accent; border-color: $accent; image: url("$folder/check.png"); }
QCheckBox::indicator:checked:focus { border-color: $text; }
QCheckBox::indicator:disabled { border-color: $border; background: $panel; }
QCheckBox::indicator:checked:disabled { border-color: $faint; background: $faint; }
QMenu::indicator { width: 13px; height: 13px; left: 5px; }
""").substitute(tokens, folder=folder)
    return ACCENT_QSS.substitute(tokens, check_images=check, hl2_text=text_on(tokens["accent2"]))


def _build_sheet(tokens: dict) -> str:
    folder = _asset_dir(tokens)
    combo = tree = tab = ""
    if folder:
        combo = f"""
QComboBox::drop-down {{ border: none; width: 24px; }}
QComboBox::down-arrow {{ image: url("{folder}/chev_down.png"); width: 12px; height: 12px; }}
QSpinBox::up-button, QDoubleSpinBox::up-button, QSpinBox::down-button, QDoubleSpinBox::down-button {{
    border: none; background: transparent; width: 18px; }}
QSpinBox::up-arrow, QDoubleSpinBox::up-arrow {{ image: url("{folder}/chev_up.png"); width: 10px; height: 10px; }}
QSpinBox::down-arrow, QDoubleSpinBox::down-arrow {{ image: url("{folder}/chev_down.png"); width: 10px; height: 10px; }}"""
        tree = f"""
QTreeView::branch:has-children:!has-siblings:closed, QTreeView::branch:closed:has-children:has-siblings {{
    image: url("{folder}/chev_right.png"); }}
QTreeView::branch:open:has-children:!has-siblings, QTreeView::branch:open:has-children:has-siblings {{
    image: url("{folder}/chev_down.png"); }}"""
        tab = f"""
QTabBar::close-button {{ image: url("{folder}/close.png"); width: 12px; height: 12px; border-radius: 4px; margin: 2px; }}
QTabBar::close-button:hover {{ background: {tokens['sel']}; }}
QTabBar QToolButton::left-arrow {{ image: url("{folder}/chev_left.png"); width: 12px; height: 12px; }}
QTabBar QToolButton::right-arrow {{ image: url("{folder}/chev_right.png"); width: 12px; height: 12px; }}
QHeaderView::up-arrow {{ image: url("{folder}/chev_up.png"); width: 11px; height: 11px;
    subcontrol-position: center right; right: 4px; }}
QHeaderView::down-arrow {{ image: url("{folder}/chev_down.png"); width: 11px; height: 11px;
    subcontrol-position: center right; right: 4px; }}
QPushButton::menu-indicator {{ image: url("{folder}/chev_down.png"); width: 10px; height: 10px;
    subcontrol-origin: padding; subcontrol-position: center right; right: 7px; }}
QMenu::right-arrow {{ image: url("{folder}/chev_right.png"); width: 11px; height: 11px; right: 6px; }}"""
    return QSS.substitute(tokens, font=FONT, combo_images=combo, tree_images=tree,
                          tab_images=tab) + _accent_sheet(tokens)


def build_palette(c: dict) -> QPalette:
    pal = QPalette()
    for role, key in ((QPalette.Window, "window"), (QPalette.WindowText, "text"),
                      (QPalette.Base, "base"), (QPalette.AlternateBase, "alt"),
                      (QPalette.Text, "text"), (QPalette.Button, "button"),
                      (QPalette.ButtonText, "text"), (QPalette.BrightText, "text"),
                      (QPalette.Highlight, "sel"), (QPalette.HighlightedText, "text"),
                      (QPalette.ToolTipBase, "raised"), (QPalette.ToolTipText, "text"),
                      (QPalette.PlaceholderText, "dim"), (QPalette.Link, "accent2"),
                      (QPalette.LinkVisited, "accent2"), (QPalette.Light, "hover"),
                      (QPalette.Midlight, "raised"), (QPalette.Mid, "border"),
                      (QPalette.Dark, "window"), (QPalette.Shadow, "window")):
        pal.setColor(role, QColor(c[key]))
    for role in (QPalette.WindowText, QPalette.Text, QPalette.ButtonText):
        pal.setColor(QPalette.Disabled, role, QColor(c["faint"]))
    return pal


class AppStyle(QProxyStyle):
    """Fusion without the underlines below menu letters, also while Alt is held."""

    def __init__(self):
        super().__init__("Fusion")

    def styleHint(self, hint, option=None, widget=None, returnData=None) -> int:
        if hint == QStyle.StyleHint.SH_UnderlineShortcut:
            return 0
        return super().styleHint(hint, option, widget, returnData)


_app_style: AppStyle | None = None


def _use_app_style(app: QApplication) -> None:
    """Once is enough: the style does not depend on the theme, and every setStyle()
    polishes all widgets again."""
    global _app_style
    if _app_style is None or not isValid(_app_style):
        _app_style = AppStyle()
        app.setStyle(_app_style)


def apply_theme(app: QApplication, theme="obsidian") -> None:
    """Activate a theme.  *theme* is a THEMES key; "dark"/"light"/bool still work."""
    global _current, _theme_key
    _theme_key = normalize_theme(theme)
    _current = dict(THEMES[_theme_key])
    state = accents()
    _current.update(derive_accents(state.palette, _current))
    _use_app_style(app)
    try:  # native title bars and file dialogs follow the theme (Qt 6.8+)
        app.styleHints().setColorScheme(Qt.ColorScheme.Dark if _current["dark"] else Qt.ColorScheme.Light)
    except AttributeError:
        pass
    app.setPalette(build_palette(_current))
    static = dict(_current)
    static.update(derive_accents(None, _current))
    app.setStyleSheet(_build_sheet(static))
    for w in app.topLevelWidgets():
        if w.isVisible() and w.isWindow():
            apply_window_chrome(w)
    state.retheme()


_tinted: "weakref.WeakSet[QWidget]" = weakref.WeakSet()


def tint_dialog(dialog: QWidget) -> None:
    """Give a dialog the live album accent, a matching title bar and a size that
    fits the screen.  It follows theme and accent changes while it is open."""
    _tinted.add(dialog)
    dialog.setStyleSheet(_accent_sheet(_current))
    apply_window_chrome(dialog)
    fit_to_screen(dialog)


def _retint_dialogs() -> None:
    sheet = None
    for dialog in list(_tinted):
        if not isValid(dialog):
            _tinted.discard(dialog)
            continue
        sheet = sheet or _accent_sheet(_current)
        if dialog.styleSheet() != sheet:
            dialog.setStyleSheet(sheet)
            apply_window_chrome(dialog)


def fit_to_screen(widget: QWidget) -> None:
    """Shrink a window that is larger than its screen.  A 1440p display at 200 %
    has only 1280 x 720 logical pixels, less the taskbar and the title bar."""
    screen = widget.screen() or QApplication.primaryScreen()
    if screen is None:
        return
    area = screen.availableGeometry()
    width, height = area.width() - 24, area.height() - 56      # frame and title bar
    if widget.width() > width or widget.height() > height:
        widget.resize(min(widget.width(), width), min(widget.height(), height))


def apply_window_chrome(widget: QWidget) -> None:
    """Colour the native Windows 11 title bar like the window background."""
    if sys.platform != "win32" or QApplication.platformName() != "windows":
        return
    try:
        import ctypes
        c = QColor(_current["window"])
        t = QColor(_current["text"])
        hwnd = ctypes.c_void_p(int(widget.winId()))
        dwm = ctypes.windll.dwmapi.DwmSetWindowAttribute
        for attribute, value in ((20, 1 if _current["dark"] else 0),
                                 (35, c.red() | c.green() << 8 | c.blue() << 16),
                                 (36, t.red() | t.green() << 8 | t.blue() << 16)):
            data = ctypes.c_int(value)
            dwm(hwnd, attribute, ctypes.byref(data), ctypes.sizeof(data))
    except Exception:
        log.debug("Window chrome not available", exc_info=True)


def rgba(color: str, alpha: float) -> QColor:
    c = QColor(color)
    c.setAlphaF(max(0.0, min(1.0, alpha)))
    return c


# ------------------------------------------------------------------- icons
def _arrow_head(p: QPainter, tip: QPointF, angle: float, size: float) -> None:
    a1, a2 = angle + math.radians(150), angle - math.radians(150)
    p.drawPolygon(QPolygonF([tip,
                             QPointF(tip.x() + size * math.cos(a1), tip.y() + size * math.sin(a1)),
                             QPointF(tip.x() + size * math.cos(a2), tip.y() + size * math.sin(a2))]))


class _Pen:
    """Small drawing vocabulary on a unit square (0..1)."""

    def __init__(self, p: QPainter, color: QColor):
        self.p = p
        self.c = color
        self.soft = QColor(color)
        self.soft.setAlphaF(color.alphaF() * 0.42)

    def solid(self, soft: bool = False):
        self.p.setPen(Qt.NoPen)
        self.p.setBrush(self.soft if soft else self.c)

    def stroke(self, width: float = 0.08, soft: bool = False):
        self.p.setPen(QPen(self.soft if soft else self.c, width, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        self.p.setBrush(Qt.NoBrush)

    def line(self, *pts):
        self.p.drawPolyline(QPolygonF([QPointF(x, y) for x, y in pts]))

    def poly(self, *pts):
        self.p.drawPolygon(QPolygonF([QPointF(x, y) for x, y in pts]))

    def rect(self, x, y, w, h, r=0.0):
        self.p.drawRoundedRect(QRectF(x, y, w, h), r, r)

    def circle(self, x, y, r):
        self.p.drawEllipse(QPointF(x, y), r, r)

    def arc(self, x, y, w, h, start, span):
        self.p.drawArc(QRectF(x, y, w, h), int(start * 16), int(span * 16))


def _i_play(d):
    d.solid()
    path = QPainterPath()
    path.moveTo(0.30, 0.20)
    path.lineTo(0.80, 0.50)
    path.lineTo(0.30, 0.80)
    path.closeSubpath()
    d.p.setPen(QPen(d.c, 0.06, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
    d.p.drawPath(path)


def _i_pause(d):
    d.solid()
    d.rect(0.25, 0.20, 0.17, 0.60, 0.05)
    d.rect(0.58, 0.20, 0.17, 0.60, 0.05)


def _i_stop(d):
    d.solid()
    d.rect(0.25, 0.25, 0.50, 0.50, 0.08)


def _i_prev(d):
    d.solid()
    d.rect(0.19, 0.24, 0.09, 0.52, 0.04)
    d.p.setPen(QPen(d.c, 0.05, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
    d.poly((0.78, 0.26), (0.38, 0.50), (0.78, 0.74))


def _i_next(d):
    d.solid()
    d.rect(0.72, 0.24, 0.09, 0.52, 0.04)
    d.p.setPen(QPen(d.c, 0.05, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
    d.poly((0.22, 0.26), (0.62, 0.50), (0.22, 0.74))


def _i_shuffle(d):
    for soft, y0, y1 in ((True, 0.68, 0.32), (False, 0.32, 0.68)):
        d.stroke(0.08, soft)
        path = QPainterPath(QPointF(0.12, y0))
        path.cubicTo(0.45, y0, 0.50, y1, 0.78, y1)
        d.p.drawPath(path)
        d.solid(soft)
        _arrow_head(d.p, QPointF(0.92, y1), 0, 0.17)


def _i_repeat(d):
    d.stroke(0.08)
    d.arc(0.16, 0.26, 0.68, 0.48, 30, 300)
    d.solid()
    _arrow_head(d.p, QPointF(0.81, 0.29), math.radians(-60), 0.18)


def _i_repeat1(d):
    _i_repeat(d)
    d.stroke(0.075)
    d.line((0.46, 0.45), (0.52, 0.40), (0.52, 0.60))


def _i_stopafter(d):
    d.stroke(0.08)
    d.line((0.12, 0.50), (0.48, 0.50))
    d.solid()
    _arrow_head(d.p, QPointF(0.60, 0.50), 0, 0.18)
    d.rect(0.66, 0.31, 0.24, 0.38, 0.05)


def _speaker(d):
    d.solid()
    d.p.setPen(QPen(d.c, 0.04, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
    d.poly((0.12, 0.39), (0.28, 0.39), (0.49, 0.21), (0.49, 0.79), (0.28, 0.61), (0.12, 0.61))


def _i_volume(d):
    _speaker(d)
    d.stroke(0.07)
    d.arc(0.42, 0.34, 0.24, 0.32, -55, 110)
    d.stroke(0.07, True)
    d.arc(0.36, 0.20, 0.48, 0.60, -55, 110)


def _i_mute(d):
    _speaker(d)
    d.stroke(0.07)
    d.line((0.64, 0.38), (0.87, 0.62))
    d.line((0.87, 0.38), (0.64, 0.62))


def _i_eq(d):
    for x, y in ((0.25, 0.62), (0.50, 0.35), (0.75, 0.55)):
        d.stroke(0.07, True)
        d.line((x, 0.16), (x, 0.84))
        d.solid()
        d.circle(x, y, 0.10)


def _i_plus(d):
    d.stroke(0.085)
    d.line((0.50, 0.22), (0.50, 0.78))
    d.line((0.22, 0.50), (0.78, 0.50))


def _i_disc(d):
    d.stroke(0.065)
    d.circle(0.50, 0.50, 0.37)
    d.stroke(0.05, True)
    d.arc(0.26, 0.26, 0.48, 0.48, 100, 70)
    d.arc(0.26, 0.26, 0.48, 0.48, -80, 70)
    d.solid()
    d.circle(0.50, 0.50, 0.09)


def _i_search(d):
    d.stroke(0.085)
    d.circle(0.43, 0.43, 0.24)
    d.line((0.61, 0.61), (0.81, 0.81))


def _i_stage(d):
    d.stroke(0.08)
    d.line((0.17, 0.36), (0.17, 0.17), (0.36, 0.17))
    d.line((0.64, 0.17), (0.83, 0.17), (0.83, 0.36))
    d.line((0.83, 0.64), (0.83, 0.83), (0.64, 0.83))
    d.line((0.36, 0.83), (0.17, 0.83), (0.17, 0.64))
    d.solid(True)
    d.circle(0.50, 0.50, 0.15)


def _i_exit_stage(d):
    d.stroke(0.08)
    d.line((0.36, 0.15), (0.36, 0.36), (0.15, 0.36))
    d.line((0.64, 0.15), (0.64, 0.36), (0.85, 0.36))
    d.line((0.85, 0.64), (0.64, 0.64), (0.64, 0.85))
    d.line((0.15, 0.64), (0.36, 0.64), (0.36, 0.85))


def _i_mini(d):
    d.stroke(0.07, True)
    d.rect(0.12, 0.18, 0.76, 0.60, 0.10)
    d.solid()
    d.rect(0.44, 0.48, 0.36, 0.22, 0.07)


def _i_expand(d):
    d.stroke(0.08)
    d.line((0.56, 0.20), (0.80, 0.20), (0.80, 0.44))
    d.line((0.80, 0.20), (0.56, 0.44))
    d.line((0.44, 0.80), (0.20, 0.80), (0.20, 0.56))
    d.line((0.20, 0.80), (0.44, 0.56))


def _i_pin(d):
    d.solid()
    d.p.setPen(QPen(d.c, 0.05, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
    d.poly((0.37, 0.16), (0.63, 0.16), (0.60, 0.42), (0.72, 0.57), (0.28, 0.57), (0.40, 0.42))
    d.stroke(0.07)
    d.line((0.50, 0.57), (0.50, 0.86))


def _i_note(d):
    d.solid()
    d.circle(0.32, 0.73, 0.12)
    d.solid(True)
    d.circle(0.71, 0.65, 0.12)
    d.stroke(0.075)
    d.line((0.43, 0.72), (0.43, 0.26), (0.82, 0.17), (0.82, 0.64))


def _i_list(d):
    for y in (0.26, 0.50, 0.74):
        d.solid(True)
        d.circle(0.18, y, 0.055)
        d.stroke(0.085)
        d.line((0.34, y), (0.86, y))


def _i_grid(d):
    d.solid()
    d.rect(0.15, 0.15, 0.31, 0.31, 0.05)
    d.rect(0.54, 0.54, 0.31, 0.31, 0.05)
    d.solid(True)
    d.rect(0.54, 0.15, 0.31, 0.31, 0.05)
    d.rect(0.15, 0.54, 0.31, 0.31, 0.05)


def _i_library(d):
    d.stroke(0.07)
    d.rect(0.16, 0.18, 0.15, 0.64, 0.04)
    d.stroke(0.07, True)
    d.rect(0.40, 0.18, 0.15, 0.64, 0.04)
    d.stroke(0.07)
    d.line((0.66, 0.23), (0.78, 0.20), (0.89, 0.77), (0.77, 0.80), (0.66, 0.23))


def _i_playlist(d):
    d.stroke(0.075)
    d.line((0.15, 0.26), (0.85, 0.26))
    d.stroke(0.075, True)
    d.line((0.15, 0.50), (0.52, 0.50))
    d.line((0.15, 0.74), (0.44, 0.74))
    d.solid()
    d.p.setPen(QPen(d.c, 0.05, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
    d.poly((0.62, 0.48), (0.86, 0.64), (0.62, 0.80))


def _i_folder(d):
    d.solid(True)
    d.rect(0.12, 0.40, 0.76, 0.40, 0.07)
    d.stroke(0.07)
    d.line((0.12, 0.40), (0.12, 0.25), (0.40, 0.25), (0.48, 0.34), (0.88, 0.34), (0.88, 0.40))
    d.rect(0.12, 0.40, 0.76, 0.40, 0.07)


def _i_stream(d):
    d.solid()
    d.circle(0.50, 0.50, 0.085)
    d.stroke(0.07)
    d.arc(0.30, 0.30, 0.40, 0.40, -42, 84)
    d.arc(0.30, 0.30, 0.40, 0.40, 138, 84)
    d.stroke(0.07, True)
    d.arc(0.13, 0.13, 0.74, 0.74, -42, 84)
    d.arc(0.13, 0.13, 0.74, 0.74, 138, 84)


def _i_insights(d):
    d.solid(True)
    d.rect(0.16, 0.54, 0.15, 0.28, 0.03)
    d.rect(0.69, 0.40, 0.15, 0.42, 0.03)
    d.solid()
    d.rect(0.425, 0.20, 0.15, 0.62, 0.03)


def _i_spark(d):
    def star(cx, cy, r):
        path = QPainterPath(QPointF(cx, cy - r))
        for ex, ey in ((cx + r, cy), (cx, cy + r), (cx - r, cy), (cx, cy - r)):
            path.quadTo(QPointF(cx, cy), QPointF(ex, ey))
        d.p.drawPath(path)
    d.solid()
    star(0.42, 0.55, 0.34)
    d.solid(True)
    star(0.78, 0.25, 0.17)


def _i_heart(d):
    d.solid()
    path = QPainterPath(QPointF(0.50, 0.82))
    path.cubicTo(0.10, 0.55, 0.12, 0.22, 0.33, 0.21)
    path.cubicTo(0.43, 0.21, 0.48, 0.28, 0.50, 0.34)
    path.cubicTo(0.52, 0.28, 0.57, 0.21, 0.67, 0.21)
    path.cubicTo(0.88, 0.22, 0.90, 0.55, 0.50, 0.82)
    d.p.drawPath(path)


def _i_star(d):
    """Five-pointed rating star (painted: a font glyph depends on the fallback font)."""
    d.solid()
    d.p.setPen(QPen(d.c, 0.04, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
    d.poly(*STAR)


def _i_star_empty(d):
    d.stroke(0.075)
    d.poly(*STAR)


def _i_gem(d):
    d.solid(True)
    d.poly((0.28, 0.22), (0.72, 0.22), (0.88, 0.42), (0.50, 0.84), (0.12, 0.42))
    d.stroke(0.06)
    d.poly((0.28, 0.22), (0.72, 0.22), (0.88, 0.42), (0.50, 0.84), (0.12, 0.42))
    d.line((0.12, 0.42), (0.88, 0.42))
    d.line((0.36, 0.42), (0.50, 0.82), (0.64, 0.42))


def _i_user(d):
    d.solid()
    d.circle(0.50, 0.34, 0.16)
    d.solid(True)
    path = QPainterPath(QPointF(0.18, 0.82))
    path.cubicTo(0.20, 0.50, 0.80, 0.50, 0.82, 0.82)
    path.closeSubpath()
    d.p.drawPath(path)


def _i_gear(d):
    d.stroke(0.10, True)
    for i in range(8):
        a = i * math.pi / 4
        d.line((0.5 + 0.30 * math.cos(a), 0.5 + 0.30 * math.sin(a)),
               (0.5 + 0.37 * math.cos(a), 0.5 + 0.37 * math.sin(a)))
    d.stroke(0.08)
    d.circle(0.50, 0.50, 0.25)
    d.solid()
    d.circle(0.50, 0.50, 0.08)


def _i_bars(d):
    d.solid()
    for x, h in ((0.14, 0.32), (0.31, 0.60), (0.48, 0.44), (0.65, 0.68), (0.82, 0.28)):
        d.rect(x - 0.045, 0.82 - h, 0.09, h, 0.03)


def _i_scope(d):
    d.stroke(0.075)
    path = QPainterPath(QPointF(0.10, 0.50))
    path.cubicTo(0.22, 0.05, 0.32, 0.05, 0.42, 0.50)
    path.cubicTo(0.52, 0.95, 0.62, 0.95, 0.70, 0.50)
    path.cubicTo(0.76, 0.22, 0.82, 0.22, 0.90, 0.50)
    d.p.drawPath(path)


def _i_pulse(d):
    d.solid()
    d.circle(0.50, 0.50, 0.13)
    d.stroke(0.06)
    d.circle(0.50, 0.50, 0.25)
    d.stroke(0.05, True)
    d.circle(0.50, 0.50, 0.38)


def _i_off(d):
    d.stroke(0.07, True)
    d.line((0.16, 0.50), (0.84, 0.50))
    d.solid()
    d.circle(0.50, 0.50, 0.06)


def _i_swatch(d):
    d.solid()
    d.p.drawPie(QRectF(0.16, 0.16, 0.68, 0.68), 90 * 16, 180 * 16)
    d.stroke(0.07)
    d.circle(0.50, 0.50, 0.34)


def _i_clock(d):
    d.stroke(0.075)
    d.circle(0.50, 0.50, 0.35)
    d.line((0.50, 0.30), (0.50, 0.50), (0.65, 0.59))


def _i_close(d):
    d.stroke(0.10)
    d.line((0.26, 0.26), (0.74, 0.74))
    d.line((0.74, 0.26), (0.26, 0.74))


def _i_check(d):
    d.stroke(0.14)
    d.line((0.20, 0.53), (0.42, 0.74), (0.80, 0.28))


def _i_chev_down(d):
    d.stroke(0.11)
    d.line((0.24, 0.38), (0.50, 0.64), (0.76, 0.38))


def _i_chev_up(d):
    d.stroke(0.11)
    d.line((0.24, 0.62), (0.50, 0.36), (0.76, 0.62))


def _i_chev_left(d):
    d.stroke(0.11)
    d.line((0.62, 0.24), (0.36, 0.50), (0.62, 0.76))


def _i_chev_right(d):
    d.stroke(0.11)
    d.line((0.38, 0.24), (0.64, 0.50), (0.38, 0.76))


# --- sidebar: one family on a 24 x 24 grid, every line 1.75 wide with round ends and corners.
# *fill* is the second tone, which only the active entry has.
NAV_GRID, NAV_LINE, NAV_FILL = 24.0, 1.75, 0.25


def _round_poly(points, radius: float = 1.4) -> QPainterPath:
    """Closed polygon with rounded corners."""
    path = QPainterPath()
    n = len(points)
    for i, (x, y) in enumerate(points):
        for j, join in ((i - 1, False), ((i + 1) % n, True)):
            dx, dy = points[j][0] - x, points[j][1] - y
            length = math.hypot(dx, dy)
            near = QPointF(x + dx / length * radius, y + dy / length * radius)
            if join:
                path.quadTo(QPointF(x, y), near)
            elif i:
                path.lineTo(near)
            else:
                path.moveTo(near)
    path.closeSubpath()
    return path


def _nav_shapes(kind: str) -> tuple[list[QPainterPath], list[QPainterPath]]:
    """(closed shapes: outlined, and filled while active; open lines)"""
    closed, lines = [], []

    def rect(x, y, w, h, r=1.4):
        closed.append(QPainterPath())
        closed[-1].addRoundedRect(QRectF(x, y, w, h), r, r)

    def circle(x, y, r):
        closed.append(QPainterPath())
        closed[-1].addEllipse(QPointF(x, y), r, r)

    def line(*points):
        lines.append(QPainterPath(QPointF(*points[0])))
        for point in points[1:]:
            lines[-1].lineTo(*point)

    def arc(radius, start):
        box = QRectF(12 - radius, 12 - radius, 2 * radius, 2 * radius)
        lines.append(QPainterPath())
        lines[-1].arcMoveTo(box, start)
        lines[-1].arcTo(box, start, 90)

    if kind == "context":           # a pair of notes
        circle(6.5, 17.5, 2.75)
        circle(17.5, 15.5, 2.75)
        line((9.25, 17.5), (9.25, 6.0), (20.25, 4.0), (20.25, 15.5))
    elif kind == "collection":      # two records in a shelf and one that leans
        rect(3.5, 4.0, 4.5, 16.0)
        rect(8.0, 4.0, 4.5, 16.0)
        closed.append(_round_poly([(14.1, 5.4), (18.0, 4.4), (21.4, 18.6), (17.5, 19.6)]))
    elif kind == "playlists":
        line((3.5, 6.0), (20.5, 6.0))
        line((3.5, 12.0), (10.5, 12.0))
        line((3.5, 18.0), (10.5, 18.0))
        closed.append(_round_poly([(14.5, 10.5), (20.75, 15.0), (14.5, 19.5)], 1.0))
    elif kind == "files":
        closed.append(_round_poly([(3.5, 4.5), (9.5, 4.5), (11.75, 7.25), (20.5, 7.25), (20.5, 19.5), (3.5, 19.5)], 1.6))
        line((3.9, 11.0), (20.1, 11.0))
    elif kind == "streaming":
        circle(12.0, 12.0, 2.5)
        for start in (-45, 135):
            arc(5.75, start)
            arc(9.25, start)
    else:                           # insights
        rect(3.5, 12.5, 4.5, 7.5)
        rect(9.75, 4.0, 4.5, 16.0)
        rect(16.0, 8.5, 4.5, 11.5)
    return closed, lines


_nav_paths: dict[str, tuple[list[QPainterPath], list[QPainterPath]]] = {}


def draw_nav_icon(p: QPainter, kind: str, x: float, y: float, line, fill=None) -> None:
    """Sidebar icon with its top left corner at (x, y), 24 logical pixels wide.
    *fill*: the second tone of the active entry."""
    if kind not in _nav_paths:
        _nav_paths[kind] = _nav_shapes(kind)
    closed, lines = _nav_paths[kind]
    p.save()
    p.setRenderHint(QPainter.Antialiasing)
    p.translate(x, y)
    if fill is not None:
        p.setPen(Qt.NoPen)
        p.setBrush(rgba(fill, NAV_FILL))
        for path in closed:
            p.drawPath(path)
    p.setPen(QPen(QColor(line), NAV_LINE, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
    p.setBrush(Qt.NoBrush)
    for path in closed + lines:
        p.drawPath(path)
    p.restore()


def _i_output(d):
    """Headphones"""
    d.stroke(0.075)
    d.arc(0.17, 0.15, 0.66, 0.70, 0, 180)
    d.line((0.17, 0.50), (0.17, 0.62))
    d.line((0.83, 0.50), (0.83, 0.62))
    d.solid()
    d.rect(0.13, 0.55, 0.18, 0.29, 0.07)
    d.rect(0.69, 0.55, 0.18, 0.29, 0.07)


def _i_undo(d):
    d.stroke(0.085)
    d.arc(0.20, 0.22, 0.60, 0.60, -120, 250)
    d.solid()
    _arrow_head(d.p, QPointF(0.20, 0.30), math.radians(125), 0.24)


def _i_edit(d):
    d.stroke(0.075)
    d.poly((0.20, 0.80), (0.25, 0.60), (0.66, 0.19), (0.81, 0.34), (0.40, 0.75))
    d.line((0.56, 0.29), (0.71, 0.44))


STAR = [(0.5 + r * math.sin(i * math.pi / 5), 0.53 - r * math.cos(i * math.pi / 5))
        for i, r in enumerate((0.44, 0.19) * 5)]
ICONS = {name[3:]: fn for name, fn in list(globals().items()) if name.startswith("_i_")}
ICONS["repeatoff"] = _i_repeat


def draw_icon(p: QPainter, kind: str, rect: QRectF, color) -> None:
    """Paint a vector icon into *rect* (square, logical coordinates)."""
    painter = ICONS.get(kind)
    if painter is None:
        log.warning("Unknown icon %r", kind)
        return
    side = min(rect.width(), rect.height())
    p.save()
    p.setRenderHint(QPainter.Antialiasing)
    p.translate(rect.center().x() - side / 2, rect.center().y() - side / 2)
    p.scale(side, side)
    painter(_Pen(p, QColor(color)))
    p.restore()


def make_icon(kind: str, color: str | None = None, size: int = 64) -> QIcon:
    return _make_icon(kind, color or current()["text"], size)


@lru_cache(maxsize=256)
def _make_icon(kind: str, color: str, size: int) -> QIcon:
    pm = QPixmap(size, size)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    draw_icon(p, kind, QRectF(0, 0, size, size), color)
    p.end()
    return QIcon(pm)


def placeholder_cover(size: int = 300, tokens: dict | None = None) -> QPixmap:
    """Neutral vinyl-style cover for tracks without artwork."""
    c = tokens or current()
    pm = QPixmap(size, size)
    pm.fill(QColor(c["raised"]))
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing)
    s = float(size)
    p.setBrush(Qt.NoBrush)
    p.setPen(QPen(QColor(c["border"]), max(1.5, s / 90)))
    for r in (0.34, 0.27, 0.20):
        p.drawEllipse(QPointF(s / 2, s / 2), s * r, s * r)
    p.setPen(Qt.NoPen)
    p.setBrush(QColor(c["dim"]))
    p.drawEllipse(QPointF(s / 2, s / 2), s * 0.075, s * 0.075)
    p.setBrush(QColor(c["raised"]))
    p.drawEllipse(QPointF(s / 2, s / 2), s * 0.022, s * 0.022)
    p.end()
    return pm


def ui_font(point: float, weight: int = QFont.Normal) -> QFont:
    f = QFont()
    f.setFamilies(["Segoe UI Variable Display", "Segoe UI Variable Text", "Segoe UI"])
    f.setPointSizeF(point)
    f.setWeight(QFont.Weight(weight))
    return f


# --------------------------------------------------------------- formatting
def one_line(text) -> str:
    """Tags may contain line breaks and tabs; single-line widgets may not."""
    return " ".join(str(text or "").split())


def plain_tip(text: str) -> str:
    """Tooltip text from tags or file names, never interpreted as HTML."""
    return f"<p style='white-space:pre-wrap'>{escape(text)}</p>" if GuiQt.mightBeRichText(text) else text


def fmt_time(seconds: float | None) -> str:
    if seconds is None or seconds != seconds or seconds < 0 or seconds == float("inf"):
        seconds = 0
    seconds = int(seconds)
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def spec_text(track: dict | None) -> str:
    """e.g. 'FLAC 24-bit / 96kHz • 2840 kbps'."""
    if not track:
        return ""
    parts = [str(track.get("format") or "").strip() or "Audio"]
    depth = int(track.get("bitdepth") or 0)
    rate = int(track.get("samplerate") or 0)
    spec = []
    if depth:
        spec.append(f"{depth}-bit")
    if rate:
        khz = rate / 1000.0
        spec.append(f"{khz:g}kHz")
    text = parts[0]
    if spec:
        text += " " + " / ".join(spec)
    br = int(track.get("bitrate") or 0)
    if br:
        text += f" • {br} kbps"
    return text
