"""Pulse test: short current pulses, checked for a battery that stops supplying."""

import os
from types import SimpleNamespace

import pytest

from load_test_bench.automation.pulse_test import (
    CUTOFF, PASSED, SUPPLY_LOST, TRIPPED, PulseResult, min_interval_s, trip_reason,
)


def test_trip_reason():
    assert trip_reason(True, 7.6, 1.0, 1.0) is None
    assert trip_reason(True, 0.1, 0.0, 1.0) == SUPPLY_LOST  # protection board off
    assert trip_reason(False, 0.0, 0.0, 1.0) == SUPPLY_LOST  # ...and the DL24P switched off too
    assert trip_reason(False, 5.8, 0.0, 1.0) == CUTOFF  # below the cutoff, battery still there
    assert trip_reason(True, 7.5, 0.1, 1.0) == SUPPLY_LOST  # base current not supplied
    assert trip_reason(True, None, None, 1.0) == SUPPLY_LOST


def test_min_interval():
    assert min_interval_s(300) == 3  # 0.3 + 1.5 + 0.5 s
    assert min_interval_s(1000) == 3
    assert min_interval_s(2000) == 4


def test_result_round_trip_and_texts():
    result = PulseResult(TRIPPED, 3, 10, 1.0, 4.0, 300, 6.0, SUPPLY_LOST, 0.02)
    assert PulseResult.from_dict(result.to_dict()) == result
    assert PulseResult.from_dict(None) is None
    assert result.label() == "Tripped" and "protection board" in result.details()
    assert "pulse 3 of 10" in result.details()
    passed = PulseResult(PASSED, 10, 10, 1.0, 4.0, 300, 6.0)
    assert passed.label() == "Passed" and "not measured" in passed.details()
    assert "6 V cutoff" in PulseResult(TRIPPED, 1, 10, 1.0, 4.0, 300, 6.0, CUTOFF, 5.9).details()


os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
QtCore = pytest.importorskip("PySide6.QtCore")
QtCore.QStandardPaths.setTestModeEnabled(True)


@pytest.fixture
def panel(monkeypatch):
    from PySide6.QtWidgets import QApplication
    QApplication.instance() or QApplication([])
    from load_test_bench.gui import battery_load_panel as blp
    shown = []
    for name in ("warning", "critical", "information", "question"):
        monkeypatch.setattr(blp.QMessageBox, name, staticmethod(lambda *a, _n=name: shown.append(a[2])))
    monkeypatch.setattr(blp, "confirm_balanced", lambda *a, **k: True)  # 2S pack: no modal reminder
    clock = [1000.0]
    monkeypatch.setattr(blp.time, "time", lambda: clock[0])
    monkeypatch.setattr(blp.time, "monotonic", lambda: clock[0])
    p = blp.BatteryLoadPanel()
    p.clock = clock
    p.battery_info_widget.set_battery_info({"name": "rc", "technology": "LiPo", "rated_voltage": 7.4,
                                            "nominal_capacity_mah": 1500, "max_discharge_a": 15})
    p.live_voltage_provider = None
    p.load_type_combo.setCurrentText("Pulse")
    p.min_spin.setValue(1.0)
    p.max_spin.setValue(4.0)
    p.num_steps_spin.setValue(5)
    p.dwell_time_spin.setValue(3)
    p.pulse_width_spin.setValue(300)
    p.v_cutoff_spin.setValue(6.0)
    p.shown = shown
    yield p
    # A timer left running would fire during a later test (after the message boxes are no longer
    # patched) and open a modal dialog that blocks the whole test run
    from PySide6.QtCore import QTimer
    p._test_running = False
    for timer in p.findChildren(QTimer):
        timer.stop()
    p.deleteLater()


