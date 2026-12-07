"""Software temperature cutoff from the DL24P's external temperature probe.

The DL24P itself only protects its own heatsink; the external probe is shown and
logged but does not switch the load off. This cutoff switches the load off when
the probe (taped to the battery) reaches a limit. It only works while the app
runs and is connected, like the Bluetooth software cutoff.

Without a probe the DL24P reports a constant value of about 47.48 °C (seen on a
DL24P over USB HID), which looks like a valid temperature. The limit is therefore
at least 50 °C, and a test start warns when the probe reads that value.
"""

import math
from typing import Optional

DEFAULT_LIMIT_C = 60  # Typical upper discharge temperature of Li-ion/LiPo cells
# Above what the DL24P reports without a probe (47.48 °C), so a missing probe never trips
MIN_LIMIT_C = 50
MAX_LIMIT_C = 90
# What the DL24P reports with no probe connected
OPEN_PROBE_C = 47.48
OPEN_PROBE_TOLERANCE_C = 0.1
# Plausible range of a connected probe
MIN_PLAUSIBLE_C = -30.0
MAX_PLAUSIBLE_C = 150.0
# Consecutive readings at or above the limit before the load is switched off (one noisy reading is not enough)
CONSECUTIVE_READINGS = 2


def clamp_limit(limit_c, min_limit_c: float = MIN_LIMIT_C, default_c: float = DEFAULT_LIMIT_C) -> float:
    """Limit within the allowed range (a stored setting may be older or edited by hand)."""
    try:
        limit_c = float(limit_c)
    except (TypeError, ValueError):
        return default_c
    if not math.isfinite(limit_c):
        return default_c
    return min(MAX_LIMIT_C, max(min_limit_c, limit_c))


def probe_connected(temp_c: Optional[float]) -> bool:
    """True if the reading looks like a connected probe (not the open-probe value or nonsense)."""
    if temp_c is None or not math.isfinite(temp_c):
        return False
    if temp_c == 0:
        # Placeholder of sources without an external temperature (Bluetooth report, a HID status
        # without counters, older saved readings); a real probe reads milli-°C, never exactly 0
        return False
    if not MIN_PLAUSIBLE_C < temp_c < MAX_PLAUSIBLE_C:
        return False
    return abs(temp_c - OPEN_PROBE_C) > OPEN_PROBE_TOLERANCE_C


class TempCutoff:
    """Counts consecutive readings at or above the limit."""

    def __init__(self, limit_c: float = DEFAULT_LIMIT_C, min_limit_c: float = MIN_LIMIT_C,
                 default_c: float = DEFAULT_LIMIT_C):
        # Below the open-probe value (Monitor), readings close to it still never count
        self.limit_c = clamp_limit(limit_c, min_limit_c, default_c)
        self._count = 0

    def reset(self) -> None:
        self._count = 0

    def update(self, temp_c: Optional[float]) -> bool:
        """Feed one valid reading; True when the load must be switched off."""
        if not probe_connected(temp_c) or temp_c < self.limit_c:
            self._count = 0
            return False
        self._count += 1
        return self._count >= CONSECUTIVE_READINGS
