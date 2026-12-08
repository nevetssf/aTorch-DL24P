"""Capacity and resistance converted to 25 °C from the external probe's temperature."""

import json
import os

import pytest

from load_test_bench.automation.temp_compensation import (
    battery_temperature, capacity_at_reference, loaded_temperature, resistance_at_reference,
)
from load_test_bench.automation.temp_cutoff import OPEN_PROBE_C


def test_battery_temperature_ignores_a_missing_probe():
    assert battery_temperature([18.0, 18.5, 19.0, OPEN_PROBE_C, None]) == 18.5
    assert battery_temperature([OPEN_PROBE_C] * 10) is None
    assert battery_temperature([20.0, 21.0]) is None  # Too few readings
    assert battery_temperature([0, 0, 0, 0]) is None  # Placeholder of sources without the probe


def test_resistance_doubles_from_25_to_0_degrees():
    assert resistance_at_reference(0.100, 25, "Li-Ion") == pytest.approx(0.100)
    assert resistance_at_reference(0.100, 0, "Li-Ion") == pytest.approx(0.050, rel=0.01)
    assert resistance_at_reference(0.100, 35, "Li-Ion") > 0.100  # Warm battery: higher at 25 °C
    assert resistance_at_reference(0.100, -5, "Li-Ion") is None  # Outside the model's range
    assert resistance_at_reference(0.100, None) is None and resistance_at_reference(None, 20) is None


def test_capacity_only_corrected_below_25_degrees():
    assert capacity_at_reference(2000, 15, "Li-Ion") == pytest.approx(2000 / 0.95)
    assert capacity_at_reference(2000, 30, "Li-Ion") == 2000
    assert capacity_at_reference(2000, 50, "Li-Ion") is None
    assert capacity_at_reference(0, 20) is None


def test_loaded_temperature_from_saved_readings():
    readings = [{"current_a": 0.0, "ext_temp_c": 30.0}] + [{"current_a": 0.5, "ext_temp_c": t} for t in (17, 18, 19)]
    assert loaded_temperature(readings) == 18


def test_battery_history_uses_values_at_25_degrees(tmp_path):
    from load_test_bench.automation.battery_history import load_records
    readings = [{"voltage_v": 3.9, "current_a": 0.5, "ext_temp_c": 15.0}] * 3 + \
               [{"voltage_v": 3.02, "current_a": 0.5, "ext_temp_c": 15.0}]
    data = {"test_panel_type": "battery_capacity", "test_config": {"voltage_cutoff": 3.0},
            "battery_info": {"serial_number": "B001", "nominal_capacity_mah": 2000, "technology": "Li-Ion"},
            "summary": {"start_time": "2026-01-10T10:00:00", "final_capacity_mah": 1900},
            "readings": readings}
    (tmp_path / "a.json").write_text(json.dumps(data))
    record = load_records(tmp_path)[0]
    assert record.compensated and record.capacity_mah == pytest.approx(2000)
    assert record.soh_pct == pytest.approx(100) and "at 25 °C (battery 15 °C)" in record.result


os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
QtCore = pytest.importorskip("PySide6.QtCore")
QtCore.QStandardPaths.setTestModeEnabled(True)


@pytest.fixture
def app():
    from PySide6.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])


def test_capacity_summary_shows_the_value_at_25_degrees(app):
    from load_test_bench.gui.battery_capacity_panel import BatteryCapacityPanel
    panel = BatteryCapacityPanel(None, None)
    panel.battery_info_widget.set_battery_info({"technology": "Li-Ion"})
    panel._update_summary_from_readings(
        [{"timestamp": "2026-01-01T10:00:00", "current_a": 0.5, "ext_temp_c": 15.0, "capacity_mah": 0, "energy_wh": 0}] * 3
        + [{"timestamp": "2026-01-01T12:00:00", "current_a": 0.5, "ext_temp_c": 15.0, "capacity_mah": 1900,
            "energy_wh": 7.0}])
    assert panel.summary_compensated_item.text() == "2.000 Ah"
    assert "15.0 °C" in panel.summary_compensated_item.toolTip()
    for temp in (OPEN_PROBE_C, 0):  # No probe; 0 = Bluetooth and other sources without the probe
        panel._update_summary_from_readings(
            [{"timestamp": "2026-01-01T10:00:00", "capacity_mah": 1900, "energy_wh": 7.0, "current_a": 0.5,
              "ext_temp_c": temp}] * 5)
        assert panel.summary_compensated_item.text() == "--"
        assert "No external probe" in panel.summary_compensated_item.toolTip()
    # A file whose energy cannot be shown still does not keep the previous value
    panel._update_summary_from_readings(
        [{"timestamp": "2026-01-01T10:00:00", "current_a": 0.5, "ext_temp_c": 15.0, "capacity_mah": 1900,
          "energy_wh": None}] * 4)
    assert panel.summary_compensated_item.text() == "2.000 Ah"


def test_load_summary_shows_r_at_25_degrees(app):
    from load_test_bench.gui.battery_load_panel import BatteryLoadPanel
    panel = BatteryLoadPanel()
    panel.update_test_summary(60, "Current", 0.2, 1.0, resistance_ohm=0.100, r_squared=0.999,
                              battery_info={"technology": "Li-Ion", "rated_voltage": 3.7}, completed=True,
                              battery_temp_c=0.0)
    assert panel.summary_compensated_item.text() == "0.050 Ω"
    panel.update_test_summary(60, "Current", 0.2, 1.0, resistance_ohm=0.100, r_squared=0.999,
                              battery_info={"technology": "Li-Ion", "rated_voltage": 3.7}, completed=True)
    assert panel.summary_compensated_item.text() == "--"
    # Unreliable fit: not converted (like the rating and Battery History)
    panel.update_test_summary(60, "Current", 0.2, 1.0, resistance_ohm=0.100, r_squared=0.8,
                              battery_info={"technology": "Li-Ion", "rated_voltage": 3.7}, completed=True,
                              battery_temp_c=20.0)
    assert panel.summary_compensated_item.text() == "--"
    assert "No reliable current-sweep resistance" in panel.summary_compensated_item.toolTip()


def test_warm_test_is_not_marked_as_converted(tmp_path):
    from load_test_bench.automation.battery_history import load_records
    readings = [{"voltage_v": 3.02, "current_a": 0.5, "ext_temp_c": 30.0}] * 4
    data = {"test_panel_type": "battery_capacity", "test_config": {"voltage_cutoff": 3.0},
            "battery_info": {"serial_number": "B001", "nominal_capacity_mah": 2000, "technology": "Li-Ion"},
            "summary": {"start_time": "2026-01-10T10:00:00", "final_capacity_mah": 1900}, "readings": readings}
    (tmp_path / "a.json").write_text(json.dumps(data))
    record = load_records(tmp_path)[0]
    assert not record.compensated and "at 25 °C" not in record.result and record.capacity_mah == 1900
