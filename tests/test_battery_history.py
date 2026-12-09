"""Battery History: tests grouped by serial number, state of health and resistance trend."""

import json
import os
from pathlib import Path

import pytest

from load_test_bench.automation.battery_history import (
    group_by_battery, load_records, reached_cutoff, soh_percent, summarize,
)


def reading(v, i):
    return {"voltage_v": v, "current_a": i}


def capacity_test(serial, start, capacity, last_v, cutoff=3.0, name="18650", nominal=2500):
    return {"test_panel_type": "battery_capacity",
            "test_config": {"voltage_cutoff": cutoff},
            "battery_info": {"name": name, "serial_number": serial, "nominal_capacity_mah": nominal,
                             "technology": "Li-Ion", "rated_voltage": 3.7},
            "summary": {"start_time": start, "final_capacity_mah": capacity},
            "readings": [reading(4.1, 0.5), reading(last_v, 0.5), reading(last_v + 0.3, 0.0)]}


def sweep_readings(currents=(0.2, 0.6, 1.0), samples=3):
    return [reading(4.0 - 0.1 * i, i) for i in currents for _ in range(samples)]


def sweep_test(serial, start, resistance, r_squared=0.999, load_type="Current", completed=True, name="18650",
               readings=None):
    return {"test_panel_type": "battery_load",
            "test_config": {"load_type": load_type, "max": 1.0},
            "battery_info": {"name": name, "serial_number": serial, "nominal_capacity_mah": 2500,
                             "technology": "Li-Ion", "rated_voltage": 3.7},
            "summary": {"start_time": start, "battery_resistance_ohm": resistance,
                        "resistance_r_squared": r_squared, "completed": completed},
            "readings": sweep_readings() if readings is None else readings}


@pytest.fixture
def data_dir(tmp_path):
    files = {
        "a.json": capacity_test("B001", "2026-01-10T10:00:00", 2400, 3.02),
        "b.json": capacity_test("B001", "2026-06-10T10:00:00", 1900, 3.05),
        "c.json": capacity_test("B001", "2026-07-10T10:00:00", 800, 3.6),  # Stopped early
        "d.json": sweep_test("B001", "2026-01-11T10:00:00", 0.060),
        "e.json": sweep_test("B001", "2026-06-11T10:00:00", 0.090),
        "f.json": sweep_test("B001", "2026-06-12T10:00:00", 0.300, r_squared=0.7),  # Unreliable fit
        "g.json": sweep_test("B002", "2026-02-01T10:00:00", 0.050, name="Other name"),
        "h.json": sweep_test("B002", "2026-02-02T10:00:00", 0.051),
        "i.json": sweep_test("", "2026-02-02T10:00:00", 0.051),  # No serial: no battery
        # Not rated by the Battery Load summary either: 2 levels, max current not reached
        "j.json": sweep_test("B003", "2026-02-03T10:00:00", 0.05, readings=sweep_readings((0.2, 1.0))),
        "k.json": sweep_test("B003", "2026-02-04T10:00:00", 0.05, readings=sweep_readings((0.2, 0.4, 0.6))),
        # Malformed but valid JSON
        "l.json": {"test_panel_type": None, "battery_info": {"serial_number": "B004"}, "summary": []},
    }
    for name, data in files.items():
        (tmp_path / name).write_text(json.dumps(data))
    (tmp_path / "broken.json").write_text("{")
    return tmp_path


def test_soh_and_cutoff():
    assert soh_percent(2000, 2500) == 80.0
    assert soh_percent(2000, 0) is None and soh_percent(None, 2500) is None
    assert reached_cutoff([reading(3.05, 0.5), reading(3.3, 0.0)], 3.0)  # Rest reading after it ignored
    assert not reached_cutoff([reading(3.5, 0.5)], 3.0)
    assert not reached_cutoff([reading(3.0, 0.5)], None)
    # Long logging interval: the voltage falls fast at the end, the next reading would be below
    assert reached_cutoff([reading(3.35, 1.0), reading(3.2, 1.0), reading(3.6, 0.0)], 3.0)
    assert not reached_cutoff([reading(3.62, 1.0), reading(3.6, 1.0)], 3.0)


def test_pulse_tests_show_the_panel_label(tmp_path):
    data = {"test_panel_type": "battery_load", "test_config": {"load_type": "Pulse"},
            "battery_info": {"serial_number": "B001"},
            "summary": {"start_time": "2026-01-10T10:00:00", "pulse_result": {
                "result": "passed", "pulses_done": 5, "pulses_total": 5, "base_a": 1.0, "pulse_a": 4.0,
                "width_ms": 300, "cutoff_v": 6.0,
                "estimate": {"base_v": 7.0, "pulse_v": 5.8, "margin_v": -0.2, "resistance_ohm": 0.4,
                             "r_squared": 0.9}}}}
    (tmp_path / "p.json").write_text(json.dumps(data))
    assert load_records(tmp_path)[0].result == "pulse test: Below cutoff"


