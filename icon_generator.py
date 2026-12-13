"""The emblem of the program: the Aura Dial, a machined volume knob in a ring of light.

    python icon_generator.py            writes app.ico and app_logo.png (build.bat does this)

draw_emblem() is the only drawing.  app.ico (title bar, taskbar, tray, AuraAudio.exe, Setup)
and app_logo.png (About dialog, Setup wizard) are made with it: every size is drawn eight
times as large with the geometry meant for that size, then reduced with a Lanczos filter.
The top bar of the window shows only the wordmark (ui_shell.Logo): the emblem is in the
title bar right above it.
"""
from __future__ import annotations

import math
import os
import sys

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import (QColor, QConicalGradient, QIcon, QImage, QLinearGradient, QPainter, QPen, QPixmap,
                           QPolygonF, QRadialGradient)

FOLDER = os.path.dirname(os.path.abspath(__file__))         # _internal in the built program
ICON_FILE, LOGO_FILE = os.path.join(FOLDER, "app.ico"), os.path.join(FOLDER, "app_logo.png")
ICON_SIZES = (16, 20, 24, 32, 40, 48, 64, 96, 128, 256)     # 20, 40, 96: 16, 32, 64 at 125 % and 150 %
LOGO_SIZE = 256
SMALL = 40                  # below this many pixels: bolder ring, a pointer instead of the knob, no glow

OBSIDIAN, METAL = "#0b0e14", "#242c3a"
CYAN, BLUE, ICE = "#00e5ff", "#3b82f6", "#f8fafc"

# Where the knob points, in degrees counter-clockwise from 3 o'clock as Qt counts them: half
# past one.  The halo is brightest there and darkens to cobalt on the opposite side.
LEVEL = 45


def _squircle(center: float, radius: float, power: float = 5.0) -> QPolygonF:
    """Superellipse: a square whose sides flow into the corners."""
    steps = 160
    shape = QPolygonF()
    for i in range(steps):
        angle = 2 * math.pi * i / steps
        x, y = math.cos(angle), math.sin(angle)
        shape.append(QPointF(center + radius * math.copysign(abs(x) ** (2 / power), x),
                             center + radius * math.copysign(abs(y) ** (2 / power), y)))
    return shape


def _polar(mid: float, radius: float, degrees: float) -> QPointF:
    a = math.radians(degrees)
    return QPointF(mid + radius * math.cos(a), mid - radius * math.sin(a))


def _gradient(gradient, stops):
    for at, color in stops:
        gradient.setColorAt(at, QColor(*color) if isinstance(color, tuple) else QColor(color))
    return gradient


def draw_emblem(p: QPainter, size: float, target: float | None = None) -> None:
    """Paint the emblem into the square (0, 0, size, size).

    *target* is the size of the finished image when the emblem is drawn larger in order to be
    reduced afterwards; it decides the geometry.  Below SMALL pixels the ring is bolder, a
    pointer stands in for the knob and the glow is left out."""
    s, mid = float(size), size / 2
    target = s if target is None else float(target)
    small = target < SMALL
    centre = QPointF(mid, mid)
    p.save()
    p.setRenderHint(QPainter.Antialiasing)

    # --- badge: obsidian, with a machined edge that catches a little light at the top
    edge = max(s / target, s / 64)
    p.setPen(QPen(_gradient(QLinearGradient(0, 0, 0, s), ((0.0, "#4a5772"), (0.3, METAL), (1.0, "#161b25"))), edge))
    p.setBrush(_gradient(QLinearGradient(0, 0, 0, s), ((0.0, "#171d2a"), (0.5, OBSIDIAN), (1.0, "#07090d"))))
    p.drawPolygon(_squircle(mid, mid - edge / 2))

    radius, width = ((0.35, 0.12) if small else (0.335, 0.078))
    radius, width = radius * s, width * s

    # --- halo: white-hot where the knob points, electric cyan, cobalt on the far side
    def halo(alpha_far: int = 255):
        far = QColor(BLUE)
        far.setAlpha(alpha_far)
        return _gradient(QConicalGradient(centre, LEVEL),
                         ((0.0, "#d6fcff"), (0.07, CYAN), (0.3, "#1c9dfa"), (0.5, far),
                          (0.7, "#1c9dfa"), (0.93, CYAN), (1.0, "#d6fcff")))

    p.setBrush(Qt.NoBrush)
    if not small:
        reach = 0.48 * s                                # the obsidian catches the light around the ring
        p.setPen(Qt.NoPen)
        p.setBrush(_gradient(QRadialGradient(centre, reach),
                             ((0.0, (26, 163, 255, 0)), (0.5, (26, 163, 255, 0)),
                              (radius / reach, (26, 163, 255, 30)), (1.0, (26, 163, 255, 0)))))
        p.drawEllipse(centre, reach, reach)
        p.setBrush(Qt.NoBrush)
        p.setOpacity(0.032)
        for i in range(10):                             # bloom: wider and wider, each one faint
            p.setPen(QPen(halo(90), width * (1.3 + 0.24 * i)))
            p.drawEllipse(centre, radius, radius)
        p.setOpacity(1.0)
    p.setPen(QPen(halo(), width))
    p.drawEllipse(centre, radius, radius)
    if not small:                                       # the hottest point
        hot, glow = _polar(mid, radius, LEVEL), width * 1.15
        p.setPen(Qt.NoPen)
        p.setBrush(_gradient(QRadialGradient(hot, glow),
                             ((0.0, (255, 255, 255, 235)), (0.3, (214, 251, 255, 150)), (1.0, (0, 229, 255, 0)))))
        p.drawEllipse(hot, glow, glow)

    # --- knob: machined aluminium, anodised dark, lit from the hot side of the halo
    knob = (0.205 if small else 0.2) * s
    light = (_polar(mid, knob, LEVEL), _polar(mid, knob, LEVEL + 180))
    p.setPen(Qt.NoPen)
    if not small:
        drop = QPointF(mid, mid + 0.03 * s)
        p.setBrush(_gradient(QRadialGradient(drop, knob * 1.32), ((0.72, (0, 0, 0, 170)), (1.0, (0, 0, 0, 0)))))
        p.drawEllipse(drop, knob * 1.32, knob * 1.32)
    p.setBrush(_gradient(QLinearGradient(*light), ((0.0, "#6a7894"), (0.5, "#2a3343"), (1.0, "#10141c"))))
    p.drawEllipse(centre, knob, knob)
    face = knob * (0.84 if small else 0.88)
    p.setBrush(_gradient(QLinearGradient(*light),
                         ((0.0, "#2c3546"), (1.0, "#3a4559")) if small else ((0.0, "#151b27"), (1.0, "#2c3648"))))
    p.drawEllipse(centre, face, face)
    if target >= 64:                                    # brushed metal
        p.setBrush(_gradient(QConicalGradient(centre, LEVEL),
                             [(i / 8, (255, 255, 255, 15 if i % 2 else 0)) for i in range(9)]))
        p.drawEllipse(centre, face, face)

    # --- the line on the knob, pointing into the light
    a, b = _polar(mid, knob * (0.22 if small else 0.3), LEVEL), _polar(mid, knob * (0.78 if small else 0.72), LEVEL)
    line = 0.1 if small else (0.05 if target < 96 else 0.044)
    if not small:
        p.setPen(QPen(QColor(0, 229, 255, 70), 2 * line * s, Qt.SolidLine, Qt.RoundCap))
        p.drawLine(a, b)
    p.setPen(QPen(QColor(ICE if small else "#e9fdff"), line * s, Qt.SolidLine, Qt.RoundCap))
    p.drawLine(a, b)
    p.restore()


