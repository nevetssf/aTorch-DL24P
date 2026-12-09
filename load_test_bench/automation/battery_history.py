"""History of one battery across saved tests: capacity, state of health and resistance over time.

A battery is identified by the Serial Number field of Battery Info (e.g. a label
"B001" on the pack). Tests without it cannot be assigned to a battery.

State of health (SoH) = capacity measured to the cutoff / nominal capacity. It
assumes the battery was fully charged at the start; a capacity test that did not
reach the cutoff (stopped, time limit) gives no capacity. With the external probe
on the battery, capacity and resistance are converted to 25 °C (temp_compensation),
so tests at different room temperatures are comparable.
"""

import json
import math
import threading
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple

from .pulse_test import PulseEstimate, PulseResult
from .resistance_rating import MIN_CURRENT_LEVELS, current_levels, rate_resistance, step_resistances
from .temp_compensation import capacity_at_reference, loaded_temperature, resistance_at_reference

# Below this SoH a battery is usually considered worn out (common end-of-life criterion)
END_OF_LIFE_SOH = 80.0
# The DL24P switches off once the averaged voltage is below the cutoff: the last loaded
# reading of a test that reached the cutoff lies within this fraction above it
CUTOFF_REACHED_FRACTION = 0.03
# A loaded reading draws at least this current
LOADED_CURRENT_A = 0.01
# Sweeps rated like the Battery Load summary only with a reliable fit
MIN_R_SQUARED = 0.98
# A sweep counts as complete when its highest current came near the configured maximum (as in the summary)
REACHED_MAX_FRACTION = 0.9
# Repeatability of a 2-wire resistance between connections of the same battery (leads, contacts,
# state of charge): seen as 5-25 mΩ between repeated sweeps. Smaller changes are not a change of the battery.
REPEATABILITY_OHM = 0.010
# 95 % interval of the fitted slope (normal approximation)
CONFIDENCE_Z = 1.96
# Points of a discharge curve kept for plotting (long tests have tens of thousands of readings)
MAX_CURVE_POINTS = 600


@dataclass
class TestRecord:
    path: str
    date: datetime
    test_type: str  # test_panel_type
    serial: str
    name: str
    nominal_mah: Optional[float] = None
    capacity_mah: Optional[float] = None  # Capacity test that reached the cutoff
    soh_pct: Optional[float] = None
    resistance_ohm: Optional[float] = None  # Reliable current sweep
    rating: Optional[str] = None  # Resistance rating label (OK / Warning / Bad ...)
    resistance_ci_ohm: Optional[float] = None  # 95 % interval (half width) of the fitted resistance
    fit_points: int = 0  # Loaded readings in the fit
    current_span_a: Optional[float] = None  # Highest - lowest current of the sweep
    r_squared: Optional[float] = None
    temp_c: Optional[float] = None  # Battery temperature (external probe) while loaded
    compensated: bool = False  # capacity/resistance converted to 25 °C
    test_current_a: Optional[float] = None  # Discharge current of a CC capacity test
    profile: bool = False  # Capacity test with a load profile (ends at the profile's peaks)
    result: str = ""  # Short text for the table

    @property
    def resistance_mohm(self) -> Optional[float]:
        return None if self.resistance_ohm is None else self.resistance_ohm * 1000

    @property
    def resistance_ci_mohm(self) -> Optional[float]:
        return None if self.resistance_ci_ohm is None else self.resistance_ci_ohm * 1000

    def resistance_tip(self) -> str:
        """Tooltip of a resistance point: how reliable it is."""
        lines = [f"{self.date:%Y-%m-%d %H:%M}  {self.name}".strip(), f"{self.resistance_mohm:.0f} mΩ"
                 + (f" ± {self.resistance_ci_mohm:.1f} mΩ (95 % of the fit)" if self.resistance_ci_ohm else "")]
        if self.r_squared is not None:
            lines.append(f"R² {self.r_squared:.4f}, {self.fit_points} readings"
                         + (f", current range {self.current_span_a:.2f} A" if self.current_span_a else ""))
        lines.append(f"Reconnecting the battery changes the result by about ±{REPEATABILITY_OHM * 1000:.0f} mΩ")
        return "\n".join(lines)


