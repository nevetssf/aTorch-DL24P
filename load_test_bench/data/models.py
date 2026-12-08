"""Data models for test sessions and readings."""

from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional
import json




# Readings further apart than this (and than 3x the typical interval) are a
# logging gap, not load-on time
MAX_READING_GAP_S = 10.0


def active_seconds(readings) -> int:
    """Time the load was on during a test, from the readings' timestamps.

    Sums the intervals between consecutive readings that end with current
    flowing, so pauses (load off) and logging gaps are not counted. The
    device's own runtime counter is not used: it is reset at test start and
    the first readings may still carry the old value. Accepts Reading objects
    or reading dicts.
    """
    def get(r, key):
        return r.get(key) if isinstance(r, dict) else getattr(r, key, None)

    points = []
    for reading in readings:
        ts = get(reading, "timestamp")
        if isinstance(ts, str):
            try:
                ts = datetime.fromisoformat(ts)
            except ValueError:
                continue
        if ts is not None:
            points.append((ts, get(reading, "current_a") or 0))

    intervals = sorted(
        dt for dt in ((b[0] - a[0]).total_seconds() for a, b in zip(points, points[1:])) if dt > 0)
    if not intervals:
        return 0
    # The logging interval is configurable (1-10 s or more), so the gap limit follows it
    max_gap = max(MAX_READING_GAP_S, 3 * intervals[(len(intervals) - 1) // 2])  # lower median

    total = 0.0
    for (t0, _), (t1, current) in zip(points, points[1:]):
        dt = (t1 - t0).total_seconds()
        if current > 0.001 and 0 < dt <= max_gap:
            total += dt
    return int(round(total))

@dataclass
class Reading:
    """A single data point from the device."""
    timestamp: datetime
    voltage_v: float
    current_a: float
    power_w: float
    energy_wh: float
    capacity_mah: float
    mosfet_temp_c: int
    ext_temp_c: int
    fan_speed_rpm: int = 0
    load_r_ohm: Optional[float] = None
    battery_r_ohm: Optional[float] = None
    runtime_s: int = 0
    id: Optional[int] = None
    session_id: Optional[int] = None
    # Device setpoint information (parameters sent to tester)
    load_mode: Optional[str] = None  # "CC", "CV", "CP", or "CR"
    set_current_a: Optional[float] = None  # Set current in amps (CC mode)
    set_voltage_v: Optional[float] = None  # Set voltage in volts (CV mode)
    set_power_w: Optional[float] = None  # Set power in watts (CP mode)
    set_resistance_ohm: Optional[float] = None  # Set resistance in ohms (CR mode)
    cutoff_voltage_v: Optional[float] = None  # Voltage cutoff for all modes

    def to_dict(self) -> dict:
        """Convert to dictionary."""
        data = {
            "timestamp": self.timestamp.isoformat(),
            "voltage_v": self.voltage_v,
            "current_a": self.current_a,
            "power_w": self.power_w,
            "energy_wh": self.energy_wh,
            "capacity_mah": self.capacity_mah,
            "mosfet_temp_c": self.mosfet_temp_c,
            "ext_temp_c": self.ext_temp_c,
            "fan_speed_rpm": self.fan_speed_rpm,
            "load_r_ohm": self.load_r_ohm,
            "battery_r_ohm": self.battery_r_ohm,
            "runtime_s": self.runtime_s,
            # Load configuration fields (always included, may be null)
            "load_mode": self.load_mode,
            "set_current_a": self.set_current_a,
            "set_voltage_v": self.set_voltage_v,
            "set_power_w": self.set_power_w,
            "set_resistance_ohm": self.set_resistance_ohm,
            "cutoff_voltage_v": self.cutoff_voltage_v,
        }
        return data


@dataclass
class TestSession:
    """A test session containing multiple readings."""
    name: str
    start_time: datetime
    end_time: Optional[datetime] = None
    battery_name: str = ""
    battery_capacity_mah: Optional[float] = None
    notes: str = ""
    test_type: str = "discharge"  # discharge, cycle, timed, stepped
    settings: dict = field(default_factory=dict)
    readings: list[Reading] = field(default_factory=list)
    id: Optional[int] = None

    @property
    def duration_seconds(self) -> int:
        """Get session duration in seconds."""
        if self.end_time:
            return int((self.end_time - self.start_time).total_seconds())
        elif self.readings:
            return self.readings[-1].runtime_s
        return 0

    @property
    def final_capacity_mah(self) -> float:
        """Get final capacity in mAh."""
        if self.readings:
            return self.readings[-1].capacity_mah
        return 0.0

    @property
    def final_energy_wh(self) -> float:
        """Get final energy in Wh."""
        if self.readings:
            return self.readings[-1].energy_wh
        return 0.0

    @property
    def average_voltage(self) -> float:
        """Calculate average voltage during test."""
        if not self.readings:
            return 0.0
        return sum(r.voltage_v for r in self.readings) / len(self.readings)

    @property
    def min_voltage(self) -> float:
        """Get minimum voltage during test."""
        if not self.readings:
            return 0.0
        return min(r.voltage_v for r in self.readings)

    @property
    def max_temperature(self) -> int:
        """Get maximum MOSFET temperature during test."""
        if not self.readings:
            return 0
        return max(r.mosfet_temp_c for r in self.readings)

    def to_dict(self) -> dict:
        """Convert to dictionary."""
        return {
            "name": self.name,
            "start_time": self.start_time.isoformat(),
            "end_time": self.end_time.isoformat() if self.end_time else None,
            "battery_name": self.battery_name,
            "battery_capacity_mah": self.battery_capacity_mah,
            "notes": self.notes,
            "test_type": self.test_type,
            "settings": self.settings,
            "duration_seconds": self.duration_seconds,
            "final_capacity_mah": self.final_capacity_mah,
            "final_energy_wh": self.final_energy_wh,
            "average_voltage": self.average_voltage,
            "readings": [r.to_dict() for r in self.readings],
        }

    def settings_json(self) -> str:
        """Get settings as JSON string."""
        return json.dumps(self.settings)

    @classmethod
    def from_settings_json(cls, json_str: str) -> dict:
        """Parse settings from JSON string."""
        try:
            return json.loads(json_str) if json_str else {}
        except json.JSONDecodeError:
            return {}
