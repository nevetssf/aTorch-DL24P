"""Load profile: a device's consumption replayed until the cutoff."""

import json
import os

import pytest

from load_test_bench.automation.load_profile import ProfileRunner, describe, parse_profile


def test_parse_profile():
    text = "duration_s, current_a\n# RC car: punch, then drive\n2, 3.5\n8; 1.0\n\n5\t0\n"
    assert parse_profile(text) == [(2.0, 3.5), (8.0, 1.0), (5.0, 0.0)]
    assert describe(parse_profile(text)) == "3 segments, cycle 15 s, max 3.5 A, average 1 A"
    for bad, why in (("", "no segments"), ("2, 3.5\nx, 1", "Line 2"), ("0.5, 1", "at least"),
                     ("2, -1", "negative"), ("2, 0", "no current"), ("2, 1, 3", "Line 1"),
                     ("5, 0\n5, 1", "first segment")):
        with pytest.raises(ValueError, match=why):
            parse_profile(bad)


def test_runner_follows_the_segments_and_repeats():
    runner = ProfileRunner([(2, 3.5), (5, 1.0)])
    changes = [(t, runner.update(t)) for t in range(16)]
    assert [(t, c) for t, c in changes if c is not None] == [(2, 1.0), (7, 3.5), (9, 1.0), (14, 3.5)]
    assert runner.loops == 2 and runner.first_current == 3.5


os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
QtCore = pytest.importorskip("PySide6.QtCore")
QtCore.QStandardPaths.setTestModeEnabled(True)


@pytest.fixture
def window(monkeypatch, tmp_path):
    from PySide6.QtWidgets import QApplication, QMessageBox
    QApplication.instance() or QApplication([])
    from load_test_bench import config
    monkeypatch.setattr(config, "_data_dir", tmp_path)
    (tmp_path / "test_data").mkdir()
    shown = []
    for name in ("warning", "critical", "information"):
        monkeypatch.setattr(QMessageBox, name, staticmethod(lambda *a, **k: shown.append(a[2])))
    from load_test_bench.gui.main_window import MainWindow
    w = MainWindow()
    w.shown = shown
    yield w
    w._profile = None


class FakeDevice:
    is_connected = True

    def __init__(self, accept=True):
        self.currents = []
        self.accept = accept
        self.off = False

    def set_current(self, a):
        self.currents.append(a)
        return self.accept

    def turn_off(self):
        self.off = True
        return True


def test_main_window_sets_each_segment(window, monkeypatch):
    import time
    clock = [100.0]
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    window.device = FakeDevice()
    window._profile = ProfileRunner([(2, 3.5), (5, 1.0)])
    window._profile_loops = 0
    for _ in range(10):
        window._step_profile()
        clock[0] += 1
    assert window.device.currents == [1.0, 3.5, 1.0] and window._profile_loops == 1
    assert window.control_panel.current_spin.value() == 1.0


def test_refused_segment_ends_the_test(window, monkeypatch):
    import time
    clock = [100.0]
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    window.device = FakeDevice(accept=False)
    window._profile = ProfileRunner([(2, 3.5), (5, 1.0)])
    for _ in range(4):
        if window._profile is None:
            break
        window._step_profile()
        clock[0] += 1
    assert window._profile is None and window.device.off


def test_panel_profile_type(window, tmp_path, monkeypatch):
    panel = window.battery_capacity_panel
    csv = tmp_path / "car.csv"
    csv.write_text("2, 3.5\n8, 1.0\n")
    from PySide6.QtWidgets import QFileDialog
    monkeypatch.setattr(QFileDialog, "getOpenFileName", staticmethod(lambda *a, **k: (str(csv), "")))
    panel.type_combo.setCurrentIndex(2)
    assert panel.profile_config() is None  # No file yet
    panel._browse_profile()
    assert panel.profile_config() == {"file": "car.csv", "segments": [[2.0, 3.5], [8.0, 1.0]]}
    assert "max 3.5 A" in panel.profile_edit.toolTip()
    assert panel.get_test_config()["discharge_type"] == "Profile"
    # Rate steps and the resistance check are CC only
    panel.rate_group.setChecked(True)
    panel.hppc_group.setChecked(True)
    assert panel.rate_config() is None and panel.hppc_config() is None
    # A broken file is refused and the previous profile stays
    csv.write_text("x")
    panel._browse_profile()
    assert "Cannot use this profile" in window.shown[-1] and len(panel.profile_segments) == 2


