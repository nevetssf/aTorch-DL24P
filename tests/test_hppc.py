"""Resistance check during a capacity test (pulses every few % of the capacity)."""

import os
from types import SimpleNamespace

import pytest

from load_test_bench.automation.hppc import BASE, PULSE, HppcPoint, HppcRunner


class Cell:
    """2000 mAh Li-ion: OCV 4.1 -> 3.3 V, resistance 50 mOhm, rising to 150 mOhm below 20 % SoC."""

    def __init__(self):
        self.discharged = 0.0
        self.current = 0.5

    def soc(self):
        return max(0.0, 1 - self.discharged / 2000)

    def resistance(self):
        soc = self.soc()
        return 0.05 if soc >= 0.2 else 0.05 + (0.2 - soc) * 0.5

    def voltage(self):
        return 3.3 + 0.8 * self.soc() - self.resistance() * self.current

    def tick(self, seconds=1.0):
        self.discharged += self.current * seconds / 3.6


def run(runner, cell, cutoff=3.0, limit_s=20000):
    t = 0.0
    actions = []
    while t < limit_s and cell.voltage() > cutoff:
        cell.tick()
        t += 1
        action = runner.update(t, cell.discharged, cell.current, cell.voltage())
        if action == PULSE:
            cell.current = runner.pulse_a
        elif action == BASE:
            cell.current = runner.base_a
        if action:
            actions.append(action)
    return actions


def test_resistance_by_state_of_charge():
    cell = Cell()
    runner = HppcRunner(2000, 10, 0.5, 2.0, 10, cutoff_v=3.0)
    actions = run(runner, cell)
    assert actions.count(PULSE) == actions.count(BASE) == len(runner.points)
    socs = [p.soc_pct for p in runner.points]
    assert socs[0] > 99 and all(a > b for a, b in zip(socs, socs[1:]))
    assert len(runner.points) >= 8
    # 50 mOhm while full; higher near the end (aged-cell signature)
    assert runner.points[0].resistance_ohm == pytest.approx(0.05, abs=0.01)
    assert runner.points[-1].resistance_ohm > runner.points[0].resistance_ohm
    assert runner.done  # Pulses stopped before they would reach the cutoff


def test_no_pulse_near_the_cutoff():
    runner = HppcRunner(2000, 10, 0.5, 2.0, 10, cutoff_v=3.0)
    runner.points.append(HppcPoint(50, 1000, 3.5, 3.2, 0.5, 2.0, 0.2))  # 0.3 V drop expected
    runner.next_mah = 0
    for t in range(5):
        assert runner.update(t, 1200, 0.5, 3.2) is None  # 3.2 - 0.3 = 2.9 V: below the cutoff
    assert runner.done and not runner.in_pulse


def test_pulse_that_never_shows_stops_the_check():
    runner = HppcRunner(2000, 10, 0.5, 2.0, 10, cutoff_v=3.0)
    for t in range(3):
        action = runner.update(t, 1, 0.5, 4.0)
    assert action == PULSE
    for t in range(3, 3 + 16):
        action = runner.update(t, 2, 0.5, 4.0)  # The device ignored the pulse current
        if action:
            break
    assert action == BASE and runner.done and runner.points == []


def test_point_round_trip():
    point = HppcPoint(90, 200, 3.9, 3.8, 0.5, 2.0, 0.066)
    assert HppcPoint.from_dict(point.to_dict()) == point
    assert HppcPoint.from_dict({"soc_pct": 1}) is None and HppcPoint.from_dict(None) is None


os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
QtCore = pytest.importorskip("PySide6.QtCore")
QtCore.QStandardPaths.setTestModeEnabled(True)


@pytest.fixture
def window(monkeypatch, tmp_path):
    from PySide6.QtWidgets import QApplication, QMessageBox
    QApplication.instance() or QApplication([])
    from load_test_bench import config
    monkeypatch.setattr(config, "_data_dir", tmp_path)
    for name in ("warning", "critical", "information"):
        monkeypatch.setattr(QMessageBox, name, staticmethod(lambda *a, **k: None))
    from load_test_bench.gui.main_window import MainWindow
    w = MainWindow()
    yield w
    w._hppc = None


class FakeDevice:
    is_connected = True

    def __init__(self, accept=True):
        self.currents = []
        self.accept = accept
        self.off = False

    def set_current(self, a):
        self.currents.append(a)
        return self.accept or a != 2.0

    def turn_off(self):
        self.off = True
        return True


def test_main_window_switches_the_current_and_shows_points(window, monkeypatch):
    import time
    clock = [1000.0]
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    cell = Cell()
    window.device = FakeDevice()
    window._hppc = HppcRunner(2000, 10, 0.5, 2.0, 10, cutoff_v=3.0)
    window.battery_capacity_panel.set_hppc_points([])
    for _ in range(40):
        clock[0] += 1
        cell.tick()
        window._step_hppc(SimpleNamespace(capacity_mah=cell.discharged, current_a=cell.current,
                                          voltage_v=cell.voltage()))
        if window.device.currents:
            cell.current = window.device.currents[-1]
    assert window.device.currents[:2] == [2.0, 0.5]
    assert len(window.battery_capacity_panel.hppc_points) == 1
    assert window.battery_capacity_panel.hppc_show_btn.isEnabled()


