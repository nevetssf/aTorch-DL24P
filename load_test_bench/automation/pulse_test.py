"""Pulse test: short current pulses from a base current, like an RC car starting off.

The DL24P is read once per second and averages its measurements, so the voltage
dip during a sub-second pulse cannot be measured. What can be detected is the
outcome: after each pulse the battery must still supply the base current. A
battery whose protection board switched off reads (almost) 0 V; a voltage that
fell below the cutoff makes the DL24P switch the load off.
"""

import math
from dataclasses import dataclass, asdict
from typing import Iterable, Optional, Tuple

PASSED = "passed"
TRIPPED = "tripped"

# Reasons for a trip
SUPPLY_LOST = "supply_lost"  # Battery stopped supplying (protection board off)
CUTOFF = "cutoff"  # The DL24P switched the load off (voltage below the cutoff)
BELOW_CUTOFF = "below_cutoff"  # Estimated voltage during the pulse below the cutoff
TEMPERATURE = "temperature"  # The app's external temperature cutoff switched the load off

MIN_PULSE_WIDTH_MS = 50
MAX_PULSE_WIDTH_MS = 5000
DEFAULT_PULSE_WIDTH_MS = 300
# Check this long after a pulse ends: at least one status poll (1 s) after it
CHECK_DELAY_MS = 1500
# Stop if no reading arrives this long after a pulse (the battery cannot be checked)
CHECK_TIMEOUT_S = 5.0
# Interval must leave room for the pulse, the check and some margin
MIN_INTERVAL_MARGIN_MS = 500
# The DL24P can take several seconds after load-on before it draws current
LOAD_START_TIMEOUT_S = 15.0
# Base current the DL24P can regulate (it draws nothing below about 20 mA)
MIN_BASE_CURRENT_A = 0.03
# Below this voltage the battery is not supplying anything
SUPPLY_LOST_V = 0.5
# Below this fraction of the base current the battery is not supplying it
SUPPLY_LOST_CURRENT_FRACTION = 0.3
# Estimated pulse voltage closer to the cutoff than this fraction of it: low margin
LOW_MARGIN_FRACTION = 0.05
# The readings are averages over about a second; their fit is noisier than a sweep's
MIN_ESTIMATE_R_SQUARED = 0.5
# Readings at the base current: within this of it
BASE_TOLERANCE_A = 0.02
BASE_TOLERANCE_FRACTION = 0.1
# A reading must show a measurable part of a pulse before the fit is extrapolated to it
# (averaged readings of a short pulse rise only by width/averaging window of the step)
MIN_PULSE_RISE_A = 0.05
MIN_PULSE_RISE_FRACTION = 0.15


@dataclass(frozen=True)
class PulseEstimate:
    """Voltage during a pulse, estimated from the resistance of the averaged readings.

    The DL24P averages voltage and current over the same window, so averaged
    readings still lie on the battery's line V = V0 - R * I and their fit gives R.
    """
    base_v: float  # Lowest voltage at the base current
    pulse_v: float  # Estimated voltage during a pulse (from the lowest base voltage)
    margin_v: float  # pulse_v - cutoff
    resistance_ohm: float
    r_squared: float

    @property
    def low_margin(self) -> bool:
        return self.margin_v < LOW_MARGIN_FRACTION * (self.pulse_v - self.margin_v)

    @property
    def below_cutoff(self) -> bool:
        return self.margin_v < 0

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data) -> Optional["PulseEstimate"]:
        if not isinstance(data, dict):
            return None
        try:
            return cls(**{k: float(data[k]) for k in cls.__dataclass_fields__})
        except (KeyError, TypeError, ValueError):
            return None


def fit_resistance(samples: Iterable[Tuple[float, float]]) -> Tuple[Optional[float], Optional[float]]:
    """Resistance and R² of V = V0 - R * I over the loaded readings, (None, None) if not possible."""
    points = [(i, v) for i, v in samples
              if i is not None and v is not None and math.isfinite(i) and math.isfinite(v)
              and i > 0.001 and v > SUPPLY_LOST_V]
    if len(points) < 3:
        return None, None
    n = len(points)
    mean_i = sum(i for i, _ in points) / n
    mean_v = sum(v for _, v in points) / n
    sxx = sum((i - mean_i) ** 2 for i, _ in points)
    ss_tot = sum((v - mean_v) ** 2 for _, v in points)
    if sxx <= 0 or ss_tot <= 0:
        return None, None
    slope = sum((i - mean_i) * (v - mean_v) for i, v in points) / sxx
    intercept = mean_v - slope * mean_i
    ss_res = sum((v - (intercept + slope * i)) ** 2 for i, v in points)
    return -slope, 1 - ss_res / ss_tot


def estimate_pulse_voltage(samples: Iterable[Tuple[float, float]], base_a: float, pulse_a: float,
                           cutoff_v: float, resistance_ohm: Optional[float],
                           r_squared: Optional[float]) -> Optional[PulseEstimate]:
    """Estimated voltage during a pulse, or None without a usable fit or base readings."""
    if (resistance_ohm is None or r_squared is None or not math.isfinite(resistance_ohm)
            or not math.isfinite(r_squared) or resistance_ohm <= 0 or r_squared < MIN_ESTIMATE_R_SQUARED):
        return None
    samples = list(samples)
    rise = max(MIN_PULSE_RISE_A, MIN_PULSE_RISE_FRACTION * (pulse_a - base_a))
    if not any(i is not None and math.isfinite(i) and i >= base_a + rise for i, _ in samples):
        return None  # Only readings near the base current: noise, not the battery's line
    tolerance = max(BASE_TOLERANCE_A, BASE_TOLERANCE_FRACTION * base_a)
    base = [v for i, v in samples
            if i is not None and v is not None and math.isfinite(i) and math.isfinite(v)
            and abs(i - base_a) <= tolerance and v > SUPPLY_LOST_V]
    if not base:
        return None
    base_v = min(base)
    pulse_v = base_v - resistance_ohm * (pulse_a - base_a)
    return PulseEstimate(base_v, pulse_v, pulse_v - cutoff_v, resistance_ohm, r_squared)


