"""Check that a voltage cutoff makes sense for the battery under test.

The DL24P compares the cutoff with the whole pack voltage, so a per-cell value
(e.g. 3.2 V) used on a multi-cell pack would let the cells discharge far too low.
"""

import math
from dataclasses import dataclass
from typing import Optional


@dataclass(frozen=True)
class CellLimits:
    nominal_v: float  # Nominal cell voltage
    min_cutoff_v: float  # Lowest acceptable cutoff per cell
    recommended_cutoff_v: float  # Suggested cutoff per cell
    max_v: float  # Highest resting cell voltage right after charging (with headroom)


CELL_LIMITS = {
    "Li-Ion": CellLimits(3.7, 2.5, 3.0, 4.4),
    "LiPo": CellLimits(3.7, 2.5, 3.0, 4.4),
    "LiFePO4": CellLimits(3.2, 2.0, 2.5, 3.7),
    "NiMH": CellLimits(1.2, 0.9, 1.0, 1.6),
    "NiCd": CellLimits(1.2, 0.9, 1.0, 1.6),
    "Lead Acid": CellLimits(2.0, 1.75, 1.8, 2.45),
}

# Rated voltage below this fraction of one nominal cell means a cell with built-in
# regulator (e.g. 1.5 V Li-Ion AA): its terminal voltage says nothing about the cell.
REGULATED_FRACTION = 0.8


def _valid(value: Optional[float]) -> Optional[float]:
    """The value if it is a finite positive number, else None (invalid metadata or reading)."""
    try:
        return value if value is not None and math.isfinite(value) and value > 0 else None
    except TypeError:
        return None


def is_regulated(technology: str, rated_voltage_v: float, measured_v: Optional[float] = None) -> bool:
    """True for cells whose rated voltage is well below one nominal cell (built-in converter).

    A measured voltage of a real cell (or pack) overrides a mistyped rated
    voltage, so a wrong entry cannot switch off the safety checks.
    """
    limits = CELL_LIMITS.get(technology)
    rated_voltage_v, measured_v = _valid(rated_voltage_v), _valid(measured_v)
    if not (limits and rated_voltage_v and rated_voltage_v < REGULATED_FRACTION * limits.nominal_v):
        return False
    return not (measured_v and measured_v >= REGULATED_FRACTION * limits.nominal_v)

NOMINAL_CELL_V = {name: limits.nominal_v for name, limits in CELL_LIMITS.items()}


def _cell_counts(limits: CellLimits, rated_voltage_v: float, measured_v: Optional[float]) -> tuple:
    """Cells in series from the rated voltage, and the minimum implied by the measured voltage."""
    rated_voltage_v, measured_v = _valid(rated_voltage_v), _valid(measured_v)
    cells_info = max(1, round(rated_voltage_v / limits.nominal_v)) if rated_voltage_v else 1
    cells_measured = math.ceil(measured_v / limits.max_v - 1e-6) if measured_v and measured_v > 0 else 0
    return cells_info, cells_measured


def series_cells(technology: str, rated_voltage_v: float, measured_v: Optional[float] = None) -> int:
    """Cells in series of the pack (0 if unknown or a regulated cell)."""
    limits = CELL_LIMITS.get(technology)
    if limits is None or is_regulated(technology, rated_voltage_v, measured_v):
        return 0
    return max(_cell_counts(limits, rated_voltage_v, measured_v))


# Chemistries where an unbalanced series pack can over-discharge a single cell
BALANCE_CHEMISTRIES = {"Li-Ion", "LiPo", "LiFePO4"}


@dataclass(frozen=True)
class CutoffWarning:
    cells: int  # Cells in series assumed for the check
    suggested_v: float  # Suggested cutoff for the whole pack
    message: str


def check_cutoff(
    cutoff_v: float,
    technology: str,
    rated_voltage_v: float,
    measured_v: Optional[float] = None,
) -> Optional[CutoffWarning]:
    """Return a warning if the cutoff is below the safe minimum for the pack.

    The cell count is the higher of the count from the rated voltage and the
    minimum count implied by the measured voltage (a pack cannot be above
    cells x fully-charged cell voltage), so a 2S pack is caught even when the
    battery info was left at 1S.
    """
    limits = CELL_LIMITS.get(technology)
    if limits is None or is_regulated(technology, rated_voltage_v, measured_v):
        return None
    if not (isinstance(cutoff_v, (int, float)) and math.isfinite(cutoff_v)):
        cutoff_v = 0.0  # Invalid cutoff: treat as none, so the check below flags it

    cells_info, cells_measured = _cell_counts(limits, rated_voltage_v, measured_v)
    cells = max(cells_info, cells_measured)

    min_v = cells * limits.min_cutoff_v
    if cutoff_v >= min_v:
        return None

    # A cutoff that looks like a per-cell value is scaled; otherwise use the recommended one
    per_cell = cutoff_v if limits.min_cutoff_v <= cutoff_v <= limits.max_v else limits.recommended_cutoff_v
    suggested = round(per_cell * cells, 2)

    if cells_measured > cells_info:
        source = f"the measured {measured_v:.2f} V (Battery Info says {rated_voltage_v:.2f} V)"
    else:
        source = f"Rated Voltage {rated_voltage_v:.2f} V"
    message = (
        f"The cutoff of {cutoff_v:.2f} V is below the minimum of {min_v:.2f} V "
        f"for a {cells}S {technology} pack ({limits.min_cutoff_v:.2f} V per cell), "
        f"based on {source}.\n\n"
        f"The cutoff applies to the whole pack, so the cells would be discharged to "
        f"{cutoff_v / cells:.2f} V each.\n\n"
        f"Suggested cutoff: {suggested:.2f} V ({per_cell:.2f} V per cell)."
    )
    return CutoffWarning(cells, suggested, message)