def fit_uncertainty(pairs) -> tuple:
    """(95 % half width of the slope in Ω, points, current span) of V = V0 - R*I over loaded readings."""
    points = [(i, v) for i, v in pairs if i is not None and v is not None and i > LOADED_CURRENT_A]
    n = len(points)
    if n < 3:
        return None, n, None
    mean_i = sum(i for i, _ in points) / n
    mean_v = sum(v for _, v in points) / n
    sxx = sum((i - mean_i) ** 2 for i, _ in points)
    if sxx <= 0:
        return None, n, 0.0
    slope = sum((i - mean_i) * (v - mean_v) for i, v in points) / sxx
    ss_res = sum((v - (mean_v + slope * (i - mean_i))) ** 2 for i, v in points)
    se = math.sqrt(ss_res / (n - 2) / sxx)
    span = max(i for i, _ in points) - min(i for i, _ in points)
    return CONFIDENCE_Z * se, n, span


def soh_percent(capacity_mah: Optional[float], nominal_mah: Optional[float]) -> Optional[float]:
    if not capacity_mah or not nominal_mah or nominal_mah <= 0:
        return None
    return 100.0 * capacity_mah / nominal_mah


def _number(value) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


def reached_cutoff(readings: list, cutoff_v: Optional[float]) -> bool:
    """True if the last loaded reading is at (or just above) the voltage cutoff.

    With a long logging interval the voltage falls a lot between the last two logged
    readings at the end of a discharge: the next reading is extrapolated from them.
    """
    cutoff_v = _number(cutoff_v)
    if not cutoff_v or cutoff_v <= 0:
        return False
    loaded = [_number(r.get("voltage_v")) for r in readings if isinstance(r, dict)
              and (_number(r.get("current_a")) or 0) > LOADED_CURRENT_A and _number(r.get("voltage_v"))]
    if not loaded:
        return False
    limit = cutoff_v * (1 + CUTOFF_REACHED_FRACTION)
    if loaded[-1] <= limit:
        return True
    falling = loaded[-2] - loaded[-1] if len(loaded) >= 2 else 0
    return falling > 0 and loaded[-1] - falling <= limit


def _date(data: dict, path: Path) -> datetime:
    summary = data.get("summary") or {}
    for key in ("start_time", "end_time"):
        try:
            return datetime.fromisoformat(summary[key])
        except (KeyError, TypeError, ValueError):
            pass
    return datetime.fromtimestamp(path.stat().st_mtime)


def _dict(value) -> dict:
    return value if isinstance(value, dict) else {}