def min_interval_s(pulse_width_ms: int) -> int:
    """Shortest interval (whole seconds) for a pulse width."""
    total_ms = pulse_width_ms + CHECK_DELAY_MS + MIN_INTERVAL_MARGIN_MS
    return -(-total_ms // 1000)


def trip_reason(load_on: bool, voltage_v: Optional[float], current_a: Optional[float],
                base_a: float) -> Optional[str]:
    """Reason why the battery no longer supplies the base current after a pulse, or None.

    A battery that switched itself off reads (almost) 0 V; the DL24P then switches
    the load off too, so the voltage decides between the two reasons.
    """
    if voltage_v is not None and voltage_v < SUPPLY_LOST_V:
        return SUPPLY_LOST
    if not load_on:
        return CUTOFF
    if voltage_v is None or current_a is None or current_a < SUPPLY_LOST_CURRENT_FRACTION * base_a:
        return SUPPLY_LOST
    return None


@dataclass(frozen=True)
class PulseResult:
    result: str  # PASSED or TRIPPED
    pulses_done: int  # Pulses applied (the tripping one included)
    pulses_total: int
    base_a: float
    pulse_a: float
    width_ms: int
    cutoff_v: float
    reason: Optional[str] = None  # SUPPLY_LOST or CUTOFF when tripped
    voltage_v: Optional[float] = None  # Voltage read after the last pulse
    estimate: Optional[dict] = None  # PulseEstimate from every reading of the test (not only logged ones)

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data) -> Optional["PulseResult"]:
        if not isinstance(data, dict):
            return None
        try:
            return cls(**{k: data.get(k) for k in cls.__dataclass_fields__})
        except TypeError:
            return None

    def label(self, estimate: Optional[PulseEstimate] = None) -> str:
        if self.result != PASSED:
            return "Tripped"
        if estimate is not None and estimate.below_cutoff:
            return "Below cutoff"  # Saved before the test stopped on the estimate
        return "Low margin" if estimate is not None and estimate.low_margin else "Passed"

    def details(self, estimate: Optional[PulseEstimate] = None) -> str:
        pulses = f"{self.pulse_a:g} A pulses of {self.width_ms} ms from {self.base_a:g} A"
        estimated = ""
        if estimate is not None:
            estimated = (f"\n\nEstimated voltage during a pulse: {estimate.pulse_v:.2f} V "
                         f"({estimate.margin_v:+.2f} V to the cutoff), from the lowest {estimate.base_v:.2f} V "
                         f"at {self.base_a:g} A and the resistance {estimate.resistance_ohm * 1000:.0f} mΩ of the "
                         f"averaged readings (R² {estimate.r_squared:.2f}; includes leads, approximate).")
        if self.result == PASSED and estimate is not None and estimate.below_cutoff:
            return (f"All {self.pulses_total} {pulses} ran, but the estimated voltage during a pulse is "
                    f"below the {self.cutoff_v:g} V cutoff. The DL24P's own cutoff reacts to the averaged "
                    "voltage and misses such short dips; a device that switches off at the cutoff voltage "
                    f"would stop.{estimated}\n\n"
                    "Measure the resistance with a Quick Health sweep; an aged pack usually needs replacing.")
        if self.result == PASSED:
            low = ""
            if estimate is not None and estimate.low_margin:
                low = (" But the estimated voltage during a pulse is close to the cutoff: with a little "
                       "more current, a colder or emptier battery it may trip.")
            return (f"All {self.pulses_total} {pulses}: the battery kept supplying the base current and "
                    f"the voltage stayed above the {self.cutoff_v:g} V cutoff.{low}{estimated}\n\n"
                    "The DL24P averages its readings over about a second, so the dip itself is not "
                    "measured. A device that switches off at a higher voltage than the cutoff may still "
                    "fail: set the cutoff to the voltage at which your device switches off.")
        if self.reason == TEMPERATURE:
            why = ("the external temperature probe reached the temperature cutoff and the load was "
                   "switched off. Let the battery cool down before testing again.")
        elif self.reason == BELOW_CUTOFF:
            seen = f" ({self.voltage_v:.2f} V)" if self.voltage_v is not None else ""
            why = (f"the estimated voltage during the pulse{seen} is below the {self.cutoff_v:g} V cutoff, so "
                   "the test was stopped. The DL24P's own cutoff reacts to the averaged voltage and misses "
                   "such short dips; a device that switches off at the cutoff voltage would stop.")
        elif self.reason == CUTOFF:
            why = (f"the voltage fell below the {self.cutoff_v:g} V cutoff and the DL24P switched the load "
                   "off. A device that switches off at this voltage would stop too.")
        else:
            seen = f" (read {self.voltage_v:.2f} V)" if self.voltage_v is not None else ""
            why = ("the battery stopped supplying current" + seen + ": most likely its protection board "
                   "switched off because the voltage dipped too low (high internal resistance). Some "
                   "boards only reset when a charger is connected.")
        return (f"Tripped at pulse {self.pulses_done} of {self.pulses_total} ({pulses}): {why}{estimated}\n\n"
                "Measure the resistance with a Quick Health sweep; an aged pack usually needs replacing.")
