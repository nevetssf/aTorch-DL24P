"""Capacity at several discharge currents in one test (rate capability).

The test discharges at its current until the DL24P's cutoff, rests (the voltage
recovers), then continues at the next, lower current until the cutoff again, and
so on. The capacity reached at the end of each step is what the battery delivers
at that current; the last (lowest) step gives about the full capacity. A pack that
gives much less at a high current has a high internal resistance (aged, or not
made for that current).
"""

import math
import re
from dataclasses import asdict, dataclass
from typing import List, Optional

DEFAULT_REST_S = 60
MIN_REST_S = 10
MAX_REST_S = 1800
MAX_STEPS = 5


def parse_currents(text: str) -> List[float]:
    """"0.5, 0.2" -> [0.5, 0.2]; ValueError for anything else."""
    parts = [p for p in re.split(r"[,;\s]+", re.sub(r"[aA]", " ", text or "").strip()) if p]
    if not parts:
        raise ValueError("Enter at least one current, e.g. 0.5, 0.2")
    values = []
    for part in parts:
        try:
            value = float(part)
        except ValueError:
            raise ValueError(f"Not a current: {part}")
        if not math.isfinite(value) or value <= 0:
            raise ValueError(f"Not a current: {part}")
        values.append(value)
    if len(values) > MAX_STEPS:
        raise ValueError(f"At most {MAX_STEPS} further currents")
    return values


def check_descending(first_a: float, currents: List[float]) -> Optional[str]:
    """Each step must use a lower current than the one before (else it ends at once). None = fine."""
    previous = first_a
    for value in currents:
        if value >= previous:
            return (f"Each further current must be lower than the one before ({value:g} A after {previous:g} A): "
                    "a step continues where the previous one reached the cutoff.")
        previous = value
    return None


@dataclass(frozen=True)
class RateStep:
    current_a: float
    step_mah: float  # Capacity drawn during this step
    cumulative_mah: float  # Capacity delivered at this current (all steps so far)
    percent_of_total: Optional[float]  # cumulative / capacity at the lowest current

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data) -> Optional["RateStep"]:
        if not isinstance(data, dict):
            return None
        try:
            pct = data.get("percent_of_total")
            return cls(float(data["current_a"]), float(data["step_mah"]), float(data["cumulative_mah"]),
                       None if pct is None else float(pct))
        except (KeyError, TypeError, ValueError):
            return None


class RatePlan:
    """Steps of a running test: the current of each and the capacity counter at each change."""

    def __init__(self, first_a: float, next_currents: List[float], rest_s: int):
        self.currents = [first_a] + list(next_currents)
        self.rest_s = rest_s
        self.ends_mah: List[float] = []  # Capacity counter at the end of each finished step
        self.failed = False  # A step could not be started: the test ends at the next load-off

    @property
    def step(self) -> int:
        return len(self.ends_mah)

    @property
    def has_next(self) -> bool:
        return not self.failed and self.step + 1 < len(self.currents)

    @property
    def next_current(self) -> float:
        """Current of the step after the running one."""
        return self.currents[self.step + 1]

    @property
    def current_a(self) -> float:
        """Current of the running step (after finish_step: the step to start next)."""
        return self.currents[min(self.step, len(self.currents) - 1)]

    def finish_step(self, capacity_mah: float) -> None:
        self.ends_mah.append(capacity_mah)

    def results(self, final_capacity_mah: Optional[float] = None) -> List[RateStep]:
        """One entry per finished step (and the running one, given the final capacity)."""
        ends = list(self.ends_mah)
        if final_capacity_mah is not None and len(ends) < len(self.currents):
            if not ends or final_capacity_mah > ends[-1]:
                ends.append(final_capacity_mah)
        # Percentages need the capacity at the lowest current: not for a test that ended before it
        total = ends[-1] if ends and len(ends) == len(self.currents) else None
        steps = []
        previous = 0.0
        for current, end in zip(self.currents, ends):
            pct = 100.0 * end / total if total else None
            steps.append(RateStep(current, end - previous, end, pct))
            previous = end
        return steps
