"""Monitor tab (load off, temperature/voltage events) and the event command."""

import json
import os
import sys
import threading

import pytest

from load_test_bench.automation import event_command
from load_test_bench.automation.event_command import TEMP_CUTOFF, TEMP_LIMIT, VOLTAGE_REACHED
from load_test_bench.automation.monitor import MonitorWatch
from load_test_bench.automation.temp_cutoff import OPEN_PROBE_C


def test_temperature_event_fires_once_after_consecutive_readings():
    watch = MonitorWatch(temp_limit_c=45)
    assert watch.update(46, 8.1) == []  # One reading may be noise
    events = watch.update(46.5, 8.2)
    assert events == [(TEMP_LIMIT, {"temp_c": 46.5, "limit_c": 45, "voltage_v": 8.2})]
    assert watch.update(47, 8.2) == [] and watch.max_temp_c == 47


def test_temperature_limit_below_the_open_probe_value_ignores_a_missing_probe():
    watch = MonitorWatch(temp_limit_c=40)
    assert watch.update(OPEN_PROBE_C, 8.0) == [] and watch.update(OPEN_PROBE_C, 8.0) == []
    assert watch.max_temp_c is None


def test_voltage_event():
    watch = MonitorWatch(voltage_limit_v=8.4)
    assert watch.update(30, 8.41) == []
    assert watch.update(30, 8.3) == []  # Not consecutive
    assert watch.update(30, 8.40) == []
    events = watch.update(30, 8.42)
    assert events == [(VOLTAGE_REACHED, {"voltage_v": 8.42, "limit_v": 8.4, "temp_c": 30})]
    assert watch.update(30, 8.45) == []


def test_nothing_without_limits():
    watch = MonitorWatch()
    assert watch.update(90, 50) == [] and watch.update(90, 50) == []


needs_sh = pytest.mark.skipif(sys.platform == "win32", reason="uses sh")


@needs_sh
def test_command_gets_the_event_in_its_environment():
    code, output = event_command.run_command(
        "sh -c 'echo $ATORCH_EVENT $ATORCH_TEMP_C $ATORCH_LIMIT_C; exit 3'", TEMP_LIMIT,
        {"temp_c": 46.25, "limit_c": 45, "voltage_v": None})
    assert code == 3 and output == "temp_limit 46.25 45"


@needs_sh
def test_command_timeout_kills_it():
    code, _ = event_command.run_command("sleep 5", "test", timeout=0.2)
    assert code is None


@needs_sh
def test_async_command_reports_from_its_thread():
    done = threading.Event()
    result = []
    event_command.run_command_async("sh -c 'echo $ATORCH_EVENT'", "test",
                                    on_done=lambda code, out: (result.append((code, out)), done.set()))
    assert done.wait(5) and result == [(0, "test")]


def test_bad_commands_raise_at_start():
    with pytest.raises(ValueError):
        event_command.run_command("", "test")
    with pytest.raises(ValueError):
        event_command.run_command("echo 'unterminated", "test")
    with pytest.raises(OSError):
        event_command.run_command_async("/nonexistent/atorch-event-command", "test")


os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
QtCore = pytest.importorskip("PySide6.QtCore")
QtCore.QStandardPaths.setTestModeEnabled(True)


class FakeDevice:
    is_connected = True

    def __init__(self):
        self.calls = []
        self.last_status = None

    def turn_off(self):
        self.calls.append("turn_off")
        return True

    def turn_on(self):
        self.calls.append("turn_on")
        return True

    def reset_counters(self):
        self.calls.append("reset_counters")
        return True

    def disconnect(self):
        pass


def device_status(temp, voltage=8.0, load_on=False):
    from load_test_bench.protocol.atorch_protocol import DeviceStatus
    return DeviceStatus(voltage_v=voltage, current_a=0.0, power_w=0.0, energy_wh=0.0, capacity_mah=0.0,
                        mosfet_temp_c=25, mosfet_temp_f=77, ext_temp_c=temp, ext_temp_f=0, hours=0,
                        minutes=0, seconds=0, load_on=load_on, ureg=False, overcurrent=False,
                        overvoltage=False, overtemperature=False, fan_speed_rpm=0)