def _image(size: int):
    """The emblem as a Pillow image of size × size pixels, drawn 8 times as large and reduced
    with a Lanczos filter (Pillow does it on premultiplied alpha, so edges stay clean)."""
    from PIL import Image

    big = min(2048, max(512, 8 * size))
    hi = QImage(big, big, QImage.Format_ARGB32_Premultiplied)
    hi.fill(Qt.transparent)
    p = QPainter(hi)
    draw_emblem(p, big, target=size)
    p.end()
    hi = hi.convertToFormat(QImage.Format_RGBA8888)
    image = Image.frombuffer("RGBA", (big, big), bytes(hi.constBits()), "raw", "RGBA", hi.bytesPerLine(), 1)
    return image.resize((size, size), Image.Resampling.LANCZOS)


def _qimage(image) -> QImage:
    data = image.convert("RGBA").tobytes()
    return QImage(data, image.width, image.height, image.width * 4, QImage.Format_RGBA8888).copy()


def render(size: int) -> QImage:
    return _qimage(_image(size))


def app_icon() -> QIcon:
    """Window and tray icon: app.ico, or painted here if the file is missing."""
    icon = QIcon(ICON_FILE) if os.path.isfile(ICON_FILE) else QIcon()
    if not icon.availableSizes():
        icon = QIcon()
        for size in ICON_SIZES:
            icon.addPixmap(QPixmap.fromImage(render(size)))
    return icon


def logo(side: int, dpr: float) -> QPixmap:
    """app_logo.png with *side* logical pixels, reduced with a Lanczos filter; the emblem is
    painted instead if the file is missing or smaller than needed."""
    from PIL import Image

    px = round(side * dpr)
    try:
        with Image.open(LOGO_FILE) as file:
            image = _qimage(file.convert("RGBA").resize((px, px), Image.Resampling.LANCZOS)) if file.width >= px else None
    except OSError:
        image = None
    pixmap = QPixmap.fromImage(image if image is not None else render(px))
    pixmap.setDevicePixelRatio(dpr)
    return pixmap


def write_files(icon_file: str = ICON_FILE, logo_file: str = LOGO_FILE) -> None:
    """Every layer of app.ico is a PNG of its own, drawn for its size."""
    frames = [_image(size) for size in ICON_SIZES]
    frames[-1].save(icon_file, format="ICO", sizes=[f.size for f in frames], append_images=frames[:-1])
    _image(LOGO_SIZE).save(logo_file, "PNG", optimize=True)


if __name__ == "__main__":
    from PySide6.QtGui import QGuiApplication

    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    _app = QGuiApplication([])
    write_files()
    print(f"Written: {ICON_FILE}\n         {LOGO_FILE}")
    sys.stdout.flush()
