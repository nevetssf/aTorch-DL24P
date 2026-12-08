"""Closing the main window during a test start countdown or a pulse switches the load off."""

import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
QtCore = pytest.importorskip("PySide6.QtCore")
QtCore.QStandardPaths.setTestModeEnabled(True)


class Device:
    is_connected = True

    def __init__(self, events, off_results):
        self.events = events
        self.off_results = list(off_results)

    def turn_off(self):
        self.events.append("turn_off")
        return self.off_results.pop(0) if self.off_results else True

    def turn_on(self):
        self.events.append("turn_on")
        return True

    def disconnect(self):
        self.events.append("disconnect")


def test_close_cancels_the_start_countdown_and_warns_only_if_finally_on(monkeypatch):
    from PySide6.QtWidgets import QApplication, QMessageBox
    from PySide6.QtGui import QCloseEvent
    QApplication.instance() or QApplication([])
    from load_test_bench.gui.main_window import MainWindow
    events, warnings = [], []
    monkeypatch.setattr(QMessageBox, "question", staticmethod(lambda *a, **k: QMessageBox.Yes))
    monkeypatch.setattr(QMessageBox, "critical", staticmethod(lambda *a, **k: warnings.append(a[2])))
    window = MainWindow()
    device = Device(events, [False, True])  # Panel's attempt fails, the final one works
    window.device = device
    panel = window.battery_load_panel
    panel._device = device
    panel._test_running = True  # Start pressed, countdown running
    window._bl_start_delay_timer = QtCore.QTimer(window)
    window._bl_start_delay_timer.start(1000)
    timer = window._bl_start_delay_timer
    window.closeEvent(QCloseEvent())
    assert not timer.isActive() and window._bl_start_delay_timer is None
    assert events == ["turn_off", "turn_off", "disconnect"] and "turn_on" not in events
    assert warnings == []
