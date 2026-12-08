"""Monitor: log voltage and the external probe temperature with the load off.

For example a battery on an external charger: the DL24P cannot measure the
charging current (it only measures its own load), but it shows the voltage and,
with the probe taped to the battery, its temperature. Events fire once per run.
"""

import math
from typing import List, Optional, Tuple

from .event_command import TEMP_LIMIT, VOLTAGE_REACHED
from .temp_cutoff import CONSECUTIVE_READINGS, TempCutoff, probe_connected

# Charging is often limited to 45 °C (Li-ion/LiPo), so lower limits than the discharge cutoff
MIN_TEMP_LIMIT_C = 30
MAX_TEMP_LIMIT_C = 90
DEFAULT_TEMP_LIMIT_C = 45
DEFAULT_FULL_VOLTAGE_V = 4.20


class MonitorWatch:
    """Fires TEMP_LIMIT and VOLTAGE_REACHED once each, after consecutive readings at or above the limit."""

    def __init__(self, temp_limit_c: Optional[float] = None, voltage_limit_v: Optional[float] = None):
        self.temp_limit_c = temp_limit_c
        self.voltage_limit_v = voltage_limit_v
        self._temp = (TempCutoff(temp_limit_c, min_limit_c=MIN_TEMP_LIMIT_C,
                                default_c=DEFAULT_TEMP_LIMIT_C)
                      if temp_limit_c is not None else None)
        self._voltage_count = 0
        self.fired = set()
        self.max_temp_c: Optional[float] = None

    def update(self, temp_c: Optional[float], voltage_v: Optional[float]) -> List[Tuple[str, dict]]:
        """Feed one valid reading; the events that fire now with their values."""
        if probe_connected(temp_c):
            self.max_temp_c = temp_c if self.max_temp_c is None else max(self.max_temp_c, temp_c)
        events = []
        if self._temp is not None and TEMP_LIMIT not in self.fired and self._temp.update(temp_c):
            self.fired.add(TEMP_LIMIT)
            events.append((TEMP_LIMIT, {"temp_c": temp_c, "limit_c": self._temp.limit_c,
                                        "voltage_v": voltage_v}))
        if self.voltage_limit_v is not None and VOLTAGE_REACHED not in self.fired:
            if voltage_v is not None and math.isfinite(voltage_v) and voltage_v >= self.voltage_limit_v:
                self._voltage_count += 1
            else:
                self._voltage_count = 0
            if self._voltage_count >= CONSECUTIVE_READINGS:
                self.fired.add(VOLTAGE_REACHED)
                values = {"voltage_v": voltage_v, "limit_v": self.voltage_limit_v}
                if probe_connected(temp_c):
                    values["temp_c"] = temp_c
                events.append((VOLTAGE_REACHED, values))
        return events
