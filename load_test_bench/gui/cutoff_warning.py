"""Warn before starting a test with a cutoff or current unsuitable for the battery."""

import math
from typing import Callable, Optional

from PySide6.QtWidgets import QCheckBox, QDoubleSpinBox, QMessageBox, QWidget

from ..automation.c_rate_check import PROTECTED_DEFAULT_MAX_A, check_c_rate, estimated_cr_current
from ..automation.plausibility import SUSPECTED_FAKE_MAX_CURRENT_A, capacity_for_limits, capacity_warning
from ..automation.cutoff_check import (
    BALANCE_CHEMISTRIES, CELL_LIMITS, check_cutoff, is_regulated, series_cells,
)


def confirm_cutoff(
    parent: QWidget,
    cutoff_spin: QDoubleSpinBox,
    battery_info: dict,
    live_voltage: Optional[Callable[[], Optional[float]]] = None,
) -> bool:
    """Check the cutoff; if it is too low, offer only the safe value or cancel.

    A cutoff that would over-discharge the cells cannot be kept. Returns True
    to continue (possibly with the suggested cutoff set in cutoff_spin),
    False to cancel the start.
    """
    measured_v = live_voltage() if live_voltage else None
    warning = check_cutoff(
        cutoff_spin.value(),
        battery_info.get("technology", ""),
        battery_info.get("rated_voltage") or 0,
        measured_v,
    )
    if warning is None:
        return True

    box = QMessageBox(parent)
    box.setIcon(QMessageBox.Warning)
    box.setWindowTitle("Voltage Cutoff Too Low")
    box.setText(warning.message + "\n\nIf the battery is not what Battery Info says, "
                "correct Technology or Rated Voltage there.")
    use_btn = box.addButton(f"Use {warning.suggested_v:.2f} V", QMessageBox.AcceptRole)
    box.addButton(QMessageBox.Cancel)
    box.setDefaultButton(use_btn)
    box.exec()

    if box.clickedButton() is use_btn:
        cutoff_spin.setValue(warning.suggested_v)
        return True
    return False


def confirm_c_rate(parent: QWidget, current_a: float, battery_info: dict, max_c_rate: float,
                   note: str = "") -> bool:
    """Block a test whose current is too high for the battery capacity.

    There is no override: returns True if the current is acceptable, otherwise
    explains why and returns False.
    """
    # An impossible capacity (fake label) must not raise the current limit
    capacity = capacity_for_limits(battery_info)
    max_discharge = battery_info.get("max_discharge_a")
    if not (isinstance(max_discharge, (int, float)) and math.isfinite(max_discharge) and max_discharge > 0):
        max_discharge = None  # Invalid metadata (e.g. edited JSON) must not bypass any limit
    if max_discharge is None and battery_info.get("protected"):
        # The protection board would switch off above its trip current
        max_discharge = PROTECTED_DEFAULT_MAX_A
        note += (f"\n\nProtected cell without a maximum discharge current: limited to "
                 f"{PROTECTED_DEFAULT_MAX_A:g} A to stay below typical protection trip currents.")
    if capacity_warning(battery_info):
        # Unverified (probably fake) label: conservative screening cap
        max_discharge = min(max_discharge or SUSPECTED_FAKE_MAX_CURRENT_A, SUSPECTED_FAKE_MAX_CURRENT_A)
    warning = check_c_rate(current_a, capacity, max_c_rate, max_discharge)
    if warning is not None and capacity_warning(battery_info):
        note += "\n\n" + capacity_warning(battery_info)
    if warning is None:
        return True

    QMessageBox.critical(
        parent, "Test Current Too High",
        warning.message + note + "\n\nThe test was not started. Use a lower current, or if "
        "Battery Info is wrong, correct the capacity or set the maximum discharge current "
        "from the datasheet.",
    )
    return False


