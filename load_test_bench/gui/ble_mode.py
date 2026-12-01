"""Helpers for adapting test panels to the limited Bluetooth LE connection.

Over BLE the DL24P accepts no mode or setpoint commands, so tests can only run
at whatever current/mode is set on the device itself. Voltage cutoff and time
limit are enforced in software by ``BLEDevice``. Panels use these helpers to
hide settings that would have no effect and to block tests that need setpoint
control (load sweeps).
"""

from typing import Iterable, Optional

from PySide6.QtWidgets import QFormLayout, QGroupBox, QLabel, QMessageBox, QWidget

SETPOINT_NOTICE = (
    "Bluetooth: set current and mode on the device itself. "
    "Cutoff and time limit are enforced by the app while it stays connected."
)
SWEEP_NOTICE = (
    "Not available over Bluetooth: this test has to change the load setpoint, "
    "which the device only accepts over USB HID."
)


def ble_notice(panel: QWidget, text: str) -> QLabel:
    """Return the panel's notice label, creating it on first use (hidden)."""
    label = getattr(panel, "_ble_notice", None)
    if label is None:
        label = QLabel(text)
        label.setWordWrap(True)
        label.setStyleSheet("color: #E0A030; font-style: italic;")
        label.setVisible(False)
        panel._ble_notice = label
    return label


def find_group(panel: QWidget, title: str) -> Optional[QGroupBox]:
    for group in panel.findChildren(QGroupBox):
        if group.title() == title:
            return group
    return None


def insert_notice_in_group(panel: QWidget, title: str, text: str) -> QLabel:
    """Put the notice at the top of the panel's group box with the given title."""
    label = ble_notice(panel, text)
    if label.parent() is None:
        group = find_group(panel, title)
        if group is not None and group.layout() is not None:
            layout = group.layout()
            if isinstance(layout, QFormLayout):
                layout.insertRow(0, label)
            else:
                layout.insertWidget(0, label)
    return label


def rename_form_label(form: QFormLayout, texts: Iterable[str], new_text: str) -> None:
    """Rename the first label in ``form`` whose text is one of ``texts``."""
    texts = set(texts)
    for row in range(form.rowCount()):
        item = form.itemAt(row, QFormLayout.LabelRole)
        widget = item.widget() if item else None
        if isinstance(widget, QLabel) and widget.text() in texts:
            widget.setText(new_text)
            return


def set_sweep_panel_ble_mode(panel: QWidget, enabled: bool) -> None:
    """Block a sweep-type test panel while connected over Bluetooth."""
    panel._ble_mode = enabled
    insert_notice_in_group(panel, "Test Conditions", SWEEP_NOTICE).setVisible(enabled)
    panel.start_btn.setToolTip(SWEEP_NOTICE if enabled else "")


def block_start_if_ble(panel: QWidget) -> bool:
    """Show a message and return True if a sweep test must not start (BLE mode)."""
    if getattr(panel, "_ble_mode", False):
        QMessageBox.information(panel, "Not available over Bluetooth", SWEEP_NOTICE)
        return True
    return False
