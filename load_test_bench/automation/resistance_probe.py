"""Predict whether a load sweep can reach its highest current before the cutoff."""

import math
from dataclasses import dataclass
from typing import Optional

# Keep this much above the cutoff, as the voltage keeps sagging during a step
CUTOFF_MARGIN_V = 0.05
# Below this current the measurement is too small to estimate a resistance
MIN_PROBE_CURRENT_A = 0.015
# Below this voltage drop, 1-2 mV of noise or a slightly stale open-circuit
# reading would distort the estimate too much to stop a test on it
MIN_PROBE_DROP_V = 0.010


@dataclass(frozen=True)
class SweepPrediction:
    resistance_ohm: float  # Battery plus leads, from the probe
    voltage_at_max_v: float  # Predicted voltage at the highest current
    max_current_a: float  # Highest current that stays above the cutoff (with margin)
    reaches_max: bool
    message: str


def predict_sweep_voltage(
    ocv_v: float,
    probe_v: float,
    probe_a: float,
    max_a: float,
    cutoff_v: float,
) -> Optional[SweepPrediction]:
    """Estimate R = (OCV - V) / I from a low-current probe and predict V at max_a.

    Returns None when the probe is not usable (no current, or a voltage drop
    too small to estimate the resistance reliably).
    """
    if not all(math.isfinite(x) for x in (ocv_v, probe_v, probe_a, max_a, cutoff_v)):
        return None
    if probe_a < MIN_PROBE_CURRENT_A or ocv_v - probe_v < MIN_PROBE_DROP_V or max_a <= probe_a:
        return None
    resistance = (ocv_v - probe_v) / probe_a
    voltage_at_max = ocv_v - resistance * max_a
    max_current = max(0.0, (ocv_v - cutoff_v - CUTOFF_MARGIN_V) / resistance)
    reaches = voltage_at_max >= cutoff_v + CUTOFF_MARGIN_V
    message = (
        f"Resistance of battery and leads: {resistance * 1000:.0f} mΩ "
        f"(open circuit {ocv_v:.3f} V, {probe_v:.3f} V at {probe_a:.3f} A).\n\n"
        f"At {max_a:.2f} A the voltage would drop to about {voltage_at_max:.2f} V, "
        f"below the cutoff of {cutoff_v:.2f} V, so the test cannot be completed and was "
        "stopped before the higher steps.\n\n"
        f"Highest current that stays above the cutoff: about {max_current:.2f} A. "
        "Use a lower-current preset, or shorter/thicker leads and a better holder: "
        "at high current most of the drop is often in the wiring, which also heats up."
    )
    return SweepPrediction(resistance, voltage_at_max, max_current, reaches, message)
