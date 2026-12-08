"""Check that a test current is reasonable for the battery."""

import math
from dataclasses import dataclass
from typing import Optional

# Highest C-rate accepted when the battery's maximum discharge current is unknown
MAX_C_RATE_SHORT_TEST = 2.0  # Quick load sweeps (tens of seconds)
MAX_C_RATE_DISCHARGE = 1.0  # Full discharge (capacity) tests
# A max discharge current above this C-rate is not believable for one battery (even
# high-drain cells and RC packs stay below it): it is ignored, e.g. a value left over
# from another battery's preset
MAX_PLAUSIBLE_C_RATE = 100.0
# Protected cell without a known max discharge current: stay below common protection
# trip currents (typically 3-6 A)
PROTECTED_DEFAULT_MAX_A = 3.0


@dataclass(frozen=True)
class CRateWarning:
    limit_a: float  # Highest acceptable current
    message: str


def check_c_rate(
    current_a: float,
    capacity_mah: Optional[float],
    max_c_rate: float,
    max_discharge_a: Optional[float] = None,
) -> Optional[CRateWarning]:
    """Return a warning if current_a is too high for the battery.

    The battery's maximum continuous discharge current (from its datasheet) is
    the limit when known; otherwise max_c_rate times the nominal capacity.
    Without either the current cannot be checked, which is reported as a
    warning too (limit 0): missing data must not count as safe.
    """
    # Non-finite values (NaN, infinity) would make every comparison pass
    if not math.isfinite(current_a):
        return CRateWarning(0.0, "The test current is not a valid number.")
    if current_a <= 0:
        return None
    if max_discharge_a is not None and not math.isfinite(max_discharge_a):
        max_discharge_a = None
    if capacity_mah is not None and not math.isfinite(capacity_mah):
        capacity_mah = None
    implausible = ""
    if max_discharge_a and capacity_mah and capacity_mah > 0 \
            and max_discharge_a * 1000 / capacity_mah > MAX_PLAUSIBLE_C_RATE:
        implausible = (f"\n\nThe maximum discharge current in Battery Info ({max_discharge_a:g} A, "
                       f"{max_discharge_a * 1000 / capacity_mah:.0f}C) is not plausible for "
                       f"{capacity_mah:.0f} mAh and was ignored.")
        max_discharge_a = None
    if max_discharge_a and max_discharge_a > 0:
        if current_a <= max_discharge_a + 1e-9:
            return None
        return CRateWarning(max_discharge_a, (
            f"The test current of {current_a:.3f} A is above the battery's maximum "
            f"discharge current of {max_discharge_a:.3f} A (Battery Info)."
        ))
    if not capacity_mah or capacity_mah <= 0:
        return CRateWarning(0.0, (
            f"The test current of {current_a:.3f} A cannot be checked: neither the nominal "
            "capacity nor the maximum discharge current of the battery is set in Battery Info."
        ))
    c_rate = current_a * 1000 / capacity_mah
    if c_rate <= max_c_rate + 1e-9:
        return None
    limit = round(max_c_rate * capacity_mah / 1000, 3)
    return CRateWarning(limit, (
        f"The test current of {current_a:.3f} A is {c_rate:.1f}C for a battery with "
        f"a nominal capacity of {capacity_mah:.0f} mAh (limit {max_c_rate:g}C, "
        f"i.e. {limit:.3f} A, as the maximum discharge current is not set).\n\n"
        "Small or low-rate cells (e.g. LiPo pouch cells) can be stressed or damaged." + implausible
    ))


def estimated_cr_current(resistance_ohm: float, voltage_v: Optional[float]) -> Optional[float]:
    """Current drawn in constant-resistance mode (I = V / R), if it can be estimated."""
    if (not voltage_v or not resistance_ohm or not math.isfinite(voltage_v)
            or not math.isfinite(resistance_ohm) or voltage_v <= 0 or resistance_ohm <= 0):
        return None
    return voltage_v / resistance_ohm