def record_from_data(data: dict, path: Path) -> Optional[TestRecord]:
    """One saved test as a record, or None if it has no serial number."""
    info = _dict(data.get("battery_info"))
    serial = str(info.get("serial_number") or "").strip()
    if not serial:
        return None
    test_type = str(data.get("test_panel_type") or "battery_capacity")
    summary = _dict(data.get("summary"))
    config = _dict(data.get("test_config"))
    readings = data.get("readings") if isinstance(data.get("readings"), list) else []
    nominal = _number(info.get("nominal_capacity_mah"))
    record = TestRecord(str(path), _date(data, path), test_type, serial, str(info.get("name") or ""), nominal)
    record.temp_c = loaded_temperature(readings)
    technology = str(info.get("technology") or "")
    if config.get("discharge_type", "Current") == "Current" and not config.get("profile"):
        record.test_current_a = _number(config.get("value"))
    if test_type == "battery_capacity" and config.get("profile"):
        # Runtime with a device's consumption: it ends at the profile's peaks, not a state of health
        record.profile = True
        capacity = _number(summary.get("final_capacity_mah"))
        record.result = (f"load profile: {capacity:.0f} mAh" if capacity else "load profile")
    elif test_type == "battery_capacity":
        capacity = _number(summary.get("final_capacity_mah"))
        if capacity and reached_cutoff(readings, config.get("voltage_cutoff")):
            compensated = capacity_at_reference(capacity, record.temp_c, technology)
            record.compensated = compensated is not None and compensated != capacity  # Not above 25 °C
            record.capacity_mah = compensated if compensated is not None else capacity
            record.soh_pct = soh_percent(record.capacity_mah, nominal)
            at_25 = f", {record.capacity_mah:.0f} mAh at 25 °C (battery {record.temp_c:.0f} °C)" if record.compensated else ""
            record.result = (f"{capacity:.0f} mAh{at_25}"
                             + (f", SoH {record.soh_pct:.0f} %" if record.soh_pct else ""))
        else:
            record.result = "did not reach the cutoff" if capacity else "no capacity"
    elif test_type == "battery_load":
        if config.get("load_type") == "Pulse":
            pulse = PulseResult.from_dict(summary.get("pulse_result"))
            if pulse is None:
                record.result = "pulse test: no result"
            else:
                estimate = PulseEstimate.from_dict(_dict(summary.get("pulse_result")).get("estimate"))
                record.result = f"pulse test: {pulse.label(estimate)}"
        else:
            resistance = _number(summary.get("battery_resistance_ohm"))
            r_squared = _number(summary.get("resistance_r_squared"))
            pairs = [(_number(r.get("current_a")), _number(r.get("voltage_v")))
                     for r in readings if isinstance(r, dict)]
            currents = [i for i, _ in pairs if i is not None]
            levels = current_levels(currents)
            max_set = _number(config.get("max"))
            # Same conditions as the Battery Load summary: all steps, highest current reached, 3+ levels
            reached_max = not max_set or (bool(currents) and max(currents) >= REACHED_MAX_FRACTION * max_set)
            reliable = (resistance is not None and resistance > 0 and r_squared is not None
                        and r_squared >= MIN_R_SQUARED and summary.get("completed") is not False
                        and reached_max and levels >= MIN_CURRENT_LEVELS
                        and config.get("load_type", "Current") == "Current")
            if reliable:
                compensated = resistance_at_reference(resistance, record.temp_c, technology)
                record.compensated = compensated is not None
                record.resistance_ohm = compensated if compensated is not None else resistance
                record.r_squared = r_squared
                record.resistance_ci_ohm, record.fit_points, record.current_span_a = fit_uncertainty(pairs)
                if record.compensated and record.resistance_ci_ohm is not None:
                    # The interval scales with the conversion to 25 °C
                    record.resistance_ci_ohm *= compensated / resistance
                voltages = [v for _, v in pairs if v is not None]
                rating = rate_resistance(resistance, r_squared, str(info.get("technology") or ""),
                                         _number(info.get("rated_voltage")) or 0,
                                         max_voltage_v=max(voltages) if voltages else None,
                                         nominal_capacity_mah=nominal, levels=levels,
                                         protected=bool(info.get("protected")),
                                         steps=step_resistances(pairs))
                record.rating = getattr(rating, "label", None)
                ci = f" ± {record.resistance_ci_ohm * 1000:.0f}" if record.resistance_ci_ohm else ""
                record.result = (f"{resistance * 1000:.0f}{ci} mΩ" + (f" ({record.rating})" if record.rating else "")
                                 + (f", {compensated * 1000:.0f} mΩ at 25 °C (battery {record.temp_c:.0f} °C)"
                                    if record.compensated else ""))
            else:
                record.result = "no reliable resistance"
    else:
        record.result = test_type.replace("_", " ")
    return record


# Records of files already read, by path: (modification time, size, record or None).
# Saved tests can be large (all readings): each is parsed only once per change.
_cache: Dict[str, tuple] = {}
_cache_lock = threading.Lock()


def _read_record(path: Path) -> Optional[TestRecord]:
    try:
        with open(path) as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    try:
        return record_from_data(data, path)
    except (AttributeError, TypeError, ValueError, KeyError) as e:
        print(f"Battery History: skipping {path.name}: {e}")
        return None


def load_records(directory: Path) -> List[TestRecord]:
    """Records of all saved tests with a serial number (may take a while: call it off the GUI thread)."""
    records = []
    for path in sorted(Path(directory).glob("*.json")):
        try:
            stat = path.stat()
        except OSError:
            continue
        key = (stat.st_mtime_ns, stat.st_size)
        with _cache_lock:
            cached = _cache.get(str(path))
        if cached is not None and cached[:2] == key:
            record = cached[2]
        else:
            record = _read_record(path)
            with _cache_lock:
                _cache[str(path)] = (*key, record)
        if record is not None:
            records.append(record)
    return records


