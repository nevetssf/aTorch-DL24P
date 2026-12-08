"""Capacity and resistance of a battery converted to 25 °C, from the external probe's temperature.

A cold battery has a higher internal resistance and gives less capacity, so tests at
different room temperatures are not comparable. With the probe taped to the battery,
the measured values are converted to 25 °C with simple typical models:

- Resistance: Arrhenius, R(T) = R25 * exp(B * (1/T - 1/T25)); B ~ 2250 K for Li-ion
  (the resistance about doubles between 25 °C and 0 °C).
- Capacity: below 25 °C a typical loss per °C at moderate discharge rates; above
  25 °C no correction (the gain is small and rate dependent).

These are approximations for typical cells (a few % for a few °C), meant to make
tests comparable, not exact values. Outside 0-45 °C no conversion is made.
"""

import math
import statistics
from typing import Iterable, Optional

from .temp_cutoff import probe_connected

REFERENCE_C = 25.0
MIN_COMPENSATION_C = 0.0
MAX_COMPENSATION_C = 45.0
# Probe readings needed for a battery temperature (one reading may be noise)
MIN_READINGS = 3
# Arrhenius constant of the internal resistance (K)
RESISTANCE_B_K = {"Li-Ion": 2250, "LiPo": 2250, "LiFePO4": 2800, "NiMH": 1800, "NiCd": 1800, "Lead Acid": 1500}
DEFAULT_RESISTANCE_B_K = 2250
# Capacity loss per °C below 25 °C (fraction of the 25 °C capacity)
CAPACITY_LOSS_PER_C = {"Li-Ion": 0.005, "LiPo": 0.005, "LiFePO4": 0.006, "NiMH": 0.006, "NiCd": 0.006,
                       "Lead Acid": 0.008}
DEFAULT_CAPACITY_LOSS_PER_C = 0.005


def battery_temperature(temps: Iterable[Optional[float]]) -> Optional[float]:
    """Median of the probe readings (readings without a probe are ignored), None with too few."""
    values = [t for t in temps if probe_connected(t)]
    if len(values) < MIN_READINGS:
        return None
    return statistics.median(values)


def _usable(temp_c: Optional[float]) -> bool:
    return (temp_c is not None and math.isfinite(temp_c)
            and MIN_COMPENSATION_C <= temp_c <= MAX_COMPENSATION_C)


def resistance_at_reference(resistance_ohm: Optional[float], temp_c: Optional[float],
                            technology: str = "") -> Optional[float]:
    """Resistance converted to 25 °C, None if not possible."""
    if resistance_ohm is None or not math.isfinite(resistance_ohm) or resistance_ohm <= 0 or not _usable(temp_c):
        return None
    b = RESISTANCE_B_K.get(technology, DEFAULT_RESISTANCE_B_K)
    t, t25 = temp_c + 273.15, REFERENCE_C + 273.15
    return resistance_ohm / math.exp(b * (1 / t - 1 / t25))


def capacity_at_reference(capacity_mah: Optional[float], temp_c: Optional[float],
                          technology: str = "") -> Optional[float]:
    """Capacity converted to 25 °C, None if not possible."""
    if capacity_mah is None or not math.isfinite(capacity_mah) or capacity_mah <= 0 or not _usable(temp_c):
        return None
    if temp_c >= REFERENCE_C:
        return capacity_mah
    loss = CAPACITY_LOSS_PER_C.get(technology, DEFAULT_CAPACITY_LOSS_PER_C)
    return capacity_mah / (1 - loss * (REFERENCE_C - temp_c))


def loaded_temperature(readings: Iterable[dict]) -> Optional[float]:
    """Battery temperature from saved readings (dicts) while the load drew current."""
    return battery_temperature(r.get("ext_temp_c") for r in readings
                               if isinstance(r, dict) and (r.get("current_a") or 0) > 0.01)

def compensation_note(value, temp_c, name: str) -> str:
    """Why a value could not be converted to 25 °C."""
    if value is None or not value:
        return f"No {name} to convert"
    if temp_c is None:
        return "No external probe on the battery"
    return f"Battery at {temp_c:.1f} °C: outside the range of the conversion (0-45 °C)"
