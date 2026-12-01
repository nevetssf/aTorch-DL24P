"""Rate a battery's internal resistance measured by the Battery Load test.

The DL24P measures voltage at its own terminals (2-wire), so the measured
resistance includes leads, holder and contacts. Thresholds are therefore
per-cell values for a typical test setup, not datasheet cell values.
"""

import math
from dataclasses import dataclass
from typing import Optional

from .cutoff_check import is_regulated

OK = "ok"
WARNING = "warning"
BAD = "bad"
UNKNOWN = "unknown"

# Minimum R² for the linear fit to be considered reliable
MIN_R_SQUARED = 0.98
# Typical resistance of a cell protection board (MOSFETs + nickel strip), allowed on top
PROTECTION_ALLOWANCE_MOHM = 50
# Minimum distinct current levels for a meaningful fit (two points always give R² = 1)
MIN_CURRENT_LEVELS = 3


def current_levels(currents) -> int:
    """Number of distinct current levels (10 mA steps) held for at least two samples.

    Single samples (e.g. while the current ramps between sweep steps) do not count.
    """
    counts = {}
    for current in currents:
        if current is not None and math.isfinite(current) and current > 0.001:
            level = round(current, 2)
            counts[level] = counts.get(level, 0) + 1
    return sum(1 for n in counts.values() if n >= 2)


def step_resistances(samples) -> list:
    """Resistance of each current step against the open-circuit voltage.

    Args:
        samples: (current, voltage) pairs in time order

    Returns:
        (current, resistance) per current level held for at least two samples,
        using the median of each step. Empty without an open-circuit reading
        before the first load. Includes polarization, so it is at least the
        resistance of a clean fit.
    """
    ocv_samples, steps = [], {}
    for current, voltage in samples:
        if current is None or voltage is None or not math.isfinite(current) or not math.isfinite(voltage):
            continue
        if current <= 0.001:
            if not steps:  # Only rest readings before the first load
                ocv_samples.append(voltage)
            continue
        steps.setdefault(round(current, 2), []).append((current, voltage))
    if not ocv_samples:
        return []
    ocv = _median(ocv_samples[-5:])
    result = []
    for level in sorted(steps):
        points = steps[level]
        if len(points) < 2:
            continue
        current = _median([c for c, _ in points])
        voltage = _median([v for _, v in points])
        if current > 0 and ocv > voltage:
            result.append((current, (ocv - voltage) / current))
    return result


def _median(values):
    values = sorted(values)
    mid = len(values) // 2
    return values[mid] if len(values) % 2 else (values[mid - 1] + values[mid]) / 2

# Thresholds apply to cells of at least this capacity. Resistance of smaller
# cells scales roughly with 1/capacity, so their limits are raised accordingly.
REFERENCE_CAPACITY_MAH = 1000


@dataclass(frozen=True)
class Chemistry:
    nominal_v: float  # Nominal cell voltage
    min_v: float  # Plausible open-circuit cell voltage range
    max_v: float
    ok_mohm: float  # Per-cell resistance below this is OK
    bad_mohm: float  # Per-cell resistance at or above this is possibly bad


CHEMISTRIES = {
    "Li-Ion": Chemistry(3.7, 2.5, 4.4, 150, 300),
    "LiPo": Chemistry(3.7, 2.5, 4.4, 150, 300),
    "LiFePO4": Chemistry(3.2, 2.0, 3.7, 120, 250),
    "NiMH": Chemistry(1.2, 0.9, 1.6, 150, 300),
    "NiCd": Chemistry(1.2, 0.9, 1.6, 150, 300),
}


@dataclass(frozen=True)
class Rating:
    level: str  # OK, WARNING, BAD or UNKNOWN
    label: str  # Short text for the summary table
    details: str  # Explanation (tooltip)