class Pack:
    """2S pack: 8.0 V open circuit; its protection switches off below trip_v (per pack)."""

    is_connected = True

    def __init__(self, resistance, trip_v=5.0):
        self.resistance = resistance
        self.trip_v = trip_v
        self.current = 0.0
        self.on = False
        self.tripped = False

    def set_mode(self, mode): pass
    def set_voltage_cutoff(self, v): pass
    def turn_on(self): self.on = True; return True
    def turn_off(self): self.on = False; return True

    def set_current(self, a):
        self.current = a
        if self.on and 8.0 - self.resistance * a < self.trip_v:
            self.tripped = True
        return True

    def status(self):
        return self.last_status

    @property
    def last_status(self):
        if self.tripped:
            return SimpleNamespace(voltage_v=0.0, current_a=0.0, load_on=self.on)
        i = self.current if self.on else 0.0
        return SimpleNamespace(voltage_v=8.0 - self.resistance * i, current_a=i, load_on=self.on)


def tick(panel, pack, seconds=1.0):
    """Time passes; MainWindow forwards a fresh device status."""
    panel.clock[0] += seconds
    panel.update_status(pack.last_status)


def start(panel, pack):
    panel._device = pack
    panel._start_test()
    panel.continue_after_init()
    tick(panel, pack)  # The load draws the base current


def run_pulses(panel, pack, readings_after_pulse=True):
    """Drive the test like the timers would (one pulse, its end and its check per round)."""
    start(panel, pack)
    for _ in range(50):
        if not panel._test_running:
            break
        panel._run_test_step()
        if panel._pulse_timer.isActive():
            tick(panel, pack, 0.2)  # A reading during the pulse
            panel._pulse_timer.stop()
            panel._end_pulse()
        if panel._pulse_check_timer.isActive():
            panel._pulse_check_timer.stop()
            if readings_after_pulse:
                tick(panel, pack, 1.5)
            else:
                panel.clock[0] += 1.5
            panel._check_pulse()


def test_good_pack_passes(panel):
    pack = Pack(resistance=0.15)  # 4 A: 7.4 V
    run_pulses(panel, pack)
    result = panel.last_pulse_result
    assert result.result == PASSED and result.pulses_done == 5
    assert not pack.on and panel.last_test_completed is True
    panel.update_test_summary(10, "Pulse", 1.0, 4.0, pulse_result=result)
    assert panel.summary_rating_item.text() == "Passed"


def test_aged_pack_trips_its_protection(panel):
    pack = Pack(resistance=0.8)  # 4 A: 4.8 V, below the 5.0 V protection
    run_pulses(panel, pack)
    result = panel.last_pulse_result
    assert result.result == TRIPPED and result.reason == SUPPLY_LOST and result.pulses_done == 1
    assert not panel._test_running and not pack.on
    panel.update_test_summary(10, "Pulse", 1.0, 4.0, pulse_result=result.to_dict())
    assert panel.summary_rating_item.text() == "Tripped"
    assert "Tripped at pulse 1" in panel.status_label.text()


def test_interval_too_short_for_the_pulse(panel):
    panel.pulse_width_spin.setValue(2000)
    panel._device = Pack(0.1)
    panel._start_test()
    assert not panel._test_running and "Interval must be at least 4 s" in panel.shown[-1]


def test_base_current_required(panel):
    panel.min_spin.setValue(0.0)
    panel._device = Pack(0.1)
    panel._start_test()
    assert not panel._test_running and "Base current" in panel.shown[-1]


def test_load_off_reported_by_main_window(panel):
    pack = Pack(resistance=0.15)
    start(panel, pack)
    panel._run_test_step()  # first pulse in progress
    pack.on = False  # the DL24P switched off (cutoff)
    tick(panel, pack)
    panel.record_load_off()
    result = panel.last_pulse_result
    assert result.result == TRIPPED and result.reason == CUTOFF and result.pulses_done == 1


def test_temperature_cutoff_is_the_reason_in_the_pulse_check(panel):
    from load_test_bench.automation.pulse_test import TEMPERATURE
    pack = Pack(resistance=0.15)
    start(panel, pack)
    panel._run_test_step()
    panel._pulse_timer.stop()
    panel._end_pulse()
    # The app's temperature cutoff switches the load off; the pulse check sees it before MainWindow
    panel.note_temperature_cutoff()
    pack.on = False
    panel._pulse_check_timer.stop()
    tick(panel, pack, 1.5)
    panel._check_pulse()
    result = panel.last_pulse_result
    assert result.result == TRIPPED and result.reason == TEMPERATURE
    assert "temperature cutoff" in result.details()