def group_by_battery(records: Iterable[TestRecord]) -> Dict[str, List[TestRecord]]:
    """Records per serial number, oldest first."""
    groups: Dict[str, List[TestRecord]] = {}
    for record in records:
        groups.setdefault(record.serial, []).append(record)
    for items in groups.values():
        items.sort(key=lambda r: r.date)
    return dict(sorted(groups.items()))


@dataclass
class BatterySummary:
    serial: str
    names: List[str]  # All names used with this serial (several = maybe a typo in the serial)
    tests: int
    latest_soh_pct: Optional[float]
    latest_resistance_mohm: Optional[float]
    first_resistance_mohm: Optional[float]
    latest_ci_mohm: Optional[float] = None
    first_ci_mohm: Optional[float] = None

    @property
    def resistance_change_pct(self) -> Optional[float]:
        if not self.first_resistance_mohm or self.latest_resistance_mohm is None:
            return None
        return 100.0 * (self.latest_resistance_mohm / self.first_resistance_mohm - 1)

    @property
    def resistance_change_significant(self) -> bool:
        """The change is larger than the fits' uncertainty and the repeatability of reconnecting."""
        if self.first_resistance_mohm is None or self.latest_resistance_mohm is None:
            return False
        limit = max(REPEATABILITY_OHM * 1000, (self.first_ci_mohm or 0) + (self.latest_ci_mohm or 0))
        return abs(self.latest_resistance_mohm - self.first_resistance_mohm) > limit

    @property
    def worn_out(self) -> bool:
        return self.latest_soh_pct is not None and self.latest_soh_pct < END_OF_LIFE_SOH

    def text(self) -> str:
        parts = []
        if self.latest_soh_pct is not None:
            parts.append(f"State of health {self.latest_soh_pct:.0f} %"
                         + (f" (below {END_OF_LIFE_SOH:.0f} %: worn out, consider replacing)" if self.worn_out else ""))
        else:
            parts.append("No capacity test to the cutoff yet (state of health unknown)")
        if self.latest_resistance_mohm is not None:
            change = self.resistance_change_pct
            note = ""
            if change is not None and self.first_resistance_mohm != self.latest_resistance_mohm:
                note = (f" ({change:+.0f} % since the first sweep)" if self.resistance_change_significant
                        else " (no significant change since the first sweep)")
            parts.append(f"resistance {self.latest_resistance_mohm:.0f} mΩ{note}")
        if len(self.names) > 1:
            parts.append(f"several names use this serial number: {', '.join(self.names)}")
        return "; ".join(parts) + "."


def summarize(serial: str, records: List[TestRecord]) -> BatterySummary:
    names = []
    for r in records:
        if r.name and r.name not in names:
            names.append(r.name)
    socs = [r.soh_pct for r in records if r.soh_pct is not None]
    resistances = [r for r in records if r.resistance_mohm is not None]
    return BatterySummary(serial, names, len(records), socs[-1] if socs else None,
                          resistances[-1].resistance_mohm if resistances else None,
                          resistances[0].resistance_mohm if resistances else None,
                          resistances[-1].resistance_ci_mohm if resistances else None,
                          resistances[0].resistance_ci_mohm if resistances else None)


def discharge_curve(path, max_points: int = MAX_CURVE_POINTS) -> List[Tuple[float, float]]:
    """(capacity mAh, voltage V) of a capacity test's loaded readings, thinned to about max_points
    (the last point, at the cutoff, is always kept). Empty for an unreadable file."""
    try:
        with open(path) as f:
            data = json.load(f)
    except (OSError, ValueError):
        return []
    readings = data.get("readings") if isinstance(data, dict) else None
    if not isinstance(readings, list):
        return []
    points = []
    for r in readings:
        if not isinstance(r, dict) or (_number(r.get("current_a")) or 0) <= LOADED_CURRENT_A:
            continue
        capacity, voltage = _number(r.get("capacity_mah")), _number(r.get("voltage_v"))
        if capacity is not None and voltage is not None:
            points.append((capacity, voltage))
    if len(points) > max_points > 1:
        step = len(points) / (max_points - 1)
        points = [points[int(i * step)] for i in range(max_points - 1)] + [points[-1]]
    return points
