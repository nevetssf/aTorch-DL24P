"""Battery Load panel: the cutoff prediction is repeated after every sweep step."""

import os
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
QtCore = pytest.importorskip("PySide6.QtCore")
QtCore.QStandardPaths.setTestModeEnabled(True)
from PySide6.QtWidgets import QApplication  # noqa: E402


@pytest.fixture(autouse=True)
def no_modal_dialogs(monkeypatch):
    """Record message boxes instead of blocking on them (tests must never hang)."""
    from load_test_bench.gui import battery_load_panel as blp
    shown = []
    for name in ("warning", "critical", "information", "question"):
        monkeypatch.setattr(blp.QMessageBox, name, staticmethod(lambda *a, _n=name: shown.append(a[1])))
    return shown


def make_panel(**battery):
    """Battery Load panel with a known 1S Li-Ion battery (independent of any saved session)."""
    from load_test_bench.gui import battery_load_panel as blp
    panel = blp.BatteryLoadPanel()
    info = {"name": "cell", "technology": "Li-Ion", "rated_voltage": 3.7, "nominal_capacity_mah": 2500}
    info.update(battery)
    panel.battery_info_widget.set_battery_info(info)
    panel.live_voltage_provider = None
    return panel


class FakeDevice:
    """Cell whose resistance grows with current (aged cell): 100 mOhm + 150 mOhm/A."""

    is_connected = True

    def __init__(self):
        self.current = 0.0
        self.on = False

    def set_mode(self, mode): pass
    def set_voltage_cutoff(self, v): pass
    def set_current(self, a): self.current = a
    def turn_on(self): self.on = True; return True
    def turn_off(self): self.on = False; return True

    @property
    def last_status(self):
        i = self.current if self.on else 0.0
        r = 0.10 + 0.15 * i
        return SimpleNamespace(voltage_v=4.0 - r * i, current_a=i, load_on=self.on)


def test_prediction_repeated_after_optimistic_first_estimate(monkeypatch):
    app = QApplication.instance() or QApplication([])
    from load_test_bench.gui import battery_load_panel as blp
    panel = make_panel()
    device = FakeDevice()
    panel._device = device
    panel.load_type_combo.setCurrentText("Current")
    panel.min_spin.setValue(0.5)
    panel.max_spin.setValue(3.0)
    panel.num_steps_spin.setValue(5)
    panel.v_cutoff_spin.setValue(3.0)
    panel._pending_load_type = "Current"
    panel._pending_min_val, panel._pending_max_val = 0.5, 3.0
    panel._pending_num_divisions, panel._pending_dwell_time, panel._pending_v_cutoff = 5, 10, 3.0
    panel._test_running = True
    panel.continue_after_init()
    panel._test_timer.stop()
    steps = 0
    while panel._test_running and steps < 10:
        panel._run_test_step()
        panel._test_timer.stop()
        steps += 1
    # First estimate (0.5 A, 175 mOhm) predicts 3.48 V at 3 A: fine. Later steps see the
    # resistance grow and stop the sweep before 3 A (which would be 2.35 V).
    assert panel.last_test_completed is False
    assert 1 < steps < 6
    assert device.on is False


def test_mistyped_voltage_caught_before_load_on(monkeypatch, no_modal_dialogs):
    # Rated Voltage mistyped as 1.2 V on a Li-Ion 2S pack: at Start (not connected) the
    # cell looked regulated; with the live 8.2 V the cutoff check stops the test.
    app = QApplication.instance() or QApplication([])
    from load_test_bench.gui import battery_load_panel as blp
    shown = no_modal_dialogs
    panel = make_panel()
    device = FakeDevice()
    panel._device = device
    panel.live_voltage_provider = lambda: 8.2
    panel.battery_info_widget.set_battery_info({"name": "pack", "technology": "Li-Ion", "rated_voltage": 1.2,
                                                "nominal_capacity_mah": 2000})
    panel._pending_load_type = "Current"
    panel._pending_min_val, panel._pending_max_val = 0.5, 1.0
    panel._pending_num_divisions, panel._pending_dwell_time, panel._pending_v_cutoff = 2, 10, 3.0
    panel._test_running = True
    panel.continue_after_init()
    assert device.on is False
    assert shown == ["Test Not Safe"]
    assert panel._test_running is False


def test_finished_sweep_is_not_stopped_by_last_prediction(monkeypatch):
    app = QApplication.instance() or QApplication([])
    from load_test_bench.gui import battery_load_panel as blp
    panel = make_panel()
    device = FakeDevice()
    panel._device = device
    panel.load_type_combo.setCurrentText("Current")
    panel.min_spin.setValue(0.2)
    panel.max_spin.setValue(1.0)
    panel.num_steps_spin.setValue(4)
    panel.v_cutoff_spin.setValue(3.65)  # final voltage (3.75 V) within the prediction margin
    panel._pending_load_type = "Current"
    panel._pending_min_val, panel._pending_max_val = 0.2, 1.0
    panel._pending_num_divisions, panel._pending_dwell_time, panel._pending_v_cutoff = 4, 10, 3.65
    panel._test_running = True
    panel.continue_after_init()
    panel._test_timer.stop()
    # Last step: current slightly below max, voltage close to the cutoff
    monkeypatch.setattr(type(device), "last_status", property(
        lambda self: SimpleNamespace(voltage_v=3.69, current_a=0.998 if self.on else 0.0, load_on=self.on)))
    panel._current_step = panel._total_steps - 1
    panel._run_test_step()
    assert panel.last_test_completed is True


def test_cr_current_rechecked_with_live_voltage(monkeypatch):
    # Battery Info says 1S (3.7 V), but a 2S pack at 8.4 V is connected: 1 ohm draws 8.4 A
    app = QApplication.instance() or QApplication([])
    from load_test_bench.gui import battery_load_panel as blp
    texts = []
    monkeypatch.setattr(blp.QMessageBox, "critical", staticmethod(lambda *a: texts.append(a[2])))
    panel = make_panel()
    device = FakeDevice()
    panel._device = device
    panel.live_voltage_provider = lambda: 8.4
    panel.battery_info_widget.set_battery_info({"name": "pack", "technology": "Li-Ion", "rated_voltage": 7.4,
                                                "nominal_capacity_mah": 2000})
    panel.load_type_combo.setCurrentText("Resistance")
    panel._pending_load_type = "Resistance"
    panel._pending_min_val, panel._pending_max_val = 1.0, 10.0
    panel._pending_num_divisions, panel._pending_dwell_time, panel._pending_v_cutoff = 2, 10, 6.4
    panel._test_running = True
    panel.continue_after_init()
    assert device.on is False
    assert texts and "8.40 V" in texts[0]