# Aurora 2S 1500 mAh, 2026-12-04: 1 A base, 4 A pulses of 300 ms every 3 s (readings averaged ~1 s)
AURORA = [(1.037, 7.525), (1.778, 7.431), (1.287, 7.48), (1.031, 7.514), (1.934, 7.402), (1.299, 7.469),
          (1.028, 7.507), (1.928, 7.413), (1.25, 7.467), (1.029, 7.501), (1.948, 7.363), (1.251, 7.44),
          (1.032, 7.471), (1.943, 7.35), (1.238, 7.441)]


def test_estimate_from_averaged_readings():
    from load_test_bench.automation.pulse_test import estimate_pulse_voltage
    estimate = estimate_pulse_voltage(AURORA, 1.0, 4.0, 6.0, 0.12, 0.79)
    assert estimate.base_v == 7.471
    assert abs(estimate.pulse_v - (7.471 - 0.36)) < 1e-9
    assert not estimate.low_margin
    # Close to the cutoff: low margin
    assert estimate_pulse_voltage(AURORA, 1.0, 4.0, 7.0, 0.12, 0.79).low_margin
    # No usable fit or no base readings: no estimate
    assert estimate_pulse_voltage(AURORA, 1.0, 4.0, 6.0, 0.12, 0.3) is None
    assert estimate_pulse_voltage(AURORA, 1.0, 4.0, 6.0, None, None) is None
    assert estimate_pulse_voltage(AURORA, 2.5, 4.0, 6.0, 0.12, 0.79) is None


def old_format(result):
    """A result as saved before the estimate was stored with it (no "estimate" field)."""
    data = result.to_dict()
    data.pop("estimate")
    return data


def test_low_margin_rating(panel):
    result = PulseResult(PASSED, 10, 10, 1.0, 4.0, 300, 7.0)
    panel.update_test_summary(30, "Pulse", 1.0, 4.0, resistance_ohm=0.12, r_squared=0.79,
                              pulse_result=old_format(result), samples=AURORA)
    assert panel.summary_rating_item.text() == "Low margin"
    assert panel.summary_resistance_item.text() == "0.120 Ω"
    assert "7.11 V" in panel.summary_rating_item.toolTip()
    panel.update_test_summary(30, "Pulse", 1.0, 4.0, resistance_ohm=0.12, r_squared=0.79,
                              pulse_result=old_format(PulseResult(PASSED, 10, 10, 1.0, 4.0, 300, 6.0)),
                              samples=AURORA)
    assert panel.summary_rating_item.text() == "Passed"


# Aged 2S pack, 2026-12-04 08:37: 1 A base, 5 A pulses of 500 ms (readings averaged ~1 s)
AGED = [(0.682, 7.708), (3.216, 6.714), (1.486, 7.225), (1.048, 7.442), (3.079, 6.601), (1.581, 7.164),
        (1.057, 7.402), (3.237, 6.476), (1.495, 7.171), (1.062, 7.365)]


def test_fit_resistance():
    from load_test_bench.automation.pulse_test import fit_resistance
    resistance, r_squared = fit_resistance(AGED)
    assert 0.35 < resistance < 0.45 and r_squared > 0.9
    assert fit_resistance(AGED[:2]) == (None, None)
    assert fit_resistance([(0.0, 8.0), (0.0, 8.0), (0.0, 8.0)]) == (None, None)