def confirm_cr_current(
    parent: QWidget,
    resistance_ohm: float,
    battery_info: dict,
    max_c_rate: float,
    live_voltage: Optional[Callable[[], Optional[float]]] = None,
) -> bool:
    """Check the current a constant-resistance load will draw (I = V / R).

    Uses the live voltage, or else the voltage of the pack when fully charged
    (rated cells x maximum cell voltage), so the estimate errs on the high side.
    """
    voltage = live_voltage() if live_voltage else None
    source = "measured"
    if not voltage:
        technology = battery_info.get("technology", "")
        limits = CELL_LIMITS.get(technology)
        rated = battery_info.get("rated_voltage") or 0
        if limits and rated and not is_regulated(technology, rated):
            voltage = max(1, round(rated / limits.nominal_v)) * limits.max_v
        else:
            voltage = rated
        source = "fully charged"
    current = estimated_cr_current(resistance_ohm, voltage)
    if current is None:
        # Missing data must not count as safe
        QMessageBox.critical(
            parent, "Test Current Unknown",
            "The current of this constant-resistance test cannot be estimated: the battery "
            "voltage is unknown (device not connected and no Rated Voltage in Battery Info).\n\n"
            "The test was not started. Connect the device or enter the Rated Voltage.",
        )
        return False
    note = (f"\n\nThe current is estimated for constant resistance: {voltage:.2f} V ({source}) "
            f"/ {resistance_ohm:g} Ω.")
    return confirm_c_rate(parent, current, battery_info, max_c_rate, note)


# "Don't ask again" for the balance reminder lasts until the app is closed
_balance_reminder_off = False


def confirm_balanced(
    parent: QWidget,
    battery_info: dict,
    live_voltage: Optional[Callable[[], Optional[float]]] = None,
) -> bool:
    """Remind to check the cell balance of a multi-cell lithium pack before a test.

    The DL24P only sees the pack voltage, so one weak or low cell can go below
    its safe voltage before the pack reaches the cutoff. Returns False if the
    user cancels.
    """
    global _balance_reminder_off
    technology = battery_info.get("technology", "")
    if _balance_reminder_off or technology not in BALANCE_CHEMISTRIES:
        return True
    measured_v = live_voltage() if live_voltage else None
    cells = series_cells(technology, battery_info.get("rated_voltage") or 0, measured_v)
    if cells < 2:
        return True

    box = QMessageBox(parent)
    box.setIcon(QMessageBox.Question)
    box.setWindowTitle("Check Cell Balance")
    box.setText(
        f"This is a {cells}S {technology} pack. The DL24P only measures the whole pack, so an "
        "unbalanced or weak cell can be discharged below its safe voltage before the pack "
        "reaches the cutoff.\n\n"
        "Before testing, check the cell voltages (e.g. with a balance checker on the balance "
        "lead) and balance-charge the pack if they differ by more than about 0.05 V."
    )
    start_btn = box.addButton("Balanced, Start", QMessageBox.AcceptRole)
    box.addButton(QMessageBox.Cancel)
    box.setDefaultButton(start_btn)
    dont_ask = QCheckBox("Don't remind me again until the app is closed")
    box.setCheckBox(dont_ask)
    box.exec()
    if box.clickedButton() is not start_btn:
        return False
    if dont_ask.isChecked():
        _balance_reminder_off = True
    return True


def confirm_ble_current(parent: QWidget, battery_info: dict, max_c_rate: float) -> bool:
    """Over Bluetooth the app cannot set or check the load current: ask the user to confirm
    that the current set on the device is within the battery's limit."""
    capacity = capacity_for_limits(battery_info)
    max_discharge = battery_info.get("max_discharge_a")
    if not (isinstance(max_discharge, (int, float)) and math.isfinite(max_discharge) and max_discharge > 0):
        max_discharge = None
    if max_discharge is None and battery_info.get("protected"):
        max_discharge = PROTECTED_DEFAULT_MAX_A
    if capacity_warning(battery_info):
        max_discharge = min(max_discharge or SUSPECTED_FAKE_MAX_CURRENT_A, SUSPECTED_FAKE_MAX_CURRENT_A)
    limits = [x for x in (max_discharge, capacity and max_c_rate * capacity / 1000) if x]
    limit_text = (f"at most {min(limits):.2f} A" if limits
                  else "within the battery's limit (capacity and maximum discharge current are not set)")
    box = QMessageBox(parent)
    box.setIcon(QMessageBox.Warning)
    box.setWindowTitle("Current Not Checked (Bluetooth)")
    box.setText(
        "Over Bluetooth the app cannot set or check the load current: the test runs with the "
        "current set on the device itself.\n\n"
        f"Make sure it is set to {limit_text}."
    )
    start_btn = box.addButton("Current Is Set, Start", QMessageBox.AcceptRole)
    cancel_btn = box.addButton(QMessageBox.Cancel)
    box.setDefaultButton(cancel_btn)
    box.exec()
    return box.clickedButton() is start_btn
