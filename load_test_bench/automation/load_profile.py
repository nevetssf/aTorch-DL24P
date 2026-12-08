"""Load profile: a device's current consumption replayed until the cutoff (runtime with that device).

A profile is a CSV file of segments, one per line: duration in seconds, current in A
(e.g. "2, 3.5" = 3.5 A for 2 s). Lines starting with # and a header line are ignored.
The profile repeats until the DL24P's cutoff (or the time limit); the result is the
runtime and capacity with that consumption.

The DL24P is read about once per second and the current is switched on those
readings, so segments shorter than about 2 s are approximate; the readings are
averaged, so only the coarse shape of a consumption can be replayed.
"""

import math
from typing import List, Optional, Tuple

MIN_SEGMENT_S = 1.0
MAX_SEGMENTS = 1000
# The first segment must draw a current the DL24P regulates: the profile starts when current flows
MIN_FIRST_CURRENT_A = 0.03

Segment = Tuple[float, float]  # (duration s, current A)


def parse_profile(text: str) -> List[Segment]:
    """Segments of a profile; ValueError with the line number for anything invalid."""
    segments = []
    header_seen = False
    for number, raw in enumerate((text or "").splitlines(), start=1):
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        parts = [p.strip() for p in line.replace(";", ",").replace("\t", ",").split(",") if p.strip()]
        if len(parts) != 2:
            raise ValueError(f"Line {number}: expected 'duration_s, current_a'")
        try:
            duration, current = float(parts[0]), float(parts[1])
        except ValueError:
            if not segments and not header_seen:
                header_seen = True  # A header line (e.g. "duration_s, current_a") before the data
                continue
            raise ValueError(f"Line {number}: not numbers: {line}")
        if not (math.isfinite(duration) and math.isfinite(current)):
            raise ValueError(f"Line {number}: not numbers: {line}")
        if duration < MIN_SEGMENT_S:
            raise ValueError(f"Line {number}: a segment must last at least {MIN_SEGMENT_S:g} s")
        if current < 0:
            raise ValueError(f"Line {number}: negative current")
        segments.append((duration, current))
        if len(segments) > MAX_SEGMENTS:
            raise ValueError(f"At most {MAX_SEGMENTS} segments")
    if not segments:
        raise ValueError("The profile has no segments")
    if max(c for _, c in segments) <= 0:
        raise ValueError("The profile draws no current")
    if segments[0][1] < MIN_FIRST_CURRENT_A:
        raise ValueError(f"The first segment must draw at least {MIN_FIRST_CURRENT_A:g} A "
                         "(the profile starts when current flows)")
    return segments


def validate(segments) -> List[Segment]:
    """Segments from a session or a saved test, checked like a file; ValueError if invalid."""
    try:
        lines = [f"{float(d)!r}, {float(c)!r}" for d, c in segments or []]
    except (TypeError, ValueError):
        raise ValueError("Invalid profile segments")
    return parse_profile("\n".join(lines))


def describe(segments: List[Segment]) -> str:
    cycle = sum(d for d, _ in segments)
    average = sum(d * c for d, c in segments) / cycle
    return (f"{len(segments)} segments, cycle {cycle:g} s, max {max(c for _, c in segments):g} A, "
            f"average {average:.3g} A")


class ProfileRunner:
    """Which current the profile wants now; fed with the time of each status."""

    def __init__(self, segments: List[Segment]):
        self.segments = list(segments)
        self.cycle_s = sum(d for d, _ in self.segments)
        self._started: Optional[float] = None
        self._position = (0, -1)  # (loop, segment) last applied
        self.loops = 0  # Completed repetitions

    @property
    def started(self) -> bool:
        return self._started is not None

    @property
    def first_current(self) -> float:
        return self.segments[0][1]

    def update(self, now: float) -> Optional[float]:
        """The current to set now if it changed, else None. The profile starts at the first call."""
        if self._started is None:
            self._started = now
            self._position = (0, 0)
            return None  # The test starts at the first segment's current
        elapsed = now - self._started
        self.loops = int(elapsed // self.cycle_s)
        offset = elapsed - self.loops * self.cycle_s
        index = 0
        for index, (duration, _) in enumerate(self.segments):
            if offset < duration:
                break
            offset -= duration
        # Loop and segment: readings a whole cycle apart still re-apply the current
        position = (self.loops, index)
        if position == self._position:
            return None
        self._position = position
        return self.segments[index][1]