def test_records_grouped_by_serial(data_dir):
    groups = group_by_battery(load_records(data_dir))
    assert list(groups) == ["B001", "B002", "B003", "B004"]
    assert [r.resistance_ohm for r in groups["B003"]] == [None, None]
    assert groups["B004"][0].result  # Malformed file: shown, nothing evaluated
    b001 = groups["B001"]
    assert [r.date.month for r in b001] == [1, 1, 6, 6, 6, 7]  # Oldest first
    capacities = [r.capacity_mah for r in b001 if r.test_type == "battery_capacity"]
    assert capacities == [2400, 1900, None]  # The stopped test gives no capacity
    resistances = [r.resistance_ohm for r in b001 if r.test_type == "battery_load"]
    assert resistances == [0.060, 0.090, None]


def test_summary(data_dir):
    groups = group_by_battery(load_records(data_dir))
    summary = summarize("B001", groups["B001"])
    assert summary.latest_soh_pct == 76.0 and summary.worn_out
    assert summary.latest_resistance_mohm == pytest.approx(90) and summary.resistance_change_pct == pytest.approx(50)
    text = summary.text()
    assert "76 %" in text and "worn out" in text and "+50 %" in text
    other = summarize("B002", groups["B002"])
    assert not other.worn_out and "several names" in other.text() and "unknown" in other.text()


os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
QtCore = pytest.importorskip("PySide6.QtCore")
QtCore.QStandardPaths.setTestModeEnabled(True)


@pytest.fixture
def app():
    from PySide6.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])


def wait_loaded(app, dialog):
    import time
    deadline = time.monotonic() + 5
    while dialog.loading and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.01)
    assert not dialog.loading


def test_dialog_shows_a_battery_and_loads_a_test(app, data_dir):
    from load_test_bench.gui.battery_history_dialog import BatteryHistoryDialog
    dialog = BatteryHistoryDialog(data_dir, "B002")
    wait_loaded(app, dialog)
    assert dialog.current_serial() == "B002" and dialog.table.rowCount() == 2
    dialog.battery_combo.setCurrentIndex(dialog.battery_combo.findData("B001"))
    assert dialog.table.rowCount() == 6 and "worn out" in dialog.summary_label.text()
    selected = []
    dialog.test_selected.connect(lambda path, kind: selected.append((Path(path).name, kind)))
    dialog._on_double_click(0, 0)
    assert selected == [("a.json", "battery_capacity")]


def test_dialog_without_serial_numbers(app, tmp_path):
    from load_test_bench.gui.battery_history_dialog import BatteryHistoryDialog
    dialog = BatteryHistoryDialog(tmp_path)
    wait_loaded(app, dialog)
    assert dialog.current_serial() is None and "Serial Number" in dialog.summary_label.text()


def test_history_tab_asks_for_the_selected_battery(app, data_dir, monkeypatch):
    from load_test_bench.gui.history_panel import HistoryPanel
    panel = HistoryPanel.__new__(HistoryPanel)  # Only the button handler, without a database
    from PySide6.QtWidgets import QTableWidget, QWidget
    QWidget.__init__(panel)
    from PySide6.QtWidgets import QMessageBox, QTableWidgetItem
    from PySide6.QtCore import Qt
    panel.table = QTableWidget(2, 3)
    # The table is sorted differently from _visible_files: the row's own path counts
    panel._visible_files = [{"path": str(data_dir / "i.json")}, {"path": str(data_dir / "g.json")}]
    for row, name in enumerate(("g.json", "i.json")):
        item = QTableWidgetItem(name)
        item.setData(Qt.UserRole, str(data_dir / name))
        panel.table.setItem(row, panel.COL_FILENAME, item)
    asked, shown = [], []
    monkeypatch.setattr(QMessageBox, "information", staticmethod(lambda *a, **k: shown.append(a[2])))
    panel.battery_history_requested.connect(asked.append)
    panel.table.setCurrentCell(0, panel.COL_FILENAME)
    panel._on_battery_history()
    assert asked == ["B002"]
    panel.table.setCurrentCell(1, panel.COL_FILENAME)  # A test without a serial number
    panel._on_battery_history()
    assert asked == ["B002"] and "no Serial Number" in shown[0]


def test_saved_test_is_not_loaded_over_a_running_test(app, monkeypatch, tmp_path):
    from load_test_bench import config
    monkeypatch.setattr(config, "_data_dir", tmp_path)
    from load_test_bench.gui.main_window import MainWindow
    window = MainWindow()
    loaded = []
    window._on_history_json_selected = lambda path, kind: loaded.append(path)
    window._test_logging = True
    window._on_battery_history_test_selected("x.json", "battery_capacity")
    assert loaded == [] and "test is running" in window.statusbar.currentMessage()
    window._test_logging = False
    window._on_battery_history_test_selected("x.json", "battery_capacity")
    assert loaded == ["x.json"]