def test_saved_profile_test(window):
    panel = window.battery_capacity_panel
    panel.type_combo.setCurrentIndex(2)
    panel.set_profile([(2, 3.5), (8, 1.0)], "/x/car.csv")
    window._profile_config_used = panel.profile_config()  # What the test ran with
    window._profile_loops = 7
    panel.set_profile([(5, 0.5)], "/x/other.csv")  # Chosen after the test: not saved with it
    data = json.loads(open(window._save_test_json("p.json")).read())
    assert data["test_config"]["profile"]["segments"] == [[2.0, 3.5], [8.0, 1.0]]
    assert data["summary"]["profile_loops"] == 7
    assert data["test_config"]["value"] == 0.5  # Setpoint of a profile: its highest current


def test_example_profiles_are_valid():
    from pathlib import Path
    files = list((Path(__file__).parent.parent / "resources" / "load_profiles").glob("*.csv"))
    assert files
    for f in files:
        assert parse_profile(f.read_text())


def test_runner_reapplies_after_a_whole_cycle():
    runner = ProfileRunner([(1, 2.0), (1, 0.2)])
    assert runner.update(0) is None
    # Readings 2 s apart land in the first segment of each loop: the current is set every time
    assert [runner.update(t) for t in (2, 4, 6)] == [2.0, 2.0, 2.0]


def test_validate_segments_from_a_session():
    from load_test_bench.automation.load_profile import validate
    assert validate([[2, 3.5], [8, 1]]) == [(2.0, 3.5), (8.0, 1.0)]
    for bad in ([[0, 1.0]], [["x", 1]], [[2, 0]], None):
        with pytest.raises(ValueError):
            validate(bad)


def test_zero_current_segment_keeps_the_profile_running(window, monkeypatch):
    import time
    clock = [100.0]
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    window.device = FakeDevice()
    window._profile = ProfileRunner([(2, 0.5), (3, 0.0)])
    window._test_logging = True
    current = 0.5
    for _ in range(8):
        from load_test_bench.protocol.atorch_protocol import DeviceStatus
        window._do_update_ui_status(DeviceStatus(
            voltage_v=3.8, current_a=current, power_w=0.0, energy_wh=0.0, capacity_mah=0.0, mosfet_temp_c=25,
            mosfet_temp_f=77, ext_temp_c=0, ext_temp_f=32, hours=0, minutes=0, seconds=0, load_on=True,
            ureg=False, overcurrent=False, overvoltage=False, overtemperature=False, fan_speed_rpm=0))
        if window.device.currents:
            current = window.device.currents[-1]
        clock[0] += 1
    assert window.device.currents[:2] == [0.0, 0.5]  # Back to the loaded segment after the 0 A one
    window._test_logging = False


def test_history_does_not_count_a_profile_as_capacity(tmp_path):
    from load_test_bench.automation.battery_history import load_records
    data = {"test_panel_type": "battery_capacity",
            "test_config": {"voltage_cutoff": 3.0, "profile": {"file": "car.csv", "segments": [[2, 3.5]]}},
            "battery_info": {"serial_number": "B1", "nominal_capacity_mah": 2500},
            "summary": {"start_time": "2026-01-10T10:00:00", "final_capacity_mah": 1500},
            "readings": [{"voltage_v": 3.01, "current_a": 3.5}]}
    (tmp_path / "a.json").write_text(json.dumps(data))
    record = load_records(tmp_path)[0]
    assert record.soh_pct is None and record.capacity_mah is None and "load profile" in record.result