def test_test_stops_when_the_estimate_is_below_the_cutoff(panel):
    from load_test_bench.automation.pulse_test import BELOW_CUTOFF
    panel.max_spin.setValue(5.0)
    pack = Pack(resistance=0.15)  # Never trips by itself
    start(panel, pack)
    for k in range(5):
        panel._run_test_step()
        panel._pulse_timer.stop()
        panel._end_pulse()
        # What the DL24P reported so far (averaged readings of the aged pack), all after the pulse
        panel.clock[0] += 1.5
        panel._pulse_samples = [(panel.clock[0], i, v, True) for i, v in AGED[:3 * (k + 1) + 1]]
        panel._pulse_check_timer.stop()
        panel._check_pulse()
        if not panel._test_running:
            break
    result = panel.last_pulse_result
    assert result.result == TRIPPED and result.reason == BELOW_CUTOFF
    assert result.pulses_done == 1 and result.voltage_v < 6.0  # 5.97 V after the first pulse
    assert not pack.on and "est." in panel.status_label.text()
    panel.update_test_summary(10, "Pulse", 1.0, 5.0, resistance_ohm=0.4, r_squared=0.94,
                              pulse_result=result, samples=AGED)
    assert panel.summary_rating_item.text() == "Tripped"
    assert "below the 6 V cutoff" in panel.summary_rating_item.toolTip()


def test_saved_passed_test_below_cutoff_is_shown_as_such(panel):
    result = PulseResult(PASSED, 10, 10, 1.0, 5.0, 500, 6.0)
    panel.update_test_summary(30, "Pulse", 1.0, 5.0, resistance_ohm=0.405, r_squared=0.94,
                              pulse_result=old_format(result), samples=AGED)
    assert panel.summary_rating_item.text() == "Below cutoff"
    assert "misses such short dips" in panel.summary_rating_item.toolTip()


# Review 2026-12-04


def test_pulse_not_accepted_by_the_device_is_not_counted(panel):
    pack = Pack(resistance=0.15)
    accept = pack.set_current
    pack.set_current = lambda a: a == 1.0 and accept(a)  # Only the base current is accepted
    run_pulses(panel, pack)
    assert panel.last_pulse_result is None and not panel._test_running
    assert panel.status_label.text() == "Device Error" and not pack.on
    assert "pulse current" in panel.shown[-1]


def test_no_reading_after_the_pulse_is_not_a_pass(panel):
    pack = Pack(resistance=0.15)
    start(panel, pack)
    panel._run_test_step()
    panel._pulse_timer.stop()
    panel._end_pulse()
    for _ in range(12):  # Telemetry stopped: the last good reading is from before the pulse
        panel._pulse_check_timer.stop()
        panel.clock[0] += 0.5
        panel._check_pulse()
        if not panel._test_running:
            break
    assert panel.last_pulse_result is None and not panel._test_running and not pack.on
    assert "No readings" in panel.shown[-1]


def test_pulse_settings_are_fixed_during_the_test(panel):
    pack = Pack(resistance=0.15)
    panel.set_inputs_enabled(False)  # What MainWindow does at Start
    assert not panel.pulse_width_spin.isEnabled()
    start(panel, pack)
    panel.pulse_width_spin.setValue(5000)  # Changed anyway (e.g. by a loaded session)
    panel._run_test_step()
    assert panel._pulse_timer.interval() == 300
    # A next pulse does not start before this one ended and was checked
    panel._run_test_step()
    assert pack.current == 4.0 and panel._pulse_timer.interval() == 300 and panel._current_step == 0


def test_load_is_switched_off_before_results_when_ending_a_pulse_fails(panel):
    pack = Pack(resistance=0.15)
    start(panel, pack)
    load_on_at_stop = []
    panel.test_stopped.connect(lambda: load_on_at_stop.append(pack.on))
    panel._run_test_step()
    pack.set_current = lambda a: False
    pack.turn_off = lambda: False  # And the load cannot be switched off either
    panel._pulse_timer.stop()
    panel._end_pulse()
    assert not panel._test_running and "could NOT be switched off" in panel.shown[-1]
    assert "4 A" in panel.shown[-1]
    pack2 = Pack(resistance=0.15)
    panel2_events = []
    start(panel, pack2)
    panel.test_stopped.connect(lambda: panel2_events.append(pack2.on))
    panel._run_test_step()
    pack2.set_current = lambda a: False
    panel._pulse_timer.stop()
    panel._end_pulse()
    assert panel2_events == [False]  # Load already off when the results are processed


