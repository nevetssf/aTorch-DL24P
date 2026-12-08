"""Sanity check of a battery's stated capacity against its physical size.

Fake cells are often sold with impossible capacities (e.g. a "9900 mAh" 18650).
The stated capacity also sets the current limits, so an impossible value would
allow far too high test currents.
"""

import math
import re
from typing import Optional

from .cutoff_check import NOMINAL_CELL_V

# Upper bound of volumetric energy density per chemistry (Wh/L), with margin over
# the best cells available (Li-ion 18650/21700 ~760 Wh/L, NiMH AA ~370 Wh/L).
MAX_ENERGY_DENSITY_WH_L = {
    "Li-Ion": 850,
    "LiPo": 850,
    "LiFePO4": 450,
    "NiMH": 450,
    "NiCd": 250,
    "Lead Acid": 150,
}

# Cylindrical size codes: DDLLL = diameter (mm), length (0.1 mm), e.g. 18650.
# Only known codes, so that other 5-digit numbers in a name are not taken as sizes.
CYLINDER_CODES = ("10440", "14250", "14500", "14650", "16340", "16650", "18350", "18490", "18500",
                  "18650", "20700", "21700", "22650", "26650", "26700", "32650", "32700", "46800")
_CYLINDER_CODE = re.compile(r"(?<!\d)(%s)(?!\d)" % "|".join(CYLINDER_CODES))
_NAMED_SIZES = {"AAA": (10.5, 44.5), "AA": (14.5, 50.5)}  # diameter, length (mm)


def _cylinder_volume_l(diameter_mm: float, length_mm: float) -> float:
    return math.pi * (diameter_mm / 2) ** 2 * length_mm * 1e-6


# Name hints that the battery is a pack of several cells (2S, 2P, 4x, pack)
# Cell model codes like INR21700-50S or "40P" are not pack markers: the marker must not
# follow a dash and the counts must be realistic (S up to 24, P up to 19).
_PACK_HINT = re.compile(
    r"(?<![\w-])(?:[1-9]|1\d|2[0-4])\s*S(?:\s*(?:[1-9]|1\d)\s*P)?(?!\w)"
    r"|(?<![\w-])(?:[1-9]|1\d)\s*P(?!\w)"
    r"|\b\d+\s*X\b|\bPACK\b")
_COIN_CODE = re.compile(r"\b[LC]?IR?\d{4}\b|\bCR\d{4}\b")


def _name_text(info: dict) -> str:
    return f"{info.get('name', '')} {info.get('oem_equivalent', '')}".upper()


def _single_cell_size(info: dict) -> Optional[tuple]:
    """(diameter, length) in mm of a cylindrical cell named by its size code, AA/AAA or coin."""
    text = _name_text(info)
    if _PACK_HINT.search(text):
        return None
    match = _CYLINDER_CODE.search(text)
    if match:
        code = match.group(1)
        return int(code[:2]), int(code[2:]) / 10
    words = set(re.findall(r"[A-Z0-9]+", text))
    for name, (diameter, length) in _NAMED_SIZES.items():  # AAA before AA
        if name in words:
            return diameter, length
    return None


def is_cylindrical(info: dict) -> bool:
    """True if the name identifies a cylindrical cell (18650, AA, LIR2032...).

    Equal width and thickness alone does not mean a cylinder: square prismatic
    cells exist.
    """
    return _single_cell_size(info) is not None or bool(_COIN_CODE.search(_name_text(info)))


def battery_volume_l(info: dict) -> Optional[float]:
    """Volume in litres from the dimensions, or from a single cell's size code in the name."""
    dims = info.get("dimensions_mm") or {}
    length, width, thickness = (dims.get(k) or 0 for k in ("length", "width", "thickness"))
    if length and width and thickness:
        if width == thickness and is_cylindrical(info):  # width = thickness = diameter
            return _cylinder_volume_l(width, length)
        return length * width * thickness * 1e-6

    size = _single_cell_size(info)
    if size is None:
        return None
    # A size code gives one cell's volume: only valid if the battery is one cell
    technology = info.get("technology", "")
    nominal = NOMINAL_CELL_V.get(technology)
    if nominal and (info.get("rated_voltage") or 0) > 1.5 * nominal:
        return None
    return _cylinder_volume_l(*size)


def max_plausible_capacity_mah(info: dict) -> Optional[float]:
    """Highest capacity physically possible for this size and chemistry, or None if unknown."""
    density = MAX_ENERGY_DENSITY_WH_L.get(info.get("technology", ""))
    volume = battery_volume_l(info)
    voltage = info.get("rated_voltage") or 0
    if not density or not volume or voltage <= 0:
        return None
    return volume * density / voltage * 1000


# A fake label says nothing about the real capacity, which is usually far below the
# best cells of that size (fake "9900 mAh" 18650s hold about 1000-1500 mAh)
SUSPECTED_FAKE_CAPACITY_FRACTION = 1 / 3
# ... and with an unverified label the current is capped for screening anyway
SUSPECTED_FAKE_MAX_CURRENT_A = 0.5


# Conservative energy density of LiPo pouch cells for estimating an unreadable capacity.
# Real cells reach about 260 Wh/L (tiny) to 435 Wh/L (503450 and larger); small cells lose
# more of their volume to the pouch seal. Interpolated by volume, giving roughly 70-80 %
# of the typical capacity, so that current limits based on it err on the safe side.
POUCH_ESTIMATE_WH_L = ((1500, 200.0), (8000, 320.0))  # (volume mm³, Wh/L)


def estimate_pouch_capacity_mah(length_mm: float, width_mm: float, thickness_mm: float,
                                voltage_v: float = 3.7) -> Optional[float]:
    """Conservative capacity estimate of a LiPo pouch cell from its dimensions."""
    dims = (length_mm, width_mm, thickness_mm, voltage_v)
    if not all(isinstance(x, (int, float)) and math.isfinite(x) and x > 0 for x in dims):
        return None
    volume_mm3 = length_mm * width_mm * thickness_mm
    (v0, d0), (v1, d1) = POUCH_ESTIMATE_WH_L
    if volume_mm3 <= v0:
        density = d0
    elif volume_mm3 >= v1:
        density = d1
    else:
        density = d0 + (d1 - d0) * (volume_mm3 - v0) / (v1 - v0)
    return volume_mm3 * 1e-6 * density / voltage_v * 1000


def capacity_warning(info: dict) -> Optional[str]:
    """Explanation if the stated capacity is impossible for the battery's size, else None."""
    capacity = info.get("nominal_capacity_mah") or info.get("nominal_capacity") or 0
    limit = max_plausible_capacity_mah(info)
    if not capacity or limit is None or capacity <= limit:
        return None
    return (f"{capacity:.0f} mAh is not possible for this size of {info.get('technology')} battery "
            f"(at most about {limit:.0f} mAh). The label may be fake: the test current is "
            f"limited to {SUSPECTED_FAKE_MAX_CURRENT_A:g} A.")


def capacity_for_limits(info: dict) -> Optional[float]:
    """Capacity to base current limits on.

    The stated capacity, or for an impossible (probably fake) label a
    conservative fraction of the best possible capacity for that size.
    """
    capacity = info.get("nominal_capacity_mah") or info.get("nominal_capacity")
    limit = max_plausible_capacity_mah(info)
    if capacity and limit is not None and capacity > limit:
        return limit * SUSPECTED_FAKE_CAPACITY_FRACTION
    return capacity
