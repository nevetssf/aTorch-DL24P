"""Capacity at several currents in one capacity test."""

import os
from types import SimpleNamespace

import pytest

from load_test_bench.automation.rate_capacity import RatePlan, RateStep, check_descending, parse_currents


def test_parse_currents():
    assert parse_currents("0.5, 0.2") == [0.5, 0.2]
    assert parse_currents("0.5A;0.2 a") == [0.5, 0.2]
    for bad in ("", "x", "0.5, -1", "1,1,1,1,1,1"):
        with pytest.raises(ValueError):
            parse_currents(bad)


def test_currents_must_fall():
    assert check_descending(1.0, [0.5, 0.2]) is None
    assert "lower" in check_descending(1.0, [0.5, 0.5])
    assert "lower" in check_descending(0.5, [1.0])


def test_results_are_cumulative():
    plan = RatePlan(1.0, [0.5, 0.2], 60)
    assert plan.has_next and plan.next_current == 0.5
    plan.finish_step(1500)
    assert plan.next_current == 0.2
    plan.finish_step(1800)
    assert not plan.has_next
    steps = plan.results(1950)
    assert [(s.current_a, s.step_mah, s.cumulative_mah) for s in steps] == [
        (1.0, 1500, 1500), (0.5, 300, 1800), (0.2, 150, 1950)]
    assert steps[0].percent_of_total == pytest.approx(76.9, abs=0.1) and steps[-1].percent_of_total == 100
    assert RateStep.from_dict(steps[0].to_dict()) == steps[0]
    assert RateStep.from_dict({"current_a": 1}) is None


def test_failed_step_has_no_next():
    plan = RatePlan(1.0, [0.5], 60)
    plan.failed = True
    assert not plan.has_next


os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
QtCore = pytest.importorskip("PySide6.QtCore")
QtCore.QStandardPaths.setTestModeEnabled(True)


class FakeDevice:
    is_connected = True

    def __init__(self, accept=True):
        self.calls = []
        self.accept = accept

    def set_current(self, a):
        self.calls.append(("set_current", a))
        return self.accept

    def turn_on(self):
        self.calls.append(("turn_on",))
        return True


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
    w.device = FakeDevice()
    w.battery_capacity_panel.start_btn.setText("Abort")  # Capacity test running
    w.battery_capacity_panel.cutoff_spin.setValue(3.0)
    w._test_logging = True
    at_cutoff(w)
    yield w
    w._stop_test_logging()


def at_cutoff(window, voltage=3.01, capacity=1500):
    """The last loaded readings: the DL24P's cutoff ended the step."""
    from datetime import datetime
    from load_test_bench.data.models import Reading
    window._accumulated_readings.append(Reading(timestamp=datetime.now(), voltage_v=voltage, current_a=1.0,
                                                power_w=3.0, energy_wh=5.0, capacity_mah=capacity,
                                                mosfet_temp_c=25, ext_temp_c=25))


def cutoff_status(capacity=1500, runtime=600):
    return SimpleNamespace(capacity_mah=capacity, runtime_seconds=runtime)


def test_cutoff_starts_a_rest_and_the_next_current(window):
    window._rate_plan = RatePlan(1.0, [0.2], 60)
    assert window._rate_step_after_cutoff(cutoff_status(1500))
    assert window._rate_resting and window._rate_rest_timer.isActive()
    assert window.battery_capacity_panel.rate_results[0].cumulative_mah == 1500
    window._rate_rest_timer.stop()
    window._start_next_rate_step()
    assert window.device.calls == [("set_current", 0.2), ("turn_on",)] and not window._rate_resting
    # Last step reached the cutoff: the test ends
    assert not window._rate_step_after_cutoff(cutoff_status(1900))


def test_no_further_step_after_the_time_limit(window):
    panel = window.battery_capacity_panel
    panel.timed_checkbox.setChecked(True)
    panel.duration_spin.setValue(3600)
    window._rate_plan = RatePlan(1.0, [0.2], 60)
    assert not window._rate_step_after_cutoff(cutoff_status(1500, runtime=3600))
    # The device counts its own runtime: rests do not count towards the time limit
    assert window._rate_step_after_cutoff(cutoff_status(1500, runtime=3000))