@pytest.fixture
def window(monkeypatch, tmp_path):
    from PySide6.QtWidgets import QApplication, QMessageBox
    QApplication.instance() or QApplication([])
    from load_test_bench import config
    monkeypatch.setattr(config, "_data_dir", tmp_path)
    (tmp_path / "test_data").mkdir()
    from load_test_bench.gui import main_window
    shown = []
    monkeypatch.setattr(QMessageBox, "warning", staticmethod(
        lambda *a, **k: shown.append(a[2]) or QMessageBox.StandardButton.Ok))
    commands = []
    monkeypatch.setattr(main_window, "run_command_async",
                        lambda command, event, values, on_done=None: commands.append((command, event, values)))
    w = main_window.MainWindow()
    w.shown = shown
    w.commands = commands
    w.notified = []
    w._send_notification = lambda title, message, event="ended": w.notified.append(message) or "Notified"
    w.device = FakeDevice()
    w._notification_settings["event_command"] = "charger-off"
    w.bottom_tabs.setCurrentWidget(w.monitor_panel)
    w.monitor_panel.name_edit.setText("Aurora 2S")
    w.monitor_panel.temp_check.setChecked(True)
    w.monitor_panel.temp_spin.setValue(45)
    yield w
    w._monitor_running = False


def test_monitor_run_with_the_load_off(window, tmp_path):
    window.device.last_status = device_status(25.0)
    window._on_monitor_start()
    assert window._monitor_running and window._test_logging
    assert window.device.calls[0] == "turn_off" and "turn_on" not in window.device.calls
    assert not window.control_panel.power_switch.isEnabled()
    # The load is off on purpose: the load-off detection must not end the run
    for temp in (30.0, 46.0, 46.5, 47.0, 47.0):
        window._do_update_ui_status(device_status(temp))
    assert window._monitor_running
    # The temperature event fired once: notification and the event command
    assert window.commands == [("charger-off", TEMP_LIMIT, {"temp_c": 46.5, "limit_c": 45, "voltage_v": 8.0})]
    assert len(window.notified) == 1 and "46.5 °C reached the 45 °C limit" in window.notified[0]
    window._on_monitor_stop()
    assert not window._monitor_running and not window._test_logging
    saved = list((tmp_path / "test_data").glob("Monitor_Aurora-2S_*.json"))
    assert len(saved) == 1
    data = json.loads(saved[0].read_text())
    assert data["test_panel_type"] == "monitor" and data["battery_info"]["name"] == "Aurora 2S"
    assert data["test_config"] == {"temp_limit_c": 45, "voltage_limit_v": None}
    assert [e["event"] for e in data["summary"]["events"]] == [TEMP_LIMIT]
    assert data["summary"]["max_temp_c"] == 47.0


def test_monitor_start_asks_without_a_probe(window, monkeypatch):
    from PySide6.QtWidgets import QMessageBox
    monkeypatch.setattr(QMessageBox, "warning", staticmethod(
        lambda *a, **k: QMessageBox.StandardButton.Cancel))
    window.device.last_status = device_status(OPEN_PROBE_C)
    window._on_monitor_start()
    assert not window._monitor_running and window.device.calls == []


def test_temperature_cutoff_of_a_test_runs_the_event_command(window):
    from types import SimpleNamespace
    window._notification_settings["ext_temp_cutoff_enabled"] = True
    window._notification_settings["ext_temp_cutoff_c"] = 60
    window._test_logging = True
    for _ in range(2):
        window._check_ext_temp_cutoff(SimpleNamespace(ext_temp_c=61.0, voltage_v=7.9, load_on=True,
                                                      measurement_valid=True))
    assert window.commands == [("charger-off", TEMP_CUTOFF, {"temp_c": 61.0, "limit_c": 60, "voltage_v": 7.9})]
    window._test_logging = False


def test_failed_event_command_is_reported(window):
    window._on_event_command_finished(TEMP_LIMIT, 1, "plug unreachable")
    assert "failed (exit code 1)" in window.statusbar.currentMessage()
    assert window.notified and "failed" in window.notified[-1]
    window._on_event_command_finished(TEMP_LIMIT, 0, "")
    assert "finished" in window.statusbar.currentMessage()


