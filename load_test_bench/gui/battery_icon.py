"""Small drawn icon showing the kind of battery (cell, AA, pouch, pack)."""

import re
from typing import Optional

from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QColor, QPainter, QPen, QPixmap

from ..automation.plausibility import is_cylindrical

CYLINDER = "cylinder"  # 18650 / 21700
AA = "aa"  # AA / AAA
POUCH = "pouch"  # LiPo pouch cell
PACK = "pack"  # Camera / device battery pack
COIN = "coin"  # Coin cell (LIR2032 etc.)
SLA = "sla"  # Sealed lead acid block
NINE_V = "9v"  # 9V block

CATEGORY_SHAPES = {
    "Camera": PACK,
    "Cylindrical": CYLINDER,
    "AA/AAA/9V": AA,
    "LiPo pouch": POUCH,
    "RC LiPo": POUCH,
    "Coin": COIN,
    "Lead acid": SLA,
}

DEFAULT_COLORS = {CYLINDER: "#4a7bb7", AA: "#3a9a5b", POUCH: "#e8c440", PACK: "#4a4a4a", COIN: "#c0c0c0", SLA: "#2b2b2b", NINE_V: "#3a9a5b"}


def battery_shape(info: dict, category: Optional[str] = None) -> str:
    """Guess the battery shape from the battery info or the preset category."""
    dims = info.get("dimensions_mm") or {}
    text = f"{info.get('name', '')} {info.get('oem_equivalent', '')}".upper()
    if re.search(r"\b9V\b", text) and info.get("technology") in ("NiMH", "NiCd", "Li-Ion"):
        return NINE_V
    if info.get("technology") == "Lead Acid":
        return SLA
    if category in CATEGORY_SHAPES:
        return CATEGORY_SHAPES[category]
    if re.search(r"\b[LC]IR?\d{4}\b|\bCR\d{4}\b", text):
        return COIN
    if info.get("technology") == "LiPo":
        return POUCH
    if any(code in text for code in ("18650", "21700", "26650", "14500", "18350", "16340", "RCR123", "32700")):
        return CYLINDER
    if info.get("technology") in ("NiMH", "NiCd") or "AA" in text.split():
        return AA
    if dims.get("width") and dims.get("width") == dims.get("thickness") and is_cylindrical(info):
        return CYLINDER
    return PACK


def battery_pixmap(shape: str, color: Optional[str] = None, width: int = 40, height: int = 22,
                   protected: bool = False) -> QPixmap:
    """Draw a small side view of the battery in the given wrap color."""
    pixmap = QPixmap(width, height)
    pixmap.fill(Qt.transparent)
    fill = QColor(color) if color and QColor(color).isValid() else QColor(DEFAULT_COLORS[shape])
    outline = fill.darker(170) if fill.lightness() > 60 else QColor("#999999")

    p = QPainter(pixmap)
    p.setRenderHint(QPainter.Antialiasing)
    p.setPen(QPen(outline, 1))

    if shape in (CYLINDER, AA):
        nub_w = 3 if shape == CYLINDER else 4
        body_h = height - 6 if shape == CYLINDER else height - 9
        body = QRectF(1.5, (height - body_h) / 2, width - nub_w - 3, body_h)
        p.setBrush(fill)
        p.drawRoundedRect(body, 3, 3)
        # Positive terminal
        nub_h = body_h * (0.45 if shape == CYLINDER else 0.35)
        p.setBrush(QColor("#c8c8c8"))
        p.drawRoundedRect(QRectF(body.right(), (height - nub_h) / 2, nub_w, nub_h), 1, 1)
        # Highlight
        p.setPen(QPen(QColor(255, 255, 255, 90), 2))
        p.drawLine(int(body.left() + 4), int(body.top() + 3), int(body.right() - 4), int(body.top() + 3))
        if protected:
            # Protection board at the negative end: green strip
            p.setPen(Qt.NoPen)
            p.setBrush(QColor("#2e7d32"))
            p.drawRect(QRectF(body.left() + 1, body.top() + 1, 4, body.height() - 2))
    elif shape == POUCH:
        # Flat cell in (usually yellow) tape, protection board on the right end with red/black leads
        body = QRectF(1.5, 2.5, width - 9, height - 5)
        p.setBrush(fill)
        p.drawRoundedRect(body, 2, 2)
        p.setPen(QPen(fill.darker(115), 1))
        p.drawRect(body.adjusted(3, 3, -3, -3))
        p.setPen(QPen(outline, 1))
        p.setBrush(QColor("#2e7d32"))  # Protection PCB
        p.drawRect(QRectF(body.right() - 4, body.top() + 1, 4, body.height() - 2))
        for y, wire in ((height * 0.38, "#d32f2f"), (height * 0.62, "#222222")):
            p.setPen(QPen(QColor(wire), 2))
            p.drawLine(int(body.right()), int(y), width - 1, int(y))
    elif shape == COIN:
        # Coin seen from the positive side: disc with a raised rim
        d = height - 3
        disc = QRectF((width - d) / 2, 1.5, d, d)
        p.setBrush(fill)
        p.drawEllipse(disc)
        p.setPen(QPen(fill.darker(130), 1))
        p.drawEllipse(disc.adjusted(3, 3, -3, -3))
        p.setPen(QPen(QColor(255, 255, 255, 140), 1.5))
        p.drawArc(disc.adjusted(2, 2, -2, -2), 100 * 16, 70 * 16)  # Highlight
        # "+" mark
        p.setPen(QPen(fill.darker(200), 1.5))
        c = disc.center()
        p.drawLine(int(c.x() - 3), int(c.y()), int(c.x() + 3), int(c.y()))
        p.drawLine(int(c.x()), int(c.y() - 3), int(c.x()), int(c.y() + 3))
    elif shape == SLA:
        # Block with red (+) and black (-) terminals on top
        body = QRectF(1.5, 5.5, width - 3, height - 7)
        p.setBrush(fill)
        p.drawRoundedRect(body, 2, 2)
        p.setPen(Qt.NoPen)
        for x, terminal in ((width * 0.2, "#d32f2f"), (width * 0.7, "#222222")):
            p.setBrush(QColor(terminal))
            p.drawRect(QRectF(x, 1.5, 6, 4))
        p.setBrush(QColor(255, 255, 255, 60))
        p.drawRect(QRectF(body.left() + 4, body.top() + 4, body.width() - 8, body.height() * 0.35))
    elif shape == NINE_V:
        # Upright block with snap terminals on the right end
        body = QRectF(1.5, 2.5, width - 8, height - 5)
        p.setBrush(fill)
        p.drawRoundedRect(body, 2, 2)
        p.setBrush(QColor("#c8c8c8"))
        p.drawRect(QRectF(body.right(), height * 0.22, 4, height * 0.2))  # Hexagonal (-)
        p.drawEllipse(QRectF(body.right(), height * 0.58, 4, height * 0.2))  # Round (+)
    else:  # PACK
        body = QRectF(1.5, 2.5, width - 3, height - 5)
        p.setBrush(fill)
        p.drawRoundedRect(body, 3, 3)
        # Contacts on one end
        p.setPen(Qt.NoPen)
        p.setBrush(QColor("#d4af37"))
        for i in range(3):
            p.drawRect(QRectF(body.right() - 5, body.top() + 3 + i * (body.height() - 6) / 3, 3, 2.5))
        # Label
        p.setBrush(QColor(255, 255, 255, 70))
        p.drawRect(QRectF(body.left() + 4, body.top() + 4, body.width() * 0.5, body.height() - 8))

    p.end()
    return pixmap