def test_estimate_needs_a_reading_with_a_pulse(panel):
    from load_test_bench.automation.pulse_test import estimate_pulse_voltage, fit_resistance
    near_base = [(0.999, 7.500), (1.000, 7.498), (1.001, 7.496)]
    resistance, r_squared = fit_resistance(near_base)
    assert resistance > 1 and r_squared > 0.99  # Noise looks like a steep, perfect line
    assert estimate_pulse_voltage(near_base, 1.0, 4.0, 6.0, resistance, r_squared) is None


# Review of dd5c438


def test_status_queued_during_the_pulse_does_not_confirm_it(panel):
    pack = Pack(resistance=0.15)
    start(panel, pack)
    panel._run_test_step()
    received_during_pulse = panel.clock[0] + 0.1
    good = SimpleNamespace(voltage_v=7.5, current_a=4.0, load_on=True, received_at=received_during_pulse)
    panel.clock[0] += 0.3
    panel._pulse_timer.stop()
    panel._end_pulse()
    panel.clock[0] += 1.5
    panel.update_status(good)  # Processed by the GUI only now, but received before the pulse ended
    panel._pulse_check_timer.stop()
    panel._check_pulse()
    assert panel._test_running and panel._current_step == 1 and panel.last_pulse_result is None
    assert panel._pulse_check_timer.isActive()  # Still waiting for a reading taken after the pulse


@pytest.mark.parametrize("rejected", ["set_mode", "set_voltage_cutoff", "set_current"])
def test_rejected_setting_does_not_switch_the_load_on(panel, rejected):
    pack = Pack(resistance=0.15)
    setattr(pack, rejected, lambda *a: False)
    panel._device = pack
    panel._start_test()
    panel.continue_after_init()
    assert not pack.on and not panel._test_running and panel.last_pulse_result is None
    assert panel.status_label.text() == "Device Error"
    assert "did not accept" in panel.shown[-1]


def test_estimate_is_saved_with_the_result(panel):
    pack = Pack(resistance=0.3)  # 4 A: 6.8 V, close to a 7.0 V cutoff but not tripping
    panel.v_cutoff_spin.setValue(6.5)
    run_pulses(panel, pack)
    result = panel.last_pulse_result
    assert result.result == PASSED and result.estimate is not None
    restored = PulseResult.from_dict(result.to_dict())
    assert restored.estimate == result.estimate
    # A sparse log without pulse readings: the summary uses the saved estimate
    low = PulseResult(PASSED, 10, 10, 1.0, 4.0, 300, 7.0,
                      estimate={"base_v": 7.47, "pulse_v": 7.1, "margin_v": 0.1, "resistance_ohm": 0.12,
                                "r_squared": 0.79})
    panel.update_test_summary(30, "Pulse", 1.0, 4.0, resistance_ohm=None, r_squared=None,
                              pulse_result=low.to_dict(), samples=[(1.0, 7.47)])
    assert panel.summary_rating_item.text() == "Low margin"


# Review of bfb19dc


def test_saved_null_estimate_is_not_recomputed_from_a_sparse_log(panel):
    result = PulseResult(PASSED, 10, 10, 1.0, 5.0, 500, 6.0)  # Saved with estimate: null
    panel.update_test_summary(30, "Pulse", 1.0, 5.0, resistance_ohm=0.405, r_squared=0.94,
                              pulse_result=result.to_dict(), samples=AGED)
    assert panel.summary_rating_item.text() == "Passed"