@needs_sh
def test_background_child_does_not_block_the_result():
    import time
    started = time.monotonic()
    code, output = event_command.run_command("sh -c 'sleep 30 & echo done'", "test", timeout=10)
    assert code == 0 and output == "done" and time.monotonic() - started < 5


@needs_sh
def test_timeout_kills_the_whole_group():
    import time
    started = time.monotonic()
    code, _ = event_command.run_command("sh -c 'sleep 30; echo late'", "test", timeout=0.3)
    assert code is None and time.monotonic() - started < 5


def test_windows_gets_the_command_line_unsplit(monkeypatch):
    monkeypatch.setattr(event_command.os, "name", "nt")
    line = '"C:\\Program Files\\plug\\off.exe" arg'
    assert event_command.split_command(line) == line
    with pytest.raises(ValueError):
        event_command.split_command("  ")


def test_invalid_monitor_limit_falls_back_to_its_own_default():
    assert MonitorWatch(temp_limit_c=float("nan"))._temp.limit_c == 45


def test_monitor_does_not_start_if_the_load_stays_on(window, monkeypatch):
    from PySide6.QtWidgets import QMessageBox
    errors = []
    monkeypatch.setattr(QMessageBox, "critical", staticmethod(lambda *a, **k: errors.append(a[2])))
    window.device.last_status = device_status(25.0)
    window.device.turn_off = lambda: False
    window._on_monitor_start()
    assert not window._monitor_running and not window._test_logging and "not started" in errors[0]


def test_load_switched_on_during_monitor_is_switched_off(window):
    window.device.last_status = device_status(25.0)
    window._on_monitor_start()
    window.device.calls.clear()
    for _ in range(3):
        window._do_update_ui_status(device_status(25.0, load_on=True))
    assert window.device.calls.count("turn_off") == 3  # Every time
    assert len(window.notified) == 1 and "switched off again" in window.notified[0]  # Warned once
    window._on_monitor_stop()


def test_saved_run_does_not_change_the_next_run(window):
    panel = window.monitor_panel
    panel.load_saved({"test_config": {"temp_limit_c": None, "voltage_limit_v": 8.4},
                      "battery_info": {"name": "old"}, "summary": {"events": [{"event": VOLTAGE_REACHED}],
                                                                   "max_temp_c": 31.5}})
    assert panel.temp_check.isChecked() and panel.temp_spin.value() == 45
    assert not panel.voltage_check.isChecked() and panel.name_edit.text() == "Aurora 2S"
    assert "old" in panel.status_label.text() and panel.events_label.text() == "Voltage reached"


def test_tab_is_restored_by_name_and_old_index_is_mapped(window, tmp_path):
    tabs = window.bottom_tabs
    names = [tabs.tabText(i) for i in range(tabs.count())]
    (tmp_path / "settings.json").write_text(json.dumps({"automation_tab_index": 5}))  # History then
    window._restore_automation_panel_state()  # Saved before the Monitor tab: index of History then
    assert tabs.tabText(tabs.currentIndex()) == "History"
    (tmp_path / "settings.json").write_text(json.dumps({"automation_tab_index": 0, "automation_tab_name": "Monitor"}))
    window._restore_automation_panel_state()
    assert tabs.currentWidget() is window.monitor_panel


@needs_sh
def test_settings_test_button_runs_in_the_background(monkeypatch):
    import time
    from PySide6.QtWidgets import QApplication, QMessageBox
    app = QApplication.instance() or QApplication([])
    from load_test_bench.alerts.notifier import Notifier
    from load_test_bench.gui.settings_dialog import SettingsDialog
    shown = []
    for name in ("information", "warning", "critical"):
        monkeypatch.setattr(QMessageBox, name, staticmethod(lambda *a, **k: shown.append(a[2])))
    dialog = SettingsDialog(Notifier(), None, notification_settings={"event_command": "sh -c 'sleep 0.3; echo $ATORCH_EVENT'"})
    started = time.monotonic()
    dialog._test_event_command()
    assert time.monotonic() - started < 0.25 and not dialog.event_command_test_btn.isEnabled()
    while not shown and time.monotonic() - started < 5:
        app.processEvents()
        time.sleep(0.02)
    assert shown and "exit code 0" in shown[0] and "test" in shown[0]
    assert dialog.event_command_test_btn.isEnabled()
