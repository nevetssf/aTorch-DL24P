"""Software cutoff from the DL24P's external temperature probe."""

import os
from types import SimpleNamespace

import pytest

from load_test_bench.automation.temp_cutoff import (
    MIN_LIMIT_C, OPEN_PROBE_C, TempCutoff, clamp_limit, probe_connected,
)


def test_probe_connected():
    assert probe_connected(25.3)
    assert not probe_connected(0)  # Placeholder of sources without the probe (Bluetooth)
    assert not probe_connected(47.48)  # What the DL24P reports without a probe
    assert not probe_connected(47.47) and not probe_connected(47.53)
    assert probe_connected(47.2) and probe_connected(48.0)
    assert not probe_connected(None) and not probe_connected(float("nan"))
    assert not probe_connected(-60) and not probe_connected(200)


def test_cutoff_needs_consecutive_readings_at_the_limit():
    cutoff = TempCutoff(60)
    assert not cutoff.update(61)  # One reading may be noise
    assert cutoff.update(61.5)
    cutoff.reset()
    assert not cutoff.update(61) and not cutoff.update(59) and not cutoff.update(61)
    # The limit stays above the no-probe value, so a missing probe never trips
    low = TempCutoff(40)
    assert low.limit_c == MIN_LIMIT_C > OPEN_PROBE_C
    assert not low.update(OPEN_PROBE_C) and not low.update(OPEN_PROBE_C)


def test_clamp_limit():
    assert clamp_limit(45) == 50 and clamp_limit(65) == 65 and clamp_limit(120) == 90
    assert clamp_limit(None) == 60 and clamp_limit("x") == 60 and clamp_limit(float("nan")) == 60


os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
QtCore = pytest.importorskip("PySide6.QtCore")
QtCore.QStandardPaths.setTestModeEnabled(True)


@pytest.fixture
def window(monkeypatch):
    from PySide6.QtWidgets import QApplication, QMessageBox
    QApplication.instance() or QApplication([])
    from load_test_bench.gui.main_window import MainWindow
    warnings = []
    monkeypatch.setattr(QMessageBox, "warning", staticmethod(lambda *a, **k: warnings.append(a[2])))
    w = MainWindow()
    w.warnings = warnings
    w.events = []
    w.device = SimpleNamespace(turn_off=lambda: w.events.append("turn_off") or True, is_connected=True,
                               last_status=None)
    w._send_notification = lambda *a, **k: w.events.append("notify") or "Notified"
    w._notification_settings["ext_temp_cutoff_enabled"] = True
    w._notification_settings["ext_temp_cutoff_c"] = 60
    w._test_logging = True
    return w


def status(temp, load_on=True, valid=True):
    return SimpleNamespace(ext_temp_c=temp, load_on=load_on, measurement_valid=valid)


def test_load_switched_off_at_the_limit(window):
    window._check_ext_temp_cutoff(status(60.5))
    assert window.events == []
    window._check_ext_temp_cutoff(status(61.0))
    assert window.events == ["turn_off", "notify"] and window._temp_cutoff_tripped
    assert "61.0 °C reached the 60 °C cutoff" in window.statusbar.currentMessage()


@pytest.mark.parametrize("readings", [
    [status(OPEN_PROBE_C)] * 3,  # No probe
    [status(65, load_on=False)] * 3,  # Load already off
    [status(65, valid=False)] * 3,  # Incomplete HID reading
])
def test_no_cutoff_without_a_real_reading(window, readings):
    for reading in readings:
        window._check_ext_temp_cutoff(reading)
    assert window.events == []


def test_no_cutoff_when_disabled_or_no_test(window):
    window._notification_settings["ext_temp_cutoff_enabled"] = False
    window._check_ext_temp_cutoff(status(70))
    window._check_ext_temp_cutoff(status(70))
    window._notification_settings["ext_temp_cutoff_enabled"] = True
    window._test_logging = False
    window._check_ext_temp_cutoff(status(70))
    window._check_ext_temp_cutoff(status(70))
    assert window.events == []


def test_start_asks_when_the_probe_seems_disconnected(window, monkeypatch):
    from PySide6.QtWidgets import QMessageBox
    answers = []
    monkeypatch.setattr(QMessageBox, "warning", staticmethod(
        lambda *a, **k: answers.append(a[2]) or QMessageBox.StandardButton.Cancel))
    window.device.last_status = SimpleNamespace(ext_temp_c=OPEN_PROBE_C)
    assert window._confirm_temp_probe() is False
    assert "seems disconnected" in answers[-1]
    answers.clear()
    window.device.last_status = SimpleNamespace(ext_temp_c=24.0)
    assert window._confirm_temp_probe() is True and answers == []
    window._notification_settings["ext_temp_cutoff_enabled"] = False
    window.device.last_status = SimpleNamespace(ext_temp_c=OPEN_PROBE_C)
    assert window._confirm_temp_probe() is True and answers == []


def test_logging_start_does_not_ask(window, monkeypatch):
    """A stepped test starts logging at every step: only Start asks."""
    window._test_logging = False
    window.device.last_status = SimpleNamespace(ext_temp_c=OPEN_PROBE_C)
    window._start_test_logging("stepped", "test")
    assert window.warnings == []
    window._stop_test_logging()


def test_cancel_does_not_start_the_battery_load_test(window, monkeypatch):
    from PySide6.QtWidgets import QMessageBox
    monkeypatch.setattr(QMessageBox, "warning", staticmethod(
        lambda *a, **k: QMessageBox.StandardButton.Cancel))
    window.device.last_status = SimpleNamespace(ext_temp_c=OPEN_PROBE_C)
    window.device.turn_on = lambda: window.events.append("turn_on")
    panel = window.battery_load_panel
    panel._test_running = True
    window._on_battery_load_start()
    assert not panel._test_running and "turn_on" not in window.events
    assert getattr(window, "_bl_start_delay_timer", None) is None


def test_battery_charger_between_steps_is_protected_and_ended(window):
    """Logging pauses between steps with the load on; the next step must not switch it on again."""
    window._test_logging = False
    panel = window.battery_charger_panel
    panel._test_running = True
    aborted = []
    panel._abort_test = lambda reason="": aborted.append(reason)
    window._check_ext_temp_cutoff(status(70))
    window._check_ext_temp_cutoff(status(70))
    assert window.events == ["turn_off", "notify"] and aborted == ["Temperature Cutoff"]


def test_stored_limit_below_the_minimum_is_raised(window):
    window._notification_settings["ext_temp_cutoff_c"] = 40
    window._check_ext_temp_cutoff(status(OPEN_PROBE_C))
    window._check_ext_temp_cutoff(status(OPEN_PROBE_C))
    assert window.events == [] and window._ext_temp_cutoff.limit_c == MIN_LIMIT_C