def make_hid(monkeypatch, counters=True, counters_bytes=64):
    """USBHIDDevice for one poll cycle with stubbed USB I/O; returns (device, emitted statuses)."""
    from load_test_bench.protocol import device as dev
    hid = dev.USBHIDDevice.__new__(dev.USBHIDDevice)
    hid._running = True
    hid._device = object()
    hid._status_callback = None
    hid._prepare_callback = None
    hid._debug = lambda *a: None
    statuses = []
    times = {dev.USBHIDDevice.SUB_CMD_COUNTERS: 10.0, dev.USBHIDDevice.SUB_CMD_LIVE_DATA: 20.0}

    def exchange(cmd_type, sub_cmd, data=b"", lock_timeout=None):
        # The time is taken under the lock; anything later (e.g. a pulse ending) is after it
        if sub_cmd == dev.USBHIDDevice.SUB_CMD_COUNTERS and not counters:
            return None, times[sub_cmd]
        size = counters_bytes if sub_cmd == dev.USBHIDDevice.SUB_CMD_COUNTERS else 64
        return (bytes([0xAA, 0x05, 0x01, sub_cmd]) + b"\x00" * 60)[:size], times[sub_cmd]

    def parse_live(payload, parsed_counters):
        status = SimpleNamespace(voltage_v=7.5, current_a=0.0 if parsed_counters is None else 1.0,
                                 mosfet_temp_c=30, load_on=parsed_counters is not None, ureg=False,
                                 received_at=None)
        statuses.append(status)
        hid._running = False  # One poll cycle
        return status

    hid._send_and_receive_timed = exchange
    hid._parse_counters = lambda payload: {"voltage": 7.5}
    hid._parse_live_data = parse_live
    monkeypatch.setattr(dev.time, "sleep", lambda s: None)
    monkeypatch.setattr(dev.time, "monotonic", lambda: 99.0)  # Must not be used for the reading
    return hid, statuses


def test_hid_status_is_stamped_under_the_lock_when_counters_arrive(monkeypatch):
    hid, statuses = make_hid(monkeypatch)
    hid._poll_loop()
    assert statuses[0].received_at == 10.0 and statuses[0].measurement_valid


def test_status_without_counters_is_not_a_pulse_check(monkeypatch, panel):
    hid, statuses = make_hid(monkeypatch, counters=False)
    hid._poll_loop()
    assert statuses[0].measurement_valid is False
    pack = Pack(resistance=0.15)
    start(panel, pack)
    panel._run_test_step()
    panel._pulse_timer.stop()
    panel._end_pulse()
    panel.clock[0] += 1.5
    incomplete = statuses[0]
    incomplete.received_at = panel.clock[0]  # Received after the pulse, but without COUNTERS
    panel.update_status(incomplete)
    panel._pulse_check_timer.stop()
    panel._check_pulse()
    assert panel._test_running and panel.last_pulse_result is None  # No false cutoff, waiting
    tick(panel, pack)  # Next complete reading
    panel._pulse_check_timer.stop()
    panel._check_pulse()
    assert panel._current_step == 1 and panel._test_running


# Review of 0d29652


def test_truncated_counters_reply_is_not_a_measurement(monkeypatch):
    hid, statuses = make_hid(monkeypatch, counters_bytes=4)  # Header only
    hid._poll_loop()
    assert statuses[0].measurement_valid is False


def test_load_off_from_main_window_switches_the_load_off(panel):
    pack = Pack(resistance=0.15)
    start(panel, pack)
    panel._run_test_step()  # Pulse current on
    assert pack.on and pack.current == 4.0
    panel.record_load_off()
    assert not pack.on and not panel._pulse_timer.isActive()


# Review of 42633bd


def test_no_new_pulse_while_warning_that_the_load_did_not_switch_off(panel, monkeypatch):
    from load_test_bench.gui import battery_load_panel as blp
    pack = Pack(resistance=0.15)
    start(panel, pack)
    panel._run_test_step()  # Pulse current on, next-pulse timer running
    panel._pulse_timer.stop()
    panel._end_pulse()  # Back to the base current
    pack.turn_off = lambda: False
    during_dialog = []

    def dialog(*args):
        # Qt runs timers while a modal dialog is open: fire the next-pulse timer here
        during_dialog.append(panel._test_timer.isActive())
        panel._run_test_step()
        during_dialog.append(pack.current)
    monkeypatch.setattr(blp.QMessageBox, "critical", staticmethod(dialog))
    panel.record_load_off()
    assert during_dialog == [False, 1.0]  # No pending timer, no new pulse
    assert not panel._pulse_timer.isActive()