def rate_resistance(
    resistance_ohm: Optional[float],
    r_squared: Optional[float],
    technology: str,
    rated_voltage_v: float,
    max_voltage_v: Optional[float] = None,
    nominal_capacity_mah: Optional[float] = None,
    levels: Optional[int] = None,
    protected: bool = False,
    steps: Optional[list] = None,
) -> Rating:
    """Rate measured internal resistance.

    Args:
        resistance_ohm: Resistance from the V-I fit
        r_squared: R² of the fit
        technology: Battery technology from battery info (e.g. "Li-Ion")
        rated_voltage_v: Rated voltage from battery info, used for cell count
        max_voltage_v: Highest measured voltage (open circuit), used to check
            that the rated voltage matches the battery under test
        nominal_capacity_mah: Nominal capacity; limits are raised for small cells
        levels: Distinct current levels in the fit (see current_levels); fewer than
            MIN_CURRENT_LEVELS gives "Inconclusive"
        protected: Battery with a protection board, whose resistance is allowed on top
        steps: (current, resistance) per step from step_resistances. When the fit is
            unreliable but every step is at or above the "possibly bad" limit, the
            rating is "Possibly bad" instead of "Inconclusive".
    """
    if resistance_ohm is None or not math.isfinite(resistance_ohm) or resistance_ohm <= 0:
        return Rating(UNKNOWN, "n/a", "No valid resistance measurement")

    if technology == "Lead Acid":
        # A block is only ~20-30 mΩ when new: less than the leads and clips of the
        # 2-wire DL24P setup add, so the measurement cannot tell good from bad.
        return Rating(UNKNOWN, "n/a", "No rating for lead acid: its resistance is too low to judge "
                                      "with the DL24P's 2-wire measurement (leads and clips dominate)")
    chem = CHEMISTRIES.get(technology)
    if chem is None:
        return Rating(UNKNOWN, "n/a", f"No resistance limits for {technology or 'unknown technology'}")
    if is_regulated(technology, rated_voltage_v, max_voltage_v):
        return Rating(UNKNOWN, "n/a", f"{rated_voltage_v:.1f} V {technology} has a built-in voltage converter; "
                                      "its measured resistance is not the cell's")

    cells = max(1, round(rated_voltage_v / chem.nominal_v)) if rated_voltage_v else 1

    if max_voltage_v is not None and not (cells * chem.min_v <= max_voltage_v <= cells * chem.max_v):
        return Rating(
            WARNING,
            "Check info",
            f"Measured {max_voltage_v:.2f} V does not match {cells}S {technology} "
            f"(rated {rated_voltage_v:.1f} V). Check Rated Voltage and Technology.",
        )

    scale = 1.0
    if nominal_capacity_mah and 0 < nominal_capacity_mah < REFERENCE_CAPACITY_MAH:
        scale = REFERENCE_CAPACITY_MAH / nominal_capacity_mah
    ok_mohm, bad_mohm = chem.ok_mohm * scale, chem.bad_mohm * scale
    if protected:  # One protection board per battery, shared by its cells
        ok_mohm += PROTECTION_ALLOWANCE_MOHM / cells
        bad_mohm += PROTECTION_ALLOWANCE_MOHM / cells

    per_cell_mohm = resistance_ohm * 1000 / cells
    limits = (
        f"{per_cell_mohm:.0f} mΩ per cell ({cells}S {technology}); "
        f"OK < {ok_mohm:.0f}, possibly bad ≥ {bad_mohm:.0f} mΩ"
        + (f" (raised for {nominal_capacity_mah:.0f} mAh)" if scale > 1 else "")
        + (f" (+{PROTECTION_ALLOWANCE_MOHM} mΩ for the protection board)" if protected else "")
        + ". Includes leads and contacts."
    )

    if per_cell_mohm >= bad_mohm:
        rating = Rating(BAD, "Possibly bad", limits + _capacity_advice(nominal_capacity_mah))
    elif per_cell_mohm >= ok_mohm:
        rating = Rating(WARNING, "Warning", limits + _capacity_advice(nominal_capacity_mah))
    else:
        rating = Rating(OK, "OK", limits)

    # Measurement quality comes first: an unreliable fit gives no health verdict
    problem = None
    if levels is not None and levels < MIN_CURRENT_LEVELS:
        problem = (f"Only {levels} current level(s) measured: at least {MIN_CURRENT_LEVELS} are needed "
                   f"for a meaningful resistance (with two, R² is always 1).")
    elif r_squared is None or not math.isfinite(r_squared) or not MIN_R_SQUARED <= r_squared <= 1.0 + 1e-9:
        fit = "no valid fit quality (R²)" if r_squared is None or not math.isfinite(r_squared) \
            else f"R² {r_squared:.3f} outside {MIN_R_SQUARED}..1"
        problem = (f"Measurement not reliable ({fit}): the voltage did not follow the current "
                   f"steps cleanly (contact, noise, or a worn cell whose voltage keeps falling under load).")
    if problem is None:
        return rating

    per_cell = [(current, r * 1000 / cells) for current, r in (steps or []) if math.isfinite(r)]
    if len(per_cell) >= 2 and all(r >= bad_mohm for _, r in per_cell):
        values = ", ".join(f"{r:.0f} mΩ at {current:.3f} A" for current, r in per_cell)
        return Rating(
            BAD, "Possibly bad",
            f"{problem}\n\nStill possibly bad: every step, measured against the open-circuit voltage "
            f"before the load, is at or above the limit of {bad_mohm:.0f} mΩ per cell ({values}). "
            f"A good cell would not reach it even with an unclean fit.\n\n{limits}"
            + _capacity_advice(nominal_capacity_mah))
    return Rating(UNKNOWN, "Inconclusive", f"{problem} {limits}")


def _capacity_advice(nominal_capacity_mah: Optional[float]) -> str:
    """Advice for aged cells: decide by a low-current capacity test, not by resistance alone."""
    current = ""
    if nominal_capacity_mah and nominal_capacity_mah > 0:
        current = f", i.e. {0.2 * nominal_capacity_mah / 1000:.2f} A"
    return (
        "\n\nHigh resistance limits high-drain use, but the battery may still be fine "
        "for low-drain devices. Before discarding it, measure its capacity in "
        f"Battery Capacity at a low current (about 0.2C{current}) and decide by the result "
        "(e.g. well below ~70-80 % of nominal capacity: replace)."
    )
