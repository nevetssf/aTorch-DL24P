"""Resistance during a capacity test (HPPC-like): a short current pulse every few % of capacity.

At each step (every step_pct of the nominal capacity discharged) the current is raised
from the test current to the pulse current for pulse_s seconds and set back. The
resistance at that state of charge is (V before - V at the end of the pulse) /
(I pulse - I before). Aged cells mainly show a rising resistance at a low state of
charge, which a single sweep of a full battery misses. Pulses of a few seconds are
long enough for the DL24P's ~1 s averaged readings.

State of charge = 100 % - discharged / nominal (assumes a full charge at the start).
The capacity drawn during the pulses counts in the test's capacity. A pulse is skipped
(and no further ones are made) when it would take the voltage near the cutoff: the
DL24P would end the test early.
"""

import statistics
from dataclasses import asdict, dataclass
from typing import List, Optional

DEFAULT_STEP_PCT = 10
DEFAULT_PULSE_S = 10
MIN_PULSE_S = 3
MAX_PULSE_S = 60
# Readings at the test current needed before a pulse (the voltage settles after a step)
BASE_READINGS = 3
# A reading belongs to the pulse once the current rose by this fraction of the step
PULSE_CURRENT_FRACTION = 0.8
# No reading at the pulse current this long after the pulse should have ended: give up on it
PULSE_TIMEOUT_S = 5.0
# Skip a pulse whose predicted voltage is within this fraction above the cutoff
CUTOFF_MARGIN_FRACTION = 0.05
# The resistance rises steeply near the end: the prediction uses the last resistance plus its last
# rise, times this factor
PREDICTION_FACTOR = 1.3
# The first pulse (no resistance known yet) needs the voltage this fraction above the cutoff
FIRST_PULSE_HEADROOM_FRACTION = 0.10
PULSE = "pulse"
BASE = "base"


@dataclass(frozen=True)
class HppcPoint:
    soc_pct: float
    discharged_mah: float
    base_v: float
    pulse_v: float
    base_a: float
    pulse_a: float
    resistance_ohm: float

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data) -> Optional["HppcPoint"]:
        if not isinstance(data, dict):
            return None
        try:
            return cls(**{k: float(data[k]) for k in cls.__dataclass_fields__})
        except (KeyError, TypeError, ValueError):
            return None


class HppcRunner:
    """Fed with every valid status of the test; tells the caller when to switch the current."""

    def __init__(self, nominal_mah: float, step_pct: float, base_a: float, pulse_a: float,
                 pulse_s: float, cutoff_v: float):
        self.nominal_mah = nominal_mah
        self.step_mah = nominal_mah * step_pct / 100
        self.base_a = base_a
        self.pulse_a = pulse_a
        self.pulse_s = pulse_s
        self.cutoff_v = cutoff_v
        self.points: List[HppcPoint] = []
        self.next_mah = 0.0  # First pulse right after the start (full battery)
        self.done = False  # No more pulses (near the cutoff, or the device refused one)
        self.in_pulse = False
        self._base = []  # (current, voltage) at the test current since the last pulse
        self._pulse = []
        self._pulse_started = 0.0
        self._pulse_discharged = 0.0
        self._pulse_base = None

    def soc_pct(self, discharged_mah: float) -> float:
        return max(0.0, 100.0 - 100.0 * discharged_mah / self.nominal_mah)

    def predicted_resistance(self) -> Optional[float]:
        """Conservative resistance for the next pulse: it rises fastest near the end of the discharge."""
        if not self.points:
            return None
        last = self.points[-1].resistance_ohm
        rise = last - self.points[-2].resistance_ohm if len(self.points) >= 2 else 0.0
        return (last + max(0.0, rise)) * PREDICTION_FACTOR

    def pulse_is_safe(self, base_v: float) -> bool:
        """False if the pulse could take the voltage to the cutoff (the DL24P would end the test)."""
        resistance = self.predicted_resistance()
        if resistance is None:
            return base_v >= self.cutoff_v * (1 + FIRST_PULSE_HEADROOM_FRACTION)
        predicted = base_v - resistance * (self.pulse_a - self.base_a)
        return predicted >= self.cutoff_v * (1 + CUTOFF_MARGIN_FRACTION)

    def update(self, now: float, discharged_mah: float, current_a: float, voltage_v: float) -> Optional[str]:
        """One reading with the load on: PULSE / BASE when the current must be switched, else None."""
        if current_a is None or voltage_v is None:
            return None
        if self.in_pulse:
            threshold = self.base_a + PULSE_CURRENT_FRACTION * (self.pulse_a - self.base_a)
            if current_a >= threshold:
                self._pulse.append((current_a, voltage_v))
            elapsed = now - self._pulse_started
            if elapsed >= self.pulse_s and self._pulse:
                self._finish_pulse()
                return BASE
            if elapsed >= self.pulse_s + PULSE_TIMEOUT_S:
                self.in_pulse = False  # The pulse current never showed: no point, no more pulses
                self.done = True
                self._base = []
                return BASE
            return None
        if self.done:
            return None
        if abs(current_a - self.base_a) <= max(0.02, 0.1 * self.base_a):
            self._base.append((current_a, voltage_v))
            self._base = self._base[-BASE_READINGS:]
        else:
            self._base = []  # Not (yet) at the test current, e.g. while the load starts
        if discharged_mah < self.next_mah or len(self._base) < BASE_READINGS:
            return None
        base_v = statistics.median(v for _, v in self._base)
        if not self.pulse_is_safe(base_v):
            self.done = True  # The voltage only falls from here: no further pulses either
            return None
        self.in_pulse = True
        self._pulse = []
        self._pulse_started = now
        self._pulse_discharged = discharged_mah
        self._pulse_base = (statistics.median(i for i, _ in self._base), base_v)
        return PULSE

    def _finish_pulse(self) -> None:
        self.in_pulse = False
        base_i, base_v = self._pulse_base
        pulse_i, pulse_v = self._pulse[-1]  # End of the pulse: the voltage has settled most
        self._base = []
        while self.next_mah <= self._pulse_discharged:
            self.next_mah += self.step_mah
        delta_i = pulse_i - base_i
        if delta_i <= 0:
            return
        resistance = (base_v - pulse_v) / delta_i
        if resistance <= 0:
            return
        self.points.append(HppcPoint(self.soc_pct(self._pulse_discharged), self._pulse_discharged,
                                     base_v, pulse_v, base_i, pulse_i, resistance))