# Review of 65550a2


def test_steps_follow_the_configuration_checked_at_start(panel):
    pack = Pack(resistance=0.05)
    panel.load_type_combo.setCurrentText("Current")
    panel.min_spin.setValue(1.0)
    panel.max_spin.setValue(2.0)
    panel.num_steps_spin.setValue(2)
    panel._device = pack
    panel._start_test()
    panel.continue_after_init()
    panel.set_inputs_enabled(False)  # What MainWindow does at Start
    assert not panel.load_btn.isEnabled()
    # Fields changed anyway (e.g. by a loaded file): the next step must not follow them
    panel.min_spin.setValue(10.0)
    panel.max_spin.setValue(12.0)
    panel._run_test_step()
    assert pack.current == 1.5


def test_load_button_does_nothing_during_a_test(panel, monkeypatch):
    from PySide6.QtWidgets import QFileDialog
    opened = []
    monkeypatch.setattr(QFileDialog, "getOpenFileName", staticmethod(lambda *a, **k: opened.append(1) or ("", "")))
    start(panel, Pack(resistance=0.15))
    panel._on_load_clicked()
    assert opened == []


def test_shutdown_switches_a_running_pulse_off(panel):
    pack = Pack(resistance=0.15)
    start(panel, pack)
    panel._run_test_step()  # Pulse current on
    assert panel.stop_for_shutdown() is True
    assert not pack.on and not panel._test_running
    assert not panel._test_timer.isActive() and not panel._pulse_timer.isActive()
    pack2 = Pack(resistance=0.15)
    start(panel, pack2)
    pack2.turn_off = lambda: False
    assert panel.stop_for_shutdown() is False


def test_loaded_file_verdict_is_what_save_writes(panel):
    run_pulses(panel, Pack(resistance=0.15))
    assert panel.last_pulse_result.result == PASSED
    tripped = PulseResult(TRIPPED, 2, 10, 1.0, 5.0, 500, 6.0, "below_cutoff", 5.8)
    data = {"summary": {"completed": False, "pulse_result": tripped.to_dict()},
            "test_config": {"load_type": "Pulse", "min": 1.0, "max": 5.0}, "readings": []}
    panel._update_summary_from_loaded_data(data, "x.json")
    assert panel.last_pulse_result == tripped and panel.last_test_completed is False


# Review of 3305e03


def test_copy_of_an_old_file_keeps_its_rating(panel):
    result = PulseResult(PASSED, 10, 10, 1.0, 5.0, 500, 6.0)
    readings = [{"current_a": i, "voltage_v": v} for i, v in AGED]
    panel.restore_saved_result({"completed": True, "pulse_result": old_format(result)}, readings)
    saved = panel.pulse_result_for_saving()  # What Save writes
    assert "estimate" not in saved  # Stays absent: the copy is rated like the original
    panel.update_test_summary(30, "Pulse", 1.0, 5.0, resistance_ohm=0.405, r_squared=0.94,
                              pulse_result=saved, samples=AGED)  # Reopened copy
    assert panel.summary_rating_item.text() == "Below cutoff"
    # Two readings only (the review's example): still rated like the original
    two = [(1.0, 7.4), (2.0, 6.8)]
    panel.restore_saved_result({"pulse_result": old_format(result)}, [])
    copy = panel.pulse_result_for_saving()
    panel.update_test_summary(30, "Pulse", 1.0, 5.0, resistance_ohm=0.6, r_squared=1.0,
                              pulse_result=old_format(result), samples=two)
    original = panel.summary_rating_item.text()
    panel.update_test_summary(30, "Pulse", 1.0, 5.0, resistance_ohm=0.6, r_squared=1.0,
                              pulse_result=copy, samples=two)
    assert panel.summary_rating_item.text() == original == "Below cutoff"
    # A new run's result keeps its estimate (possibly null)
    run_pulses(panel, Pack(resistance=0.15))
    assert "estimate" in panel.pulse_result_for_saving()