def test_only_the_voltage_cutoff_continues(window):
    window._rate_plan = RatePlan(1.0, [0.2], 60)
    window._temp_cutoff_tripped = True  # The temperature cutoff switched the load off
    assert not window._rate_step_after_cutoff(cutoff_status())
    window._temp_cutoff_tripped = False
    window._forced_off = True  # The app switched it off (e.g. resistance check failure)
    assert not window._rate_step_after_cutoff(cutoff_status())
    window._forced_off = False
    at_cutoff(window, voltage=3.6)  # Switched off on the device, far from the cutoff
    assert not window._rate_step_after_cutoff(cutoff_status())
    at_cutoff(window, voltage=3.02)
    assert window._rate_step_after_cutoff(cutoff_status())


def test_pulse_in_progress_does_not_follow_into_the_next_step(window):
    from load_test_bench.automation.hppc import HppcRunner
    window._hppc = HppcRunner(2000, 10, 1.0, 2.0, 10, 3.0)
    window._hppc.in_pulse = True
    window._rate_plan = RatePlan(1.0, [0.2], 60)
    assert window._rate_step_after_cutoff(cutoff_status())
    assert window._hppc is None


def test_intermediate_cutoff_is_not_test_complete(window):
    from load_test_bench.alerts.conditions import TestCompleteAlert
    window._test_logging = False
    window._rate_plan = RatePlan(1.0, [0.2], 60)
    window._start_test_logging("battery_capacity", "x")
    alert = window.notifier.get_condition(TestCompleteAlert)
    assert alert is None or not alert._logging_active
    window._rate_step_after_cutoff(cutoff_status())
    window._rate_rest_timer.stop()
    window._start_next_rate_step()  # The last step: its cutoff completes the test
    assert alert is None or alert._logging_active


def test_partial_results_have_no_percentages():
    plan = RatePlan(1.0, [0.5, 0.2], 60)
    plan.finish_step(1500)
    assert all(s.percent_of_total is None for s in plan.results(1700))


def test_step_that_cannot_start_ends_the_test(window):
    window.device = FakeDevice(accept=False)
    window._rate_plan = RatePlan(1.0, [0.2], 60)
    window._rate_step_after_cutoff(cutoff_status(1500))
    window._rate_rest_timer.stop()
    window._start_next_rate_step()
    assert window._rate_plan.failed and not window._rate_resting
    assert not window._rate_step_after_cutoff(cutoff_status(1500))


def test_panel_rate_config(window):
    panel = window.battery_capacity_panel
    panel.type_combo.setCurrentIndex(0)
    panel.value_spin.setValue(1.0)
    panel.rate_group.setChecked(True)
    panel.rate_currents_edit.setText("0.5, 0.2")
    assert panel.rate_config() == {"currents": [0.5, 0.2], "rest_s": 60}
    panel.rate_currents_edit.setText("2.0")  # Not lower than the test current
    assert panel.rate_config() is None
    panel.set_rate_results([RateStep(1.0, 1500, 1500, 80).to_dict()])
    assert "1 A: 1500 mAh (80 %)" in panel.rate_show_btn.toolTip()
    from load_test_bench.gui.rate_dialog import RateDialog
    assert RateDialog(panel.rate_results).table.rowCount() == 1


def test_saved_rate_settings_are_what_ran(window, tmp_path):
    import json
    from datetime import datetime
    from load_test_bench.data.models import Reading
    (tmp_path / "test_data").mkdir(exist_ok=True)
    panel = window.battery_capacity_panel
    panel.rate_group.setChecked(True)  # Checked now, but the saved test ran without steps
    window._rate_config_used = None
    window._rate_plan = None
    panel.set_rate_results([])
    data = json.loads(open(window._save_test_json("x.json")).read())
    assert data["test_config"]["rate_steps"] is None and "rate_steps" not in data["summary"]
    # A test with steps: the last step ends with the data
    window._rate_config_used = {"currents": [0.2], "rest_s": 60}
    window._rate_plan = RatePlan(1.0, [0.2], 60)
    window._rate_plan.finish_step(1500)
    window._accumulated_readings.append(Reading(timestamp=datetime.now(), voltage_v=3.0, current_a=0.2,
                                                power_w=0.6, energy_wh=5.0, capacity_mah=1900,
                                                mosfet_temp_c=25, ext_temp_c=25))
    data = json.loads(open(window._save_test_json("y.json")).read())
    assert data["test_config"]["rate_steps"]["currents"] == [0.2]
    assert [s["cumulative_mah"] for s in data["summary"]["rate_steps"]] == [1500, 1900]
    panel.set_inputs_enabled(False)  # Results stay viewable during a test
    assert panel.rate_show_btn.isEnabled()
    panel.set_inputs_enabled(True)
