"""Battery Info: max discharge can be entered in A or as a C rating."""

import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
QtCore = pytest.importorskip("PySide6.QtCore")
QtCore.QStandardPaths.setTestModeEnabled(True)


@pytest.fixture
def widget():
    from PySide6.QtWidgets import QApplication
    QApplication.instance() or QApplication([])
    from load_test_bench.gui.battery_info_widget import BatteryInfoWidget
    w = BatteryInfoWidget("Battery Info", 430)
    w.set_battery_info({"name": "pack", "technology": "LiPo", "rated_voltage": 7.4, "nominal_capacity_mah": 1500})
    return w


def enter(spin, text):
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    spin.setFocus()
    spin.lineEdit().selectAll()
    QTest.keyClicks(spin.lineEdit(), text)
    QTest.keyClick(spin.lineEdit(), Qt.Key_Return)
    return spin.value()


def test_c_rating_converted_with_capacity(widget):
    spin = widget.max_discharge_spin
    assert enter(spin, "15C") == 22.5
    assert widget.get_battery_info()["max_discharge_a"] == 22.5
    assert "15C" in spin.suffix()
    assert enter(spin, "2 c") == 3.0
    assert enter(spin, "10") == 10.0  # plain amps still work
    assert "6" in spin.suffix() and spin.suffix().endswith("C)")


def test_c_rating_needs_a_capacity(widget):
    widget.set_battery_info({"name": "x", "technology": "LiPo", "rated_voltage": 7.4, "nominal_capacity_mah": 0})
    assert enter(widget.max_discharge_spin, "15C") == 0.0
    assert widget.max_discharge_spin.suffix() == " A"
