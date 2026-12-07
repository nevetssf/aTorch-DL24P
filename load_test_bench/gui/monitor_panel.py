"""Monitor panel: log voltage and the external probe temperature with the load off."""

import json
import time
from datetime import datetime
from typing import List, Optional, Tuple

from PySide6.QtCore import Signal
from PySide6.QtWidgets import (
    QCheckBox, QDoubleSpinBox, QFormLayout, QGroupBox, QHBoxLayout, QLabel, QLineEdit,
    QPushButton, QSpinBox, QVBoxLayout, QWidget,
)

from ..automation.event_command import TEMP_LIMIT, VOLTAGE_REACHED
from ..automation.monitor import (
    DEFAULT_FULL_VOLTAGE_V, DEFAULT_TEMP_LIMIT_C, MAX_TEMP_LIMIT_C, MIN_TEMP_LIMIT_C, MonitorWatch,
)
from ..automation.temp_cutoff import probe_connected

EVENT_LABELS = {TEMP_LIMIT: "Temperature limit", VOLTAGE_REACHED: "Voltage reached"}


class MonitorPanel(QWidget):
    """Start/Stop of a monitor run; MainWindow logs and feeds each status to update_status()."""

    start_requested = Signal()
    stop_requested = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        from ..config import get_data_dir
        self._session_file = get_data_dir() / "sessions" / "monitor_session.json"
        self._loading_settings = False
        self.running = False
        self.watch: Optional[MonitorWatch] = None
        self.events: List[dict] = []
        self._started_at = 0.0
        self._setup_ui()
        self._load_session()
        self._connect_save_signals()

    def _setup_ui(self) -> None:
        layout = QHBoxLayout(self)

        settings_group = QGroupBox("Monitor")
        form = QFormLayout(settings_group)
        self.name_edit = QLineEdit()
        self.name_edit.setPlaceholderText("e.g. Aurora 2S on the charger")
        form.addRow("Name", self.name_edit)

        self.temp_check = QCheckBox("Event at")
        self.temp_check.setChecked(True)
        self.temp_spin = QSpinBox()
        self.temp_spin.setRange(MIN_TEMP_LIMIT_C, MAX_TEMP_LIMIT_C)
        self.temp_spin.setValue(DEFAULT_TEMP_LIMIT_C)
        self.temp_spin.setSuffix(" °C")
        self.temp_spin.setToolTip("Li-ion/LiPo cells are typically charged up to 45 °C")
        self.temp_check.toggled.connect(self.temp_spin.setEnabled)
        row = QHBoxLayout()
        row.addWidget(self.temp_check)
        row.addWidget(self.temp_spin)
        row.addStretch()
        form.addRow("Ext. temperature", row)

        self.voltage_check = QCheckBox("Event at")
        self.voltage_spin = QDoubleSpinBox()
        self.voltage_spin.setRange(0.5, 200.0)
        self.voltage_spin.setDecimals(2)
        self.voltage_spin.setSingleStep(0.05)
        self.voltage_spin.setValue(DEFAULT_FULL_VOLTAGE_V)
        self.voltage_spin.setSuffix(" V")
        self.voltage_spin.setToolTip(
            "A CC/CV charger reaches the full voltage at the start of its CV phase, before the\n"
            "battery is full: use it as a notice, not as the end of charging.")
        self.voltage_spin.setEnabled(False)
        self.voltage_check.toggled.connect(self.voltage_spin.setEnabled)
        row = QHBoxLayout()
        row.addWidget(self.voltage_check)
        row.addWidget(self.voltage_spin)
        row.addStretch()
        form.addRow("Voltage", row)

        help_label = QLabel(
            "Logs voltage and the external probe temperature with the load off, e.g. a battery on a "
            "charger (the DL24P cannot measure the charging current). Each event fires once: it "
            "notifies you and runs the event command from Settings → Testing → Safety (e.g. to "
            "switch off a smart plug). Only works while the app runs and is connected.")
        help_label.setWordWrap(True)
        help_label.setStyleSheet("color: gray;")
        form.addRow(help_label)

        self.start_btn = QPushButton("Start")
        self.start_btn.clicked.connect(self._on_start_clicked)
        form.addRow(self.start_btn)
        layout.addWidget(settings_group, 1)

        status_group = QGroupBox("Status")
        status_form = QFormLayout(status_group)
        self.status_label = QLabel("Stopped")
        self.elapsed_label = QLabel("--")
        self.voltage_label = QLabel("--")
        self.temp_label = QLabel("--")
        self.max_temp_label = QLabel("--")
        self.events_label = QLabel("--")
        self.events_label.setWordWrap(True)
        status_form.addRow("Status", self.status_label)
        status_form.addRow("Elapsed", self.elapsed_label)
        status_form.addRow("Voltage", self.voltage_label)
        status_form.addRow("Ext. temperature", self.temp_label)
        status_form.addRow("Max temperature", self.max_temp_label)
        status_form.addRow("Events", self.events_label)
        layout.addWidget(status_group, 1)

    # --- Run ---

    def _on_start_clicked(self) -> None:
        if self.running:
            self.stop_requested.emit()
        else:
            self.start_requested.emit()

    def temp_limit_c(self) -> Optional[int]:
        return self.temp_spin.value() if self.temp_check.isChecked() else None

    def voltage_limit_v(self) -> Optional[float]:
        return self.voltage_spin.value() if self.voltage_check.isChecked() else None

    def set_running(self, running: bool) -> None:
        self.running = running
        if running:
            self.watch = MonitorWatch(self.temp_limit_c(), self.voltage_limit_v())
            self.events = []
            self._started_at = time.monotonic()
            for label in (self.elapsed_label, self.voltage_label, self.temp_label, self.max_temp_label,
                          self.events_label):
                label.setText("--")
            self.status_label.setText("Monitoring (load off)")
            self.status_label.setStyleSheet("color: blue; font-weight: bold;")
        else:
            self.status_label.setText("Stopped")
            self.status_label.setStyleSheet("")
        self.start_btn.setText("Stop" if running else "Start")
        self.set_inputs_enabled(not running)

    def set_inputs_enabled(self, enabled: bool) -> None:
        enabled = enabled and not self.running
        for w in (self.name_edit, self.temp_check, self.voltage_check):
            w.setEnabled(enabled)
        self.temp_spin.setEnabled(enabled and self.temp_check.isChecked())
        self.voltage_spin.setEnabled(enabled and self.voltage_check.isChecked())

    def update_status(self, status) -> List[Tuple[str, dict]]:
        """One valid status while running: the events that fire now."""
        if not self.running or self.watch is None:
            return []
        temp = getattr(status, "ext_temp_c", None)
        voltage = getattr(status, "voltage_v", None)
        elapsed = int(time.monotonic() - self._started_at)
        self.elapsed_label.setText(f"{elapsed // 3600}h {elapsed % 3600 // 60:02d}m {elapsed % 60:02d}s")
        self.voltage_label.setText(f"{voltage:.3f} V" if voltage is not None else "--")
        self.temp_label.setText(f"{temp:.1f} °C" if probe_connected(temp) else "no probe")
        events = self.watch.update(temp, voltage)
        if self.watch.max_temp_c is not None:
            self.max_temp_label.setText(f"{self.watch.max_temp_c:.1f} °C")
        for event, values in events:
            self.events.append({"event": event, "time": datetime.now().isoformat(timespec="seconds"),
                                **{k: v for k, v in values.items() if v is not None}})
        if events:
            self.events_label.setText(", ".join(
                f"{EVENT_LABELS.get(e['event'], e['event'])} ({e['time'][11:16]})" for e in self.events))
            self.status_label.setText("Monitoring - event fired")
            self.status_label.setStyleSheet("color: red; font-weight: bold;")
        return events

    # --- Saving ---

    def get_test_config(self) -> dict:
        return {"temp_limit_c": self.temp_limit_c(), "voltage_limit_v": self.voltage_limit_v()}

    def get_info(self) -> dict:
        return {"name": self.name_edit.text().strip()}

    def summary_extra(self) -> dict:
        extra = {"events": list(self.events)}
        if self.watch is not None and self.watch.max_temp_c is not None:
            extra["max_temp_c"] = self.watch.max_temp_c
        return extra

    def generate_test_filename(self) -> str:
        name = self.name_edit.text().strip() or "Monitor"
        safe = "".join(c if c.isalnum() or c == "-" else "-" for c in name).strip("-") or "Monitor"
        return f"Monitor_{safe}_{datetime.now():%Y%m%d_%H%M%S}.json"

    def load_saved(self, data: dict) -> None:
        """Show a saved run (History) in the status, without changing the settings of the next run."""
        if self.running:
            return
        config = data.get("test_config", {}) or {}
        summary = data.get("summary", {}) or {}
        name = (data.get("battery_info", {}) or {}).get("name") or "Monitor"
        limits = []
        if isinstance(config.get("temp_limit_c"), (int, float)):
            limits.append(f"{config['temp_limit_c']:g} °C")
        if isinstance(config.get("voltage_limit_v"), (int, float)):
            limits.append(f"{config['voltage_limit_v']:g} V")
        self.status_label.setText(f"Saved run: {name}" + (f" (events at {', '.join(limits)})" if limits else ""))
        self.status_label.setStyleSheet("")
        for label in (self.elapsed_label, self.voltage_label, self.temp_label):
            label.setText("--")
        events = summary.get("events") or []
        self.events_label.setText(", ".join(
            EVENT_LABELS.get(e.get("event"), str(e.get("event"))) for e in events if isinstance(e, dict)) or "--")
        max_temp = summary.get("max_temp_c")
        self.max_temp_label.setText(f"{max_temp:.1f} °C" if isinstance(max_temp, (int, float)) else "--")

    # --- Session persistence ---

    def _connect_save_signals(self) -> None:
        self.name_edit.textChanged.connect(self._on_settings_changed)
        self.temp_check.toggled.connect(self._on_settings_changed)
        self.temp_spin.valueChanged.connect(self._on_settings_changed)
        self.voltage_check.toggled.connect(self._on_settings_changed)
        self.voltage_spin.valueChanged.connect(self._on_settings_changed)

    def _on_settings_changed(self, *_) -> None:
        if not self._loading_settings:
            self._save_session()

    def _save_session(self) -> None:
        settings = {"name": self.name_edit.text(),
                    "temp_enabled": self.temp_check.isChecked(), "temp_limit_c": self.temp_spin.value(),
                    "voltage_enabled": self.voltage_check.isChecked(),
                    "voltage_limit_v": self.voltage_spin.value()}
        try:
            self._session_file.parent.mkdir(parents=True, exist_ok=True)
            with open(self._session_file, "w") as f:
                json.dump(settings, f, indent=2)
        except Exception as e:
            print(f"ERROR saving monitor session: {e}")

    def _load_session(self) -> None:
        if not self._session_file.exists():
            return
        self._loading_settings = True
        try:
            with open(self._session_file) as f:
                s = json.load(f)
            self.name_edit.setText(s.get("name", ""))
            self.temp_check.setChecked(bool(s.get("temp_enabled", True)))
            self.temp_spin.setValue(int(s.get("temp_limit_c", DEFAULT_TEMP_LIMIT_C)))
            self.voltage_check.setChecked(bool(s.get("voltage_enabled", False)))
            self.voltage_spin.setValue(float(s.get("voltage_limit_v", DEFAULT_FULL_VOLTAGE_V)))
            self.set_inputs_enabled(True)
        except Exception as e:
            print(f"ERROR loading monitor session: {e}")
        finally:
            self._loading_settings = False