def test_refused_pulse_stops_the_check(window):
    window.device = FakeDevice(accept=False)
    window._hppc = HppcRunner(2000, 10, 0.5, 2.0, 10, cutoff_v=3.0)
    for t in range(4):
        window._step_hppc(SimpleNamespace(capacity_mah=1, current_a=0.5, voltage_v=4.0))
    assert window._hppc.done and not window._hppc.in_pulse and not window.device.off


def test_panel_config_and_saved_points(window):
    panel = window.battery_capacity_panel
    panel.type_combo.setCurrentIndex(0)
    panel.hppc_group.setChecked(True)
    panel.hppc_pulse_spin.setValue(1.5)
    assert panel.hppc_config() == {"step_pct": 10, "pulse_a": 1.5, "pulse_s": 10}
    assert panel.get_test_config()["hppc"]["pulse_a"] == 1.5
    panel.type_combo.setCurrentIndex(1)  # CR: no current pulses
    assert panel.hppc_config() is None
    panel.set_hppc_points([HppcPoint(90, 200, 3.9, 3.8, 0.5, 2.0, 0.066).to_dict(), {"bad": 1}])
    assert len(panel.hppc_points) == 1 and "90 %: 66 mΩ" in panel.hppc_show_btn.toolTip()
    from load_test_bench.gui.hppc_dialog import HppcDialog
    dialog = HppcDialog(panel.hppc_points)
    assert dialog.table.rowCount() == 1


def test_first_pulse_needs_headroom_and_rising_resistance_is_extrapolated():
    runner = HppcRunner(2000, 10, 0.5, 2.0, 10, cutoff_v=3.0)
    for t in range(4):
        assert runner.update(t, 1, 0.5, 3.2) is None  # 3.2 V: less than 10 % above the cutoff
    assert runner.done
    runner = HppcRunner(2000, 10, 0.5, 2.0, 10, cutoff_v=3.0)
    runner.points += [HppcPoint(30, 1400, 3.6, 3.375, 0.5, 2.0, 0.15),
                      HppcPoint(20, 1600, 3.55, 3.25, 0.5, 2.0, 0.20)]
    # Last R alone: 3.55 - 0.2*1.5 = 3.25 V would pass; the extrapolated rise does not
    assert not runner.pulse_is_safe(3.55)
    assert runner.pulse_is_safe(4.0)


def test_test_ending_during_a_pulse_restores_the_test_current(window):
    window.device = FakeDevice()
    runner = HppcRunner(2000, 10, 0.5, 2.0, 10, cutoff_v=3.0)
    runner.in_pulse = True
    window._hppc = runner
    window._test_logging = True
    window._stop_test_logging()
    assert window.device.currents == [0.5] and window._hppc is None


def test_failed_switch_back_switches_the_load_off(window):
    class Stuck(FakeDevice):
        def set_current(self, a):
            self.currents.append(a)
            return a == 2.0  # Only the pulse is accepted
    window.device = Stuck()
    window._hppc = HppcRunner(2000, 10, 0.5, 2.0, 10, cutoff_v=3.0)
    window._hppc.in_pulse = True
    window._hppc._pulse = [(2.0, 3.8)]
    window._hppc._pulse_base = (0.5, 4.0)
    window._hppc._pulse_started = -100
    import time
    window._step_hppc(SimpleNamespace(capacity_mah=10, current_a=2.0, voltage_v=3.8))
    assert window.device.off and window._hppc.done
    assert "switched off" in window.statusbar.currentMessage()


def test_results_button_works_during_a_test(window):
    panel = window.battery_capacity_panel
    panel.set_inputs_enabled(False)
    panel.add_hppc_point(HppcPoint(90, 200, 3.9, 3.8, 0.5, 2.0, 0.066))
    assert panel.hppc_show_btn.isEnabled()
    panel.set_inputs_enabled(True)


def test_saved_config_is_what_ran(window, tmp_path):
    import json
    from load_test_bench.data.models import Reading
    (tmp_path / "test_data").mkdir(exist_ok=True)
    panel = window.battery_capacity_panel
    panel.hppc_group.setChecked(True)  # Checked, but the check did not run (e.g. no nominal capacity)
    window._hppc_config_used = None
    path = window._save_test_json("x.json")
    assert json.loads(open(path).read())["test_config"]["hppc"] is None
    window._hppc_config_used = {"step_pct": 10, "pulse_a": 2.0, "pulse_s": 10}
    panel.set_hppc_points([HppcPoint(90, 200, 3.9, 3.8, 0.5, 2.0, 0.066)])
    data = json.loads(open(window._save_test_json("y.json")).read())
    assert data["test_config"]["hppc"]["pulse_a"] == 2.0 and len(data["summary"]["hppc"]) == 1