def test_time_axis_always_shows_the_date(app):
    from datetime import datetime
    from load_test_bench.gui.battery_history_dialog import DateTimeAxis
    axis = DateTimeAxis("bottom")
    start = datetime(2026, 12, 2, 14, 0).timestamp()
    # Two tests 11 minutes apart: date and time
    (step, values), = axis.tickValues(start, start + 3600, 300)
    assert step < 86400 and axis.tickStrings(values, 1, step)[0].startswith("02.12. ")
    # Months apart: whole dates
    (step, values), = axis.tickValues(start, start + 150 * 86400, 300)
    assert step >= 86400 and len(axis.tickStrings(values, 1, step)[0]) == 10


def test_resistance_uncertainty_and_significant_change(tmp_path):
    import random
    from load_test_bench.automation.battery_history import fit_uncertainty

    rng = random.Random(1)
    noisy = [(i, 4.0 - 0.1 * i + rng.gauss(0, 0.002)) for i in (0.2, 0.6, 1.0) for _ in range(10)]
    ci, n, span = fit_uncertainty(noisy)
    assert n == 30 and span == pytest.approx(0.8) and 0 < ci < 0.01
    wide = [(i, 4.0 - 0.1 * i + rng.gauss(0, 0.002)) for i in (0.5, 2.5, 4.5) for _ in range(10)]
    assert fit_uncertainty(wide)[0] < ci  # A larger current range gives a tighter fit
    assert fit_uncertainty([(0.5, 4.0)])[0] is None

    def sweep(name, resistance):
        data = sweep_test("B9", "2026-01-0%sT10:00:00" % name, resistance,
                          readings=[{"voltage_v": 4.0 - resistance * i, "current_a": i}
                                    for i in (0.2, 0.6, 1.0) for _ in range(3)])
        (tmp_path / f"{name}.json").write_text(json.dumps(data))

    sweep("1", 0.142)
    sweep("2", 0.150)  # +8 mΩ: within the repeatability of reconnecting
    records = group_by_battery(load_records(tmp_path))["B9"]
    assert "no significant change" in summarize("B9", records).text()
    assert "Reconnecting" in records[0].resistance_tip()
    sweep("3", 0.180)
    records = group_by_battery(load_records(tmp_path))["B9"]
    assert "+27 % since the first sweep" in summarize("B9", records).text()


def curve_test(serial, start, capacity, profile=False):
    data = capacity_test(serial, start, capacity, 3.02)
    data["test_config"].update({"discharge_type": "Current", "value": 0.5})
    if profile:
        data["test_config"]["profile"] = {"file": "car.csv", "segments": [[2, 3.5]]}
    data["readings"] = ([{"voltage_v": 4.1 - k * 0.00109, "current_a": 0.5, "capacity_mah": k * capacity / 1000}
                         for k in range(1001)] + [{"voltage_v": 3.3, "current_a": 0.0, "capacity_mah": capacity}])
    return data


def test_discharge_curve_is_thinned_and_keeps_the_end(tmp_path):
    from load_test_bench.automation.battery_history import discharge_curve
    path = tmp_path / "a.json"
    path.write_text(json.dumps(curve_test("B1", "2026-01-10T10:00:00", 2400)))
    curve = discharge_curve(path, max_points=100)
    assert len(curve) == 100 and curve[0] == (0.0, 4.1) and curve[-1] == pytest.approx((2400, 3.01))
    assert len(discharge_curve(path)) == 600  # Rest reading (no current) left out
    (tmp_path / "bad.json").write_text("{")
    assert discharge_curve(tmp_path / "bad.json") == [] and discharge_curve(tmp_path / "missing.json") == []


def test_dialog_overlays_the_discharge_curves(app, tmp_path):
    import time
    from load_test_bench.gui.battery_history_dialog import BatteryHistoryDialog
    for name, data in {"a.json": curve_test("B1", "2026-01-10T10:00:00", 2400),
                       "b.json": curve_test("B1", "2026-06-10T10:00:00", 2200),
                       "c.json": curve_test("B1", "2026-07-10T10:00:00", 2000, profile=True),
                       "d.json": curve_test("B2", "2026-07-10T10:00:00", 1000)}.items():
        (tmp_path / name).write_text(json.dumps(data))
    dialog = BatteryHistoryDialog(tmp_path, "B1")
    wait_loaded(app, dialog)
    deadline = time.monotonic() + 5
    while dialog.loading_curves and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.01)
    curves = dialog.curves_plot.getPlotItem().listDataItems()
    # Both capacity tests, oldest first; the load profile is left out
    assert [c.name() for c in curves] == ["2026-01-10, 0.5 A", "2026-06-10, 0.5 A"]
    assert max(curves[0].getData()[0]) == pytest.approx(2400)
    # Another battery replaces the curves
    dialog.battery_combo.setCurrentIndex(dialog.battery_combo.findData("B2"))
    deadline = time.monotonic() + 5
    while dialog.loading_curves and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.01)
    assert [c.name() for c in dialog.curves_plot.getPlotItem().listDataItems()] == ["2026-07-10, 0.5 A"]
