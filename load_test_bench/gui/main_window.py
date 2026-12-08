"""Main application window."""

import csv
import json
import subprocess
import sys
from datetime import datetime
from pathlib import Path
import time
from typing import Optional
from PySide6.QtWidgets import (
    QMainWindow,
    QWidget,
    QVBoxLayout,
    QHBoxLayout,
    QSplitter,
    QMenuBar,
    QMenu,
    QStatusBar,
    QMessageBox,
    QFileDialog,
    QTabWidget,
    QLabel,
    QDialog,
    QPushButton,
    QSystemTrayIcon,
    QGroupBox,
)
from PySide6.QtCore import Qt, QTimer, QUrl, Signal, Slot, QThread, QEventLoop
from PySide6.QtGui import QAction, QCloseEvent, QDesktopServices, QIcon

from ..protocol.device import Device, USBHIDDevice, DeviceError
from ..protocol.ble_device import BLEDevice
from ..protocol.atorch_protocol import DeviceStatus
from .control_panel import ConnectionType
from ..data.database import Database
from ..data.models import TestSession, Reading, active_seconds
from ..automation.cutoff_check import check_cutoff
from ..automation.temp_cutoff import DEFAULT_LIMIT_C, TempCutoff, clamp_limit, probe_connected
from ..automation.temp_compensation import battery_temperature, loaded_temperature
from ..automation.hppc import BASE as HPPC_BASE, PULSE as HPPC_PULSE, HppcRunner
from ..automation.rate_capacity import RatePlan
from ..automation.battery_history import reached_cutoff
from ..automation.load_profile import ProfileRunner
from ..automation.pulse_test import TEMPERATURE
from ..automation.event_command import TEMP_CUTOFF, TEMP_LIMIT, VOLTAGE_REACHED, run_command_async
from ..automation.resistance_rating import current_levels, step_resistances
from ..automation.c_rate_check import MAX_C_RATE_DISCHARGE, estimated_cr_current, check_c_rate
from ..automation.plausibility import capacity_for_limits

# A live reading older than this is not used for the safety checks
LIVE_VOLTAGE_MAX_AGE_S = 3.0
from ..data.export import export_csv, export_json, export_excel
from ..automation.test_runner import TestRunner, TestProgress
from ..config import get_data_dir
from ..alerts.notifier import Notifier
from ..alerts.conditions import (
    VoltageAlert,
    TemperatureAlert,
    TestCompleteAlert,
)

from .control_panel import ControlPanel
from .plot_panel import PlotPanel
from .status_panel import StatusPanel
from .battery_capacity_panel import BatteryCapacityPanel
from .history_panel import HistoryPanel
from .settings_dialog import SettingsDialog, DeviceSettingsDialog
from .debug_window import DebugWindow
from .database_dialog import DatabaseDialog
from .battery_load_panel import BatteryLoadPanel
from .power_bank_panel import PowerBankPanel
from .charger_panel import ChargerPanel
from .battery_charger_panel import BatteryChargerPanel
from .monitor_panel import MonitorPanel
from .battery_history_dialog import BatteryHistoryDialog
from .cell_matching_dialog import CellMatchingDialog


class MainWindow(QMainWindow):
    """Main application window for DL24P control."""

    status_updated = Signal(DeviceStatus)
    connection_changed = Signal(bool)
    test_progress = Signal(TestProgress)
    debug_message = Signal(str, str, bytes)  # event_type, message, data
    error_occurred = Signal(str)  # error message
    ble_link_changed = Signal(bool)  # Bluetooth link lost (False) / restored (True)
    prepare_needed = Signal()  # device needs USB prepare (no response detected)
    event_command_finished = Signal(str, object, str)  # event, exit code (None = timed out), output

    # Bottom tabs when only their index was saved (automation_tab_index without automation_tab_name)
    LEGACY_TAB_NAMES = ("Battery Capacity", "Power Bank Capacity", "Battery Load", "Charger Load",
                        "Battery Charger Output", "History")

    DEBUG_LOG_FILE = str(Path(__file__).resolve().parent.parent.parent / "debug.log")

    def __init__(self):
        super().__init__()

        data_dir = str(get_data_dir())
        self.setWindowTitle(f"Load Test Bench — {data_dir}")
        self.setWindowFilePath(data_dir)
        self.setMinimumSize(1200, 947)

        # Clear debug log file on startup
        with open(self.DEBUG_LOG_FILE, 'w') as f:
            f.write(f"=== Debug log started {datetime.now().isoformat()} ===\n")

        # Background debug file writer to avoid blocking main thread
        import queue
        import threading
        self._debug_queue = queue.Queue(maxsize=1000)  # Drop messages if queue fills
        self._debug_writer_running = True
        self._debug_writer_thread = threading.Thread(target=self._debug_file_writer, daemon=True)
        self._debug_writer_thread.start()

        # Background database writer to avoid blocking main thread with commits
        self._db_queue = queue.Queue(maxsize=10000)  # Large queue for readings
        self._db_writer_running = True
        self._db_writer_thread = threading.Thread(target=self._database_writer, daemon=True)
        self._db_writer_thread.start()

        # Core components
        self.device = None  # Created on connect based on type
        self._serial_device = Device()  # Serial device instance
        self._hid_device = USBHIDDevice() if USBHIDDevice.is_available() else None
        self._ble_device = BLEDevice() if BLEDevice.is_available() else None
        self.database = Database()
        self.test_runner = None  # Created after device selection
        self._test_viewer_process = None  # Track Test Viewer process
        self.notifier = Notifier()

        # Debug window
        self.debug_window = DebugWindow(self)
        self.debug_message.connect(self._on_debug_message)
        self.debug_window.send_raw_command.connect(self._send_raw_command)

        # Current session for manual logging
        self._current_session: Optional[TestSession] = None
        self._last_completed_session: Optional[TestSession] = None  # Keep last session for export
        self._manual_logging = False   # Controlled by log switch (user-only)
        self._test_logging = False     # Controlled by test start/stop handlers
        self._logging_start_time: Optional[datetime] = None  # Track when logging started
        self._start_delay_timer: Optional[QTimer] = None  # Timer for start delay countdown
        self._pb_start_delay_timer: Optional[QTimer] = None  # Timer for power bank start delay
        self._sample_interval = 1.0  # Sample interval in seconds (default 1s)
        self._last_log_time: Optional[float] = None  # Timestamp of last logged reading
        # Limit accumulated readings to last 48 hours at 1 Hz = 172,800 max
        # This prevents unbounded growth during long tests
        from collections import deque
        self._accumulated_readings: deque = deque(maxlen=172800)  # Bounded to 48 hours
        self._prev_load_on = False  # Track previous load state for cutoff detection
        self._pb_auto_voltage_frozen = False  # Stop live voltage updates once auto-detected
        self._load_off_count = 0  # Consecutive polls with load off during logging
        self._usb_prepare_done = False  # Prevents re-triggering USB prepare after success
        self._load_off_abort_threshold = 3  # Abort after N consecutive load-off polls
        self._last_autosave_time: Optional[datetime] = None  # Track last periodic auto-save
        self._autosave_interval = 30  # Auto-save every 30 seconds during test
        self._last_db_commit_time: Optional[datetime] = None  # Track last database commit
        self._db_commit_interval = 10  # Commit database every 10 seconds
        self._processing_status = False  # Flag to prevent signal queue buildup
        self._awaiting_first_status = False  # True after connect, cleared on first response
        self._last_device_voltage = None  # Last voltage reading from device
        self._notification_settings = self._load_notification_settings()
        self._ext_temp_cutoff = TempCutoff(self._notification_settings.get("ext_temp_cutoff_c", DEFAULT_LIMIT_C))
        self._monitor_running = False  # Monitor tab: logging with the load off
        self._monitor_load_warned = False
        self._hppc = None  # Resistance check of the running capacity test
        self._hppc_config_used = None  # Its settings, saved with the results
        self._rate_plan = None  # Rate steps of the running (or last) capacity test
        self._rate_resting = False  # Load off between rate steps on purpose
        self._rate_rest_timer = None
        self._forced_off = False  # The app switched the load off to end the test (not a cutoff)
        self._rate_config_used = None  # Rate settings the test ran with, saved with the results
        self._profile = None  # Load profile of the running capacity test
        self._profile_loops = None  # Its completed repetitions (kept for saving after the end)
        self._profile_config_used = None

        # Setup
        self._setup_alerts()
        self._setup_callbacks()
        self._create_ui()
        self._create_menus()
        self._create_system_tray()
        self._create_statusbar()

        # Load and apply tooltip preference
        tooltips_enabled = self._load_tooltip_preference()
        self.tooltips_action.setChecked(tooltips_enabled)
        if not tooltips_enabled:
            self._set_tooltips_enabled(False)

        # Restore automation panel state (selected tab, collapsed)
        self._restore_automation_panel_state()

        # Sync battery info on startup to ensure both panels start with same data
        # Use whichever panel's session file was modified most recently
        self._sync_battery_info_on_startup()

        # Update main group title from detected device
        self._update_main_group_title()

        # Update notification icons from saved settings
        self._update_notification_icons()

        # Update timer
        self._update_timer = QTimer(self)
        self._update_timer.timeout.connect(self._on_timer)
        self._update_timer.start(100)  # 10 Hz UI updates

    def _setup_alerts(self) -> None:
        """Configure default alert conditions."""
        self.notifier.add_condition(TemperatureAlert(threshold=70))
        self.notifier.add_condition(TestCompleteAlert())

    def _update_test_complete_alert_state(self, logging_active: bool) -> None:
        """Update the TestCompleteAlert with the current logging state.

        Args:
            logging_active: True if test/logging is active, False otherwise
        """
        alert = self.notifier.get_condition(TestCompleteAlert)
        if alert:
            if logging_active:
                alert.reset()  # Clear stale _was_on state so load-off during start delay doesn't trigger
            alert.set_logging_active(logging_active)

    def _disable_controls_during_test(self) -> None:
        """Disable UI controls that shouldn't be changed during a test."""
        # Disable mode selection buttons
        self.control_panel.cc_btn.setEnabled(False)
        self.control_panel.cp_btn.setEnabled(False)
        self.control_panel.cv_btn.setEnabled(False)
        self.control_panel.cr_btn.setEnabled(False)

        # Disable parameter spinboxes
        self.control_panel.current_spin.setEnabled(False)
        self.control_panel.power_spin.setEnabled(False)
        self.control_panel.voltage_spin.setEnabled(False)
        self.control_panel.resistance_spin.setEnabled(False)
        self.control_panel.cutoff_spin.setEnabled(False)
        self.control_panel.discharge_hours_spin.setEnabled(False)
        self.control_panel.discharge_mins_spin.setEnabled(False)

        # Disable Set buttons
        self.control_panel.set_current_btn.setEnabled(False)
        self.control_panel.set_power_btn.setEnabled(False)
        self.control_panel.set_voltage_btn.setEnabled(False)
        self.control_panel.set_resistance_btn.setEnabled(False)
        self.control_panel.set_cutoff_btn.setEnabled(False)
        self.control_panel.set_discharge_btn.setEnabled(False)

        # Disable preset current buttons (0.1A, 0.2A, 0.5A, 1.0A)
        for i in range(self.control_panel.preset_btns.count()):
            widget = self.control_panel.preset_btns.itemAt(i).widget()
            if widget:
                widget.setEnabled(False)

        # Disable sample time control during test (log switch stays user-controllable)
        self.status_panel.sample_time_combo.setEnabled(False)


        # Disable all test panel tabs except the current one
        current_tab = self.bottom_tabs.currentIndex()
        for i in range(self.bottom_tabs.count()):
            if i != current_tab:
                self.bottom_tabs.setTabEnabled(i, False)

        # Disable input fields on the active test panel
        current_widget = self.bottom_tabs.currentWidget()
        if hasattr(current_widget, 'set_inputs_enabled'):
            current_widget.set_inputs_enabled(False)

    def _enable_controls_after_test(self) -> None:
        """Re-enable UI controls after a test completes."""
        # Re-enable mode selection buttons (if connected)
        if self.device and self.device.is_connected:
            self.control_panel.cc_btn.setEnabled(True)
            self.control_panel.cp_btn.setEnabled(True)
            self.control_panel.cv_btn.setEnabled(True)
            self.control_panel.cr_btn.setEnabled(True)

            # Re-enable shared controls (cutoff, discharge time)
            self.control_panel.cutoff_spin.setEnabled(True)
            self.control_panel.set_cutoff_btn.setEnabled(True)
            self.control_panel.discharge_hours_spin.setEnabled(True)
            self.control_panel.discharge_mins_spin.setEnabled(True)
            self.control_panel.set_discharge_btn.setEnabled(True)

            # Re-enable mode-specific inputs based on current mode
            self.control_panel._update_mode_controls()

            # Re-enable sample time control
            self.status_panel.sample_time_combo.setEnabled(True)


        # Re-enable test panel tabs (except WIP tabs which stay disabled)
        for i in range(self.bottom_tabs.count()):
            if i not in self._wip_tab_indices:
                self.bottom_tabs.setTabEnabled(i, True)

        # Re-enable input fields on all test panels
        for panel in [self.battery_capacity_panel, self.battery_load_panel,
                      self.battery_charger_panel,
                      self.charger_panel, self.power_bank_panel, self.monitor_panel]:
            if hasattr(panel, 'set_inputs_enabled'):
                panel.set_inputs_enabled(True)

        # Bluetooth: mode buttons and sweep-test tabs stay unavailable
        if self.control_panel.connection_type == ConnectionType.BLE:
            for btn in (self.control_panel.cc_btn, self.control_panel.cp_btn,
                        self.control_panel.cv_btn, self.control_panel.cr_btn):
                btn.setEnabled(False)
            for panel in (self.battery_load_panel, self.charger_panel, self.battery_charger_panel):
                idx = self.bottom_tabs.indexOf(panel)
                if idx >= 0:
                    self.bottom_tabs.setTabEnabled(idx, False)

    def _send_notification(self, title: str, message: str, event: str = "ended") -> str:
        """Send notifications via configured channels (macOS, ntfy, Pushover).

        Args:
            title: Notification title
            message: Notification body
            event: Event type — "started", "ended", or "aborted". Push notifications
                   (ntfy/Pushover) are only sent if the corresponding checkbox is enabled.
                   "safety" (temperature cutoff, Monitor events) has no checkbox: always sent.
                   macOS desktop notification always fires.

        Returns:
            Description of what was sent, e.g. "Sent push to ntfy, Pushover" or "Push disabled for started".
        """
        import threading

        ns = self._notification_settings

        # Check if this event type is enabled for notifications
        event_key = f"notify_test_{event}"
        if not ns.get(event_key, True):
            return f"Notifications disabled for {event}"

        # Send macOS desktop notification (local, lightweight)
        try:
            subprocess.Popen([
                "osascript", "-e",
                f'display notification "{message}" with title "{title}"'
            ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception:
            pass

        push_targets = []

        # ntfy
        if ns.get("ntfy_enabled") and ns.get("ntfy_topic"):
            push_targets.append("ntfy")
            def _send_ntfy():
                try:
                    import urllib.request
                    server = ns.get("ntfy_server", "https://ntfy.sh").rstrip("/")
                    url = f"{server}/{ns['ntfy_topic']}"
                    req = urllib.request.Request(url, data=message.encode(), method="POST")
                    req.add_header("Title", title)
                    urllib.request.urlopen(req, timeout=10)
                except Exception:
                    pass
            threading.Thread(target=_send_ntfy, daemon=True).start()

        # Pushover
        if ns.get("pushover_enabled") and ns.get("pushover_user_key") and ns.get("pushover_app_token"):
            push_targets.append("Pushover")
            def _send_pushover():
                try:
                    import urllib.request
                    import urllib.parse
                    data = urllib.parse.urlencode({
                        "token": ns["pushover_app_token"],
                        "user": ns["pushover_user_key"],
                        "title": title,
                        "message": message,
                    }).encode()
                    req = urllib.request.Request("https://api.pushover.net/1/messages.json",
                                                 data=data, method="POST")
                    urllib.request.urlopen(req, timeout=10)
                except Exception:
                    pass
            threading.Thread(target=_send_pushover, daemon=True).start()

        if push_targets:
            return f"Sent push to {', '.join(push_targets)}"
        return "No push service configured"

    def _setup_callbacks(self) -> None:
        """Setup device callbacks (called when device is created)."""
        # Callbacks are set when connecting to a device
        pass

    def _setup_device_callbacks(self, device) -> None:
        """Setup callbacks for a specific device."""
        device.set_status_callback(self._on_device_status)
        device.set_error_callback(self._on_device_error)
        device.set_debug_callback(self._on_device_debug)
        if hasattr(device, 'set_prepare_callback'):
            device.set_prepare_callback(self._on_prepare_needed)
        if hasattr(device, 'set_connection_callback'):
            device.set_connection_callback(self.ble_link_changed.emit)

    def _create_ui(self) -> None:
        """Create the main UI layout."""
        central = QWidget()
        self.setCentralWidget(central)

        main_layout = QVBoxLayout(central)
        main_layout.setContentsMargins(8, 8, 8, 8)
        main_layout.setSpacing(8)

        # Main content splitter (horizontal)
        splitter = QSplitter(Qt.Horizontal)

        # Left panel: Controls (use serial device as placeholder, actual device set on connect)
        self.control_panel = ControlPanel(self._serial_device, None)
        self.control_panel.setMaximumWidth(300)
        splitter.addWidget(self.control_panel)

        # Center: Plots
        # Match plot capacity to accumulated_readings (48 hours at 1Hz)
        self.plot_panel = PlotPanel(max_points=172800)
        splitter.addWidget(self.plot_panel)

        # Right panel: Status
        self.status_panel = StatusPanel()
        self.status_panel.setMaximumWidth(250)
        splitter.addWidget(self.status_panel)

        splitter.setSizes([250, 700, 250])
        from PySide6.QtWidgets import QSizePolicy
        splitter.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        # Main panel group box (title updated on connect with device name)
        self.main_group = QGroupBox("Main")
        self.main_group.setMinimumHeight(340)
        main_group_layout = QVBoxLayout(self.main_group)
        main_group_layout.setContentsMargins(4, 4, 4, 4)
        main_group_layout.addWidget(splitter)
        main_layout.addWidget(self.main_group, stretch=1)

        # Bottom section: Collapsible Test Automation with tabs
        from PySide6.QtWidgets import QToolButton, QFrame

        # Header with collapse toggle
        header_layout = QHBoxLayout()
        header_layout.setContentsMargins(0, 0, 0, 0)
        header_layout.setSpacing(4)

        self.battery_capacity_toggle = QToolButton()
        self.battery_capacity_toggle.setArrowType(Qt.DownArrow)
        self.battery_capacity_toggle.setCheckable(True)
        self.battery_capacity_toggle.setChecked(True)
        self.battery_capacity_toggle.setStyleSheet("QToolButton { border: none; }")
        self.battery_capacity_toggle.clicked.connect(self._toggle_battery_capacity_panel)
        header_layout.addWidget(self.battery_capacity_toggle)

        automation_label = QLabel("Test Automation")
        automation_label.setStyleSheet("font-weight: bold;")
        header_layout.addWidget(automation_label)
        header_layout.addStretch()

        # Notification indicator buttons
        notif_inactive_style = (
            "QPushButton { font-size: 10px; font-weight: bold; color: #888; "
            "border: 1px solid #888; border-radius: 3px; padding: 1px 4px; }"
            "QPushButton:hover { background: rgba(128,128,128,0.15); }"
        )
        self.ntfy_btn = QPushButton("ntfy")
        self.ntfy_btn.setFlat(True)
        self.ntfy_btn.setCursor(Qt.PointingHandCursor)
        self.ntfy_btn.setFixedHeight(20)
        self.ntfy_btn.setStyleSheet(notif_inactive_style)
        self.ntfy_btn.setToolTip(
            "ntfy push notifications\n\n"
            "Sends push notifications to your phone via ntfy.sh\n"
            "when a test completes or is aborted.\n\n"
            "Setup: Enter your ntfy topic in Settings > Notifications.\n"
            "Grey = disabled, Green = active.\n"
            "Click to open notification settings."
        )
        self.ntfy_btn.clicked.connect(self._show_notification_settings)
        header_layout.addWidget(self.ntfy_btn)

        self.pushover_btn = QPushButton("Pushover")
        self.pushover_btn.setFlat(True)
        self.pushover_btn.setCursor(Qt.PointingHandCursor)
        self.pushover_btn.setFixedHeight(20)
        self.pushover_btn.setStyleSheet(notif_inactive_style)
        self.pushover_btn.setToolTip(
            "Pushover push notifications\n\n"
            "Sends push notifications to your phone via Pushover\n"
            "when a test completes or is aborted.\n\n"
            "Setup: Enter your User Key in Settings > Notifications.\n"
            "Grey = disabled, Green = active.\n"
            "Click to open notification settings."
        )
        self.pushover_btn.clicked.connect(self._show_notification_settings)
        header_layout.addWidget(self.pushover_btn)

        main_layout.addLayout(header_layout)

        # Content frame for tabs
        self.automation_content = QFrame()
        automation_content_layout = QVBoxLayout(self.automation_content)
        automation_content_layout.setContentsMargins(0, 4, 0, 0)

        self.bottom_tabs = QTabWidget()

        self.battery_capacity_panel = BatteryCapacityPanel(None, self.database)  # test_runner set on connect
        cap_idx = self.bottom_tabs.addTab(self.battery_capacity_panel, "Battery Capacity")
        self.bottom_tabs.setTabToolTip(cap_idx, "Discharge test to measure battery capacity (mAh/Wh)")

        self.power_bank_panel = PowerBankPanel(None, self.database)  # test_runner set on connect
        self.bottom_tabs.addTab(self.power_bank_panel, "Power Bank Capacity")

        self.battery_load_panel = BatteryLoadPanel()
        load_idx = self.bottom_tabs.addTab(self.battery_load_panel, "Battery Load")
        self.bottom_tabs.setTabToolTip(load_idx, "Sweep current/power/resistance to characterize battery load response")

        self.charger_panel = ChargerPanel()
        self.bottom_tabs.addTab(self.charger_panel, "Charger Load")

        self.battery_charger_panel = BatteryChargerPanel()
        charger_idx = self.bottom_tabs.addTab(self.battery_charger_panel, "Battery Charger Output")
        self.bottom_tabs.setTabToolTip(charger_idx, "Monitor and log battery charging sessions")

        self.monitor_panel = MonitorPanel()
        monitor_idx = self.bottom_tabs.addTab(self.monitor_panel, "Monitor")
        self.bottom_tabs.setTabToolTip(
            monitor_idx, "Log voltage and the external temperature with the load off (e.g. a battery on a charger)")
        self.monitor_panel.start_requested.connect(self._on_monitor_start)
        self.monitor_panel.stop_requested.connect(self._on_monitor_stop)
        self.event_command_finished.connect(self._on_event_command_finished)

        # Track WIP tabs so they stay disabled at all times
        self._wip_tab_indices = set()

        self.history_panel = HistoryPanel(self.database)
        self.history_panel.json_file_selected.connect(self._on_history_json_selected)
        self.history_panel.battery_history_requested.connect(self._show_battery_history)
        history_idx = self.bottom_tabs.addTab(self.history_panel, "History")
        self.bottom_tabs.setTabToolTip(history_idx, "Browse and load saved test results")

        # Auto-refresh history panel when tab is activated
        self.bottom_tabs.currentChanged.connect(self._on_tab_changed)

        # Live voltage for the cutoff sanity check at test start
        self.battery_capacity_panel.live_voltage_provider = self._live_battery_voltage
        self.battery_load_panel.live_voltage_provider = self._live_battery_voltage

        # Connect automation panel signals
        self.battery_capacity_panel.start_test_requested.connect(self._on_automation_start)
        self.battery_capacity_panel.pause_test_requested.connect(self._on_automation_pause)
        self.battery_capacity_panel.resume_test_requested.connect(self._on_automation_resume)
        self.battery_capacity_panel.apply_settings_requested.connect(self._on_apply_settings)
        self.battery_capacity_panel.manual_save_requested.connect(self._on_manual_save)
        self.battery_capacity_panel.session_loaded.connect(self._on_session_loaded)
        self.battery_capacity_panel.export_csv_requested.connect(self._on_export_csv)

        # Connect battery load panel signals
        self.battery_load_panel.test_started.connect(self._on_battery_load_start)
        self.battery_load_panel.test_stopped.connect(self._on_battery_load_stop)
        self.battery_load_panel.manual_save_requested.connect(self._on_battery_load_save)
        self.battery_load_panel.session_loaded.connect(self._on_session_loaded)
        self.battery_load_panel.export_csv_requested.connect(self._on_export_csv)

        # Synchronize battery info between Battery Capacity and Battery Load panels
        # Both panels now use BatteryInfoWidget, so just sync the widgets
        self.battery_capacity_panel.battery_info_widget.settings_changed.connect(self._sync_battery_info_to_load)
        self.battery_load_panel.battery_info_widget.settings_changed.connect(self._sync_battery_info_to_capacity)

        # Synchronize battery preset lists - when one panel saves/deletes a preset, reload the other panel's list
        self.battery_capacity_panel.battery_info_widget.preset_list_changed.connect(self.battery_load_panel.reload_battery_presets)
        self.battery_load_panel.battery_info_widget.preset_list_changed.connect(self.battery_capacity_panel.reload_battery_presets)

        # Connect charger panel signals
        self.charger_panel.test_started.connect(self._on_charger_start)
        self.charger_panel.test_stopped.connect(self._on_charger_stop)
        self.charger_panel.manual_save_requested.connect(self._on_charger_save)
        self.charger_panel.session_loaded.connect(self._on_session_loaded)
        self.charger_panel.export_csv_requested.connect(self._on_export_csv)

        # Connect battery charger panel signals
        self.battery_charger_panel.test_initialized.connect(self._on_battery_charger_initialized)
        self.battery_charger_panel.test_started.connect(self._on_battery_charger_start)
        self.battery_charger_panel.test_stopped.connect(self._on_battery_charger_stop)
        self.battery_charger_panel.manual_save_requested.connect(self._on_battery_charger_save)
        self.battery_charger_panel.session_loaded.connect(self._on_session_loaded)
        self.battery_charger_panel.export_csv_requested.connect(self._on_export_csv)

        # Connect power bank panel signals
        self.power_bank_panel.start_test_requested.connect(self._on_power_bank_start)
        self.power_bank_panel.apply_settings_requested.connect(self._on_apply_settings)
        self.power_bank_panel.manual_save_requested.connect(self._on_power_bank_save)
        self.power_bank_panel.session_loaded.connect(self._on_session_loaded)
        self.power_bank_panel.export_csv_requested.connect(self._on_export_csv)
        self.power_bank_panel.test_started.connect(lambda: None)  # Placeholder for future use
        self.power_bank_panel.test_stopped.connect(lambda: None)  # Placeholder for future use

        automation_content_layout.addWidget(self.bottom_tabs)
        self.automation_content.setFixedHeight(380)
        self.automation_content.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        main_layout.addWidget(self.automation_content, stretch=0)

        # Connect signals
        self.status_updated.connect(self._update_ui_status)
        self.status_updated.connect(self.battery_charger_panel.update_device_status)
        self.connection_changed.connect(self._update_ui_connection)
        self.test_progress.connect(self.battery_capacity_panel.update_progress)
        self.error_occurred.connect(self._show_error_message)
        self.ble_link_changed.connect(self._on_ble_link_changed)
        self.prepare_needed.connect(self._run_usb_prepare)

        # Connect control panel signals
        self.control_panel.connect_requested.connect(self._connect_device)
        self.control_panel.connection_type_changed.connect(self._on_connection_type_changed)
        self.control_panel.disconnect_requested.connect(self._disconnect_device)
        self.status_panel.logging_toggled.connect(self._toggle_logging)
        self.status_panel.sample_time_changed.connect(self._set_sample_interval)
        self.status_panel.clear_requested.connect(self._clear_data)
        self.status_panel.save_requested.connect(self._export_session_with_name)

    def _create_menus(self) -> None:
        """Create application menus."""
        menubar = self.menuBar()

        # File menu
        file_menu = menubar.addMenu("&File")

        self.save_session_action = QAction("&Save Session", self)
        self.save_session_action.triggered.connect(self._save_session)
        file_menu.addAction(self.save_session_action)

        self.save_session_as_action = QAction("Save Session &As...", self)
        self.save_session_as_action.triggered.connect(self._save_session_as)
        file_menu.addAction(self.save_session_as_action)

        file_menu.addSeparator()

        export_action = QAction("Save &Logged Data...", self)
        export_action.triggered.connect(self._export_session)
        file_menu.addAction(export_action)

        file_menu.addSeparator()

        settings_action = QAction("Se&ttings...", self)
        settings_action.triggered.connect(self._show_settings)
        file_menu.addAction(settings_action)

        file_menu.addSeparator()

        quit_action = QAction("&Quit", self)
        quit_action.triggered.connect(self.close)
        file_menu.addAction(quit_action)

        # Device menu
        device_menu = menubar.addMenu("&Device")

        self.connect_action = QAction("&Connect", self)
        self.connect_action.triggered.connect(self._connect_device)
        device_menu.addAction(self.connect_action)

        self.disconnect_action = QAction("&Disconnect", self)
        self.disconnect_action.setEnabled(False)  # Disabled when not connected
        self.disconnect_action.triggered.connect(self._disconnect_device)
        device_menu.addAction(self.disconnect_action)

        device_menu.addSeparator()

        self.reset_action = QAction("&Reset Counters", self)
        self.reset_action.setEnabled(False)  # Disabled when not connected
        self.reset_action.triggered.connect(self._reset_counters)
        device_menu.addAction(self.reset_action)

        device_menu.addSeparator()

        self.device_settings_action = QAction("S&ettings", self)
        self.device_settings_action.setMenuRole(QAction.NoRole)  # Prevent macOS from moving to app menu
        self.device_settings_action.setEnabled(False)  # Disabled when not connected
        self.device_settings_action.triggered.connect(self._show_device_settings)
        device_menu.addAction(self.device_settings_action)

        device_menu.addSeparator()

        self.logging_action = QAction("&Logging", self)
        self.logging_action.setCheckable(True)
        self.logging_action.setChecked(True)  # On by default (matches old Debug Log checkbox)
        self.logging_action.setToolTip("Log debug output to debug.log")
        device_menu.addAction(self.logging_action)

        debug_action = QAction("View Li&ve Logs", self)
        debug_action.triggered.connect(self._show_debug_window)
        device_menu.addAction(debug_action)

        # Tools menu
        tools_menu = menubar.addMenu("&Tools")

        test_viewer_action = QAction("Test &Viewer", self)
        test_viewer_action.triggered.connect(self._launch_test_viewer)
        tools_menu.addAction(test_viewer_action)

        battery_history_action = QAction("Battery &History...", self)
        battery_history_action.setToolTip("All saved tests of one battery (by Serial Number): capacity and resistance over time")
        battery_history_action.triggered.connect(lambda: self._show_battery_history())
        tools_menu.addAction(battery_history_action)

        cell_matching_action = QAction("&Cell Matching...", self)
        cell_matching_action.setToolTip("Grade tested cells and group them into packs with the least spread")
        cell_matching_action.triggered.connect(self._show_cell_matching)
        tools_menu.addAction(cell_matching_action)

        # View menu
        view_menu = menubar.addMenu("&View")

        clear_plots_action = QAction("&Clear Plots", self)
        clear_plots_action.triggered.connect(self.plot_panel.clear_data)
        view_menu.addAction(clear_plots_action)

        # Help menu
        help_menu = menubar.addMenu("&Help")

        help_action = QAction("&Test Bench Help", self)
        help_action.triggered.connect(self._show_help)
        help_menu.addAction(help_action)

        troubleshooting_action = QAction("Connection &Troubleshooting", self)
        troubleshooting_action.triggered.connect(self._show_connection_troubleshooting)
        help_menu.addAction(troubleshooting_action)

        help_menu.addSeparator()

        # Tooltips toggle
        self.tooltips_action = QAction("Show &Tooltips", self)
        self.tooltips_action.setCheckable(True)
        self.tooltips_action.setChecked(True)  # Default to enabled
        self.tooltips_action.toggled.connect(self._toggle_tooltips)
        help_menu.addAction(self.tooltips_action)

        help_menu.addSeparator()

        about_action = QAction("&About", self)
        about_action.triggered.connect(self._show_about)
        help_menu.addAction(about_action)

    def _create_system_tray(self) -> None:
        """Create system tray icon (menu bar icon on macOS)."""
        # Check if system tray is available
        if not QSystemTrayIcon.isSystemTrayAvailable():
            return

        # Load menu bar icon
        icon_path = Path(__file__).parent.parent.parent / "resources" / "icons" / "menubar_icon_16.png"
        if not icon_path.exists():
            return

        # Create system tray icon
        self.tray_icon = QSystemTrayIcon(QIcon(str(icon_path)), self)
        self.tray_icon.setToolTip("Load Test Bench")

        # Create context menu
        tray_menu = QMenu()

        # Show/Hide window action
        show_action = QAction("Show Window", self)
        show_action.triggered.connect(self.show)
        tray_menu.addAction(show_action)

        hide_action = QAction("Hide Window", self)
        hide_action.triggered.connect(self.hide)
        tray_menu.addAction(hide_action)

        tray_menu.addSeparator()

        # Quick connect/disconnect
        connect_action = QAction("Connect Device", self)
        connect_action.triggered.connect(self._connect_device)
        tray_menu.addAction(connect_action)

        disconnect_action = QAction("Disconnect Device", self)
        disconnect_action.triggered.connect(self._disconnect_device)
        tray_menu.addAction(disconnect_action)

        tray_menu.addSeparator()

        # Quit action
        quit_action = QAction("Quit", self)
        quit_action.triggered.connect(self.close)
        tray_menu.addAction(quit_action)

        self.tray_icon.setContextMenu(tray_menu)
        self.tray_icon.activated.connect(self._on_tray_icon_activated)

        # Show the tray icon
        self.tray_icon.show()

    def _on_tray_icon_activated(self, reason):
        """Handle tray icon activation."""
        if reason == QSystemTrayIcon.ActivationReason.Trigger:
            # Single click - toggle window visibility
            if self.isVisible():
                self.hide()
            else:
                self.show()
                self.raise_()
                self.activateWindow()

    def _create_statusbar(self) -> None:
        """Create status bar."""
        self.statusbar = QStatusBar()
        self.setStatusBar(self.statusbar)
        self.statusbar.showMessage("Disconnected")

        # Clickable data directory link (permanent widget on the right)
        data_dir = get_data_dir()
        folder_btn = QPushButton(f"\U0001F4C2 {data_dir}")
        folder_btn.setFlat(True)
        folder_btn.setCursor(Qt.PointingHandCursor)
        folder_btn.setStyleSheet("QPushButton { color: #888; font-size: 11px; border: none; } QPushButton:hover { color: #aaa; }")
        folder_btn.setToolTip("Open data directory")
        folder_btn.clicked.connect(lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(str(data_dir))))
        self.statusbar.addPermanentWidget(folder_btn)

    @Slot(str)
    def _on_connection_type_changed(self, connection_type: str) -> None:
        """Adapt test panels to what the selected transport can control."""
        is_ble = connection_type == ConnectionType.BLE
        for panel in (self.battery_capacity_panel, self.battery_load_panel, self.charger_panel,
                      self.battery_charger_panel, self.power_bank_panel):
            if hasattr(panel, "set_ble_mode"):
                panel.set_ble_mode(is_ble)
        self.status_panel.set_ble_mode(is_ble)
        self.plot_panel.set_ble_mode(is_ble)

        # Sweep tests need setpoint control, which Bluetooth does not offer
        sweep_panels = (self.battery_load_panel, self.charger_panel, self.battery_charger_panel)
        if is_ble and self.bottom_tabs.currentWidget() in sweep_panels:
            self.bottom_tabs.setCurrentWidget(self.battery_capacity_panel)
        if not hasattr(self, "_sweep_tab_tooltips"):
            self._sweep_tab_tooltips = {}
        for panel in sweep_panels:
            idx = self.bottom_tabs.indexOf(panel)
            if idx < 0:
                continue
            self._sweep_tab_tooltips.setdefault(panel, self.bottom_tabs.tabToolTip(idx))
            self.bottom_tabs.setTabEnabled(idx, not is_ble)
            self.bottom_tabs.setTabToolTip(
                idx, "Not available over Bluetooth (needs USB HID)" if is_ble
                else self._sweep_tab_tooltips[panel])

    @Slot()
    @Slot(str)
    def _connect_device(self, connection_type = None) -> None:
        """Connect to the DL24P device."""
        try:
            port = self.control_panel.selected_port
            if not port:
                QMessageBox.warning(self, "Connection Error", "No device selected")
                return

            # Determine which device to use based on connection type
            # Handle case where triggered signal passes bool instead of connection type
            if connection_type is None or isinstance(connection_type, bool):
                connection_type = self.control_panel.connection_type

            if connection_type == ConnectionType.USB_HID:
                if self._hid_device is None:
                    QMessageBox.warning(
                        self, "Connection Error",
                        "USB HID support not available. Install hidapi: pip install hidapi"
                    )
                    return
                self.device = self._hid_device
            elif connection_type == ConnectionType.BLE:
                if self._ble_device is None:
                    QMessageBox.warning(
                        self, "Connection Error",
                        "Bluetooth LE support not available. Install bleak: pip install bleak"
                    )
                    return
                self.device = self._ble_device
            else:
                self.device = self._serial_device

            # Setup callbacks for this device
            self._setup_device_callbacks(self.device)

            # Update control panel's device reference
            self.control_panel.device = self.device

            # Connect (Bluetooth can take many seconds: keep the GUI responsive meanwhile)
            if isinstance(self.device, BLEDevice):
                self._connect_ble_responsive(port)
            else:
                self.device.connect(port)

            # Create/update test runner with connected device
            self.test_runner = TestRunner(self.device, self.database)
            self.test_runner.set_progress_callback(self._on_test_progress)
            self.test_runner.set_complete_callback(self._on_test_complete)
            self.control_panel.test_runner = self.test_runner
            self.battery_capacity_panel.test_runner = self.test_runner
            self.power_bank_panel.test_runner = self.test_runner

            # Set device and plot references for test panels
            self.battery_load_panel.set_device_and_plot(self.device, self.plot_panel)
            self.charger_panel.set_device_and_plot(self.device, self.plot_panel)
            self.battery_charger_panel.set_device_and_plot(self.device, self.plot_panel)

            self.connection_changed.emit(True)
            # Update main group title with device name
            self._update_main_group_title()
            conn_type_str = {
                ConnectionType.USB_HID: "USB HID",
                ConnectionType.BLE: "Bluetooth LE",
            }.get(connection_type, "Serial")
            if connection_type == ConnectionType.BLE:
                self.statusbar.showMessage(
                    "Connected (Bluetooth LE) — set current/mode on the device; "
                    "cutoff/time limit enforced by the app")
            else:
                self.statusbar.showMessage(f"Connected ({conn_type_str}) — trying to communicate with device...")
            self._awaiting_first_status = True
        except DeviceError as e:
            QMessageBox.warning(self, "Connection Error", str(e))

    @Slot()
    def _disconnect_device(self) -> None:
        """Disconnect from the device."""
        self._usb_prepare_done = False  # Allow USB prepare on next connect
        # Turn off the load first
        if self.device and self.device.is_connected:
            self.device.turn_off()
            self.control_panel.power_switch.setChecked(False)
            self.control_panel._update_power_labels(False)

        # Stop logging if active (a Monitor run is saved first)
        if self._monitor_running:
            self._on_monitor_stop()
        if self._test_logging:
            self._stop_test_logging()
        if self._manual_logging:
            self.status_panel.log_switch.setChecked(False)
            self._toggle_logging(False)

        # Stop the test (update automation panel UI)
        self.battery_capacity_panel._update_ui_stopped()

        # Clear device references from test panels
        self.battery_load_panel.set_device_and_plot(None, None)
        self.charger_panel.set_device_and_plot(None, None)
        self.battery_charger_panel.set_device_and_plot(None, None)

        # Disconnect
        if self.device:
            self.device.disconnect()
        self.connection_changed.emit(False)
        self._update_main_group_title()
        self.statusbar.showMessage("Disconnected")

    def _try_auto_connect(self) -> bool:
        """Attempt to auto-connect if an aTorch device is detected in port list.

        Returns:
            True if connected (or already connected), False if connection failed
        """
        import sys
        sys.stderr.write("DEBUG: _try_auto_connect() called\n")
        sys.stderr.flush()

        # Already connected
        if self.device and self.device.is_connected:
            print("DEBUG: Already connected, returning True")
            return True

        # Check if a port is selected
        port = self.control_panel.selected_port
        print(f"DEBUG: Selected port: {port}")

        if not port:
            print("DEBUG: No port selected")
            QMessageBox.warning(
                self,
                "No Device Selected",
                "Please select a device from the port dropdown and click Connect before starting the test."
            )
            return False

        # Get the port display text to check for aTorch device
        port_text = self.control_panel.port_combo.currentText()
        port_text_upper = port_text.upper()
        print(f"DEBUG: Port text: '{port_text}'")
        print(f"DEBUG: Port text upper: '{port_text_upper}'")

        # Check if port looks like an aTorch device (DL24, or other aTorch models)
        is_atorch_device = any(keyword in port_text_upper for keyword in ["ATORCH", "DL24", "DL24P"])
        print(f"DEBUG: Is aTorch device: {is_atorch_device}")

        if not is_atorch_device:
            print("DEBUG: Not an aTorch device, showing warning")
            QMessageBox.warning(
                self,
                "Wrong Device Selected",
                "The selected device does not appear to be an aTorch device.\n\n"
                "Please select the correct aTorch device from the port dropdown and click Connect before starting the test."
            )
            return False

        # Try to connect
        try:
            # Print debug info to help troubleshoot
            print(f"DEBUG: Auto-connecting to device: {port_text}")
            print(f"DEBUG: Port: {port}")

            self._connect_device()

            # Check if connection succeeded
            if self.device and self.device.is_connected:
                print(f"DEBUG: Auto-connect succeeded!")
                self.statusbar.showMessage(f"Auto-connected to {port_text}")
                return True
            else:
                print(f"DEBUG: Auto-connect failed - device not connected")
                QMessageBox.warning(
                    self,
                    "Auto-Connect Failed",
                    f"Could not connect to device.\n\nPlease connect manually."
                )
                return False
        except Exception as e:
            print(f"DEBUG: Auto-connect exception: {e}")
            QMessageBox.warning(
                self,
                "Auto-Connect Failed",
                f"Could not connect to device:\n{e}\n\nPlease connect manually."
            )
            return False

    @Slot(int)
    def _set_sample_interval(self, seconds: int) -> None:
        """Set the sample interval for data logging."""
        self._sample_interval = float(seconds)
        self._last_log_time = None  # Reset to force immediate log on next update

    @property
    def _logging_active(self) -> bool:
        """True if either manual or test logging is active."""
        return self._manual_logging or self._test_logging

    @Slot(bool)
    def _toggle_logging(self, enabled: bool) -> None:
        """Toggle manual data logging (user log switch only).

        Tests never call this — they use _start_test_logging/_stop_test_logging.

        Args:
            enabled: Whether to enable or disable manual logging
        """
        if enabled:
            self._manual_logging = True
            if not self._test_logging and not self._current_session:
                # Start new manual session (only if no test owns the session)
                self._logging_start_time = datetime.now()
                self._current_session = TestSession(
                    name=f"Manual Log {self._logging_start_time.strftime('%Y-%m-%d %H:%M')}",
                    start_time=self._logging_start_time,
                    test_type="manual",
                )
                self.database.create_session(self._current_session)
                # Manual data: an earlier capacity test's steps must not be saved with it
                self._rate_plan = None
                self._rate_config_used = None
                self._hppc_config_used = None
                self._profile_config_used = None
                self._profile_loops = None
                self._update_test_complete_alert_state(True)
                self._last_log_time = None
                self._last_autosave_time = None
                self._last_db_commit_time = None
                self._load_off_count = 0
                import time as _time
                self._logging_started_at = _time.time()
                self.statusbar.showMessage("Logging started")
        else:
            self._manual_logging = False
            if not self._test_logging and self._current_session:
                # End manual session (only if no test owns the session)
                self.database.commit()
                self._current_session.end_time = datetime.now()
                self.database.update_session(self._current_session)
                num_readings = len(self._accumulated_readings)
                self.statusbar.showMessage(
                    f"Logged {num_readings} readings - click 'Save Data...' to export"
                )
                self._last_completed_session = self._current_session
                self._current_session = None
                self._update_test_complete_alert_state(False)
                self._logging_start_time = None

    def _temp_cutoff_enabled(self) -> bool:
        return bool(self._notification_settings.get("ext_temp_cutoff_enabled", False))

    def _confirm_temp_probe(self) -> bool:
        """At Start, before the load is switched on: False if the user cancels a test without a probe.

        Called once per test (not per logging start), so a stepped test or a resume asks no more.
        """
        self._ext_temp_cutoff.reset()
        self._temp_cutoff_tripped = False
        if not self._temp_cutoff_enabled():
            return True
        if self._is_ble():
            text = ("The temperature cutoff is on, but over Bluetooth the DL24P reports no external "
                    "temperature.\n\nThe test would run without temperature protection. Use USB for it.")
        else:
            status = self.device.last_status if self.device else None
            temp = getattr(status, "ext_temp_c", None) if status is not None else None
            if status is None or probe_connected(temp):
                return True
            text = ("The temperature cutoff is on, but the external probe seems disconnected "
                    f"(it reads {temp:.1f} °C, the DL24P's value without a probe).\n\n"
                    "The test would run without temperature protection. Connect the probe to the "
                    "DL24P and tape it to the battery.")
        answer = QMessageBox.warning(
            self, "Temperature Probe", text + "\n\nStart the test anyway?",
            QMessageBox.StandardButton.Ok | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel)
        return answer == QMessageBox.StandardButton.Ok

    def _check_ext_temp_cutoff(self, status) -> None:
        """During a test: switch the load off when the external probe reaches the limit."""
        # Battery Charger pauses logging between steps with the load on: it counts as a test too
        charger_running = getattr(self.battery_charger_panel, "_test_running", False)
        if not (self._test_logging or charger_running) or not self._temp_cutoff_enabled():
            return
        if not getattr(status, "measurement_valid", True) or not status.load_on:
            return
        self._ext_temp_cutoff.limit_c = clamp_limit(
            self._notification_settings.get("ext_temp_cutoff_c", DEFAULT_LIMIT_C))
        if not self._ext_temp_cutoff.update(getattr(status, "ext_temp_c", None)):
            return
        self._ext_temp_cutoff.reset()
        self._temp_cutoff_tripped = True  # The load-off detection reports this reason
        temp, limit = status.ext_temp_c, self._ext_temp_cutoff.limit_c
        off = False
        try:
            off = self.device.turn_off() is not False if self.device else False
        except Exception as e:
            print(f"Temperature cutoff: failed to turn off load: {e}")
        command_note = self._run_event_command(TEMP_CUTOFF, {"temp_c": temp, "limit_c": limit,
                                                             "voltage_v": getattr(status, "voltage_v", None)})
        if self.battery_load_panel._test_running:
            self.battery_load_panel.note_temperature_cutoff()  # A Pulse test records the reason
        if charger_running:
            # Its next step would switch the load on again: end the test (saves it)
            self.battery_charger_panel._abort_test(reason="Temperature Cutoff")
        # Otherwise the load-off detection ends the running test and saves it
        message = (f"External temperature {temp:.1f} °C reached the {limit:g} °C cutoff: "
                   + ("load switched off." if off else "the load could NOT be switched off!") + command_note)
        self.statusbar.showMessage(message)
        self._send_notification("Load Test Bench", message, event="safety")
        QTimer.singleShot(0, lambda: QMessageBox.warning(
            self, "Temperature Cutoff",
            message + ("" if off else "\n\nSwitch the load off on the DL24P now.")))

    def _run_event_command(self, event: str, values: dict) -> str:
        """Run the event command from Settings (if set) in the background.

        Returns a note for the event's message: "" without a command, otherwise whether it started.
        """
        command = (self._notification_settings.get("event_command") or "").strip()
        if not command:
            return ""
        try:
            run_command_async(command, event, values,
                              on_done=lambda code, out: self.event_command_finished.emit(event, code, out))
        except (ValueError, OSError) as e:
            print(f"Event command ({event}) could not be started: {e}")
            return f" The event command could NOT be started: {e}."
        return " Event command started."

    @Slot(str, object, str)
    def _on_event_command_finished(self, event: str, code, output: str) -> None:
        if output:
            print(f"Event command ({event}) output:\n{output}")
        if code == 0:
            self.statusbar.showMessage(f"Event command ({event}) finished")
            return
        result = "timed out and was killed" if code is None else f"failed (exit code {code})"
        message = f"Event command ({event}) {result}"
        print(message)
        self.statusbar.showMessage(message)
        self._send_notification("Load Test Bench", message, event="safety")

    def _set_monitor_plot_axes(self) -> None:
        self.plot_panel.x_axis_combo.setCurrentText("Time")
        if "Y" in self.plot_panel._axis_dropdowns:
            self.plot_panel._axis_dropdowns["Y"].setCurrentText("Voltage")
            self.plot_panel._axis_checkboxes["Y"].setChecked(True)
        if "Y1" in self.plot_panel._axis_dropdowns:
            self.plot_panel._axis_dropdowns["Y1"].setCurrentText("Temp External")
            self.plot_panel._axis_checkboxes["Y1"].setChecked(True)

    def _show_battery_history(self, serial: Optional[str] = None) -> None:
        """Battery History window (non-modal, one at a time), showing the given battery."""
        dialog = getattr(self, "_battery_history_dialog", None)
        if dialog is None:
            dialog = BatteryHistoryDialog(get_data_dir() / "test_data", serial, self)
            dialog.test_selected.connect(self._on_battery_history_test_selected)
            self._battery_history_dialog = dialog
        else:
            dialog.refresh(serial or dialog.current_serial())
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()

    def _rate_step_after_cutoff(self, status) -> bool:
        """Capacity test with rate steps reached the cutoff: rest, then continue at the next current.

        True if a further step follows (the test goes on), False if the test ends now.
        """
        plan = self._rate_plan
        panel = self.battery_capacity_panel
        if plan is None or not plan.has_next or panel.start_btn.text() != "Abort":
            return False
        # Only the DL24P's voltage cutoff ends a step: not the temperature cutoff, an emergency
        # switch-off by the app, or a stop on the device (the battery is not at the cutoff then)
        if getattr(self, "_temp_cutoff_tripped", False) or self._forced_off:
            return False
        recent = [r.to_dict() for r in list(self._accumulated_readings)[-20:]]
        if not reached_cutoff(recent, panel.cutoff_spin.value()):
            return False
        if panel.timed_checkbox.isChecked():
            # The device's own time limit (it counts its own runtime, without the rests) ended it
            if getattr(status, "runtime_seconds", 0) >= panel.duration_spin.value() - 5:
                return False
        finished_a, current = plan.current_a, plan.next_current
        plan.finish_step(status.capacity_mah)
        self._hppc = None  # Pulses only in the first step (one current); a pulse in progress is dropped
        panel.set_rate_results(plan.results())
        self._rate_resting = True
        self._load_off_count = 0
        panel.status_label.setText(f"Rest {plan.rest_s} s, then {current:g} A")
        self.statusbar.showMessage(f"Cutoff reached at {finished_a:g} A "
                                   f"({status.capacity_mah:.0f} mAh): rest {plan.rest_s} s, then {current:g} A")
        self._rate_rest_timer = QTimer(self)
        self._rate_rest_timer.setSingleShot(True)
        self._rate_rest_timer.timeout.connect(self._start_next_rate_step)
        self._rate_rest_timer.start(plan.rest_s * 1000)
        return True

    def _start_next_rate_step(self) -> None:
        import time as _time
        self._rate_rest_timer = None
        plan = self._rate_plan
        if plan is None or not self._test_logging or not self._rate_resting:
            return
        current = plan.current_a  # The step after the finished one
        ok = False
        try:
            ok = self.device.set_current(current) is not False and self.device.turn_on() is not False
        except Exception as e:
            print(f"Rate step: {e}")
        self._rate_resting = False
        self._load_off_count = 0
        self._logging_started_at = _time.time()  # Grace period for the load to switch on
        if not ok:
            plan.failed = True  # The load-off detection ends the test
            try:
                self.device.turn_off()  # A command that reached the DL24P anyway must not keep it on
            except Exception:
                pass
            self.statusbar.showMessage(f"Rate step at {current:g} A could not be started: the test ends")
            return
        if not plan.has_next:
            self._update_test_complete_alert_state(True)  # The last step: its cutoff completes the test
        self.control_panel.current_spin.setValue(current)
        self.battery_capacity_panel.status_label.setText(f"Running at {current:g} A")
        self.statusbar.showMessage(f"Rate step {plan.step + 1}/{len(plan.currents)}: {current:g} A")

    def _step_hppc(self, status) -> None:
        """Resistance check of a capacity test: switch between the test and the pulse current."""
        import time as _time
        runner = self._hppc
        count = len(runner.points)
        action = runner.update(_time.monotonic(), status.capacity_mah, status.current_a, status.voltage_v)
        for point in runner.points[count:]:
            self.battery_capacity_panel.add_hppc_point(point)
        if action is None:
            return
        current = runner.pulse_a if action == HPPC_PULSE else runner.base_a
        if self._set_current_checked(current):
            return
        # A failed command may still have reached the DL24P (e.g. only the reply timed out):
        # make sure the test current is set again, else switch the load off
        runner.in_pulse = False
        runner.done = True  # No point from this pulse, no further pulses
        if self._set_current_checked(runner.base_a) or self._set_current_checked(runner.base_a):
            self.statusbar.showMessage("Resistance check stopped: the DL24P did not accept a current change")
            return
        self._forced_off = True
        off = False
        for _ in range(2):
            try:
                off = self.device.turn_off() is not False
            except Exception as e:
                print(f"Resistance check: turn_off failed: {e}")
            if off:
                break
        if off:
            message = ("Resistance check: the test current could not be set again, so the load was switched "
                       "off (the test ends).")
        else:
            message = (f"Resistance check: the test current could not be set again and the load could NOT be "
                       f"switched off: it may still draw up to {runner.pulse_a:g} A. Switch it off on the "
                       "DL24P now.")
        self.statusbar.showMessage(message)
        QTimer.singleShot(0, lambda: QMessageBox.warning(self, "Resistance Check", message))

    def _step_profile(self) -> None:
        """Load profile: set the current of the segment due now."""
        import time as _time
        runner = self._profile
        current = runner.update(_time.monotonic())
        self._profile_loops = runner.loops
        if current is None:
            return
        if self._set_current_checked(current) or self._set_current_checked(current):
            self.control_panel.current_spin.setValue(current)
            return
        # The profile cannot be followed: the result would not mean anything, end the test
        self._profile = None
        self._forced_off = True
        off = False
        try:
            off = self.device.turn_off() is not False
        except Exception as e:
            print(f"Load profile: turn_off failed: {e}")
        message = ("Load profile: the DL24P did not accept a current change, so the load was switched off "
                   "(the test ends)." if off else
                   "Load profile: the DL24P did not accept a current change and the load could NOT be "
                   "switched off. Switch it off on the DL24P now.")
        self.statusbar.showMessage(message)
        QTimer.singleShot(0, lambda: QMessageBox.warning(self, "Load Profile", message))

    def _set_current_checked(self, current: float) -> bool:
        try:
            return self.device.set_current(current) is not False
        except Exception as e:
            print(f"Resistance check: set_current({current}) failed: {e}")
            return False

    def _show_cell_matching(self) -> None:
        """Cell Matching window (non-modal, one at a time)."""
        dialog = getattr(self, "_cell_matching_dialog", None)
        if dialog is None:
            dialog = CellMatchingDialog(get_data_dir() / "test_data", self)
            self._cell_matching_dialog = dialog
        else:
            dialog.refresh()
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()

    def _test_active(self) -> bool:
        """A test (or its start countdown) is running: loading a saved file would replace its data."""
        if self._test_logging or self._monitor_running:
            return True
        for name in ("_start_delay_timer", "_pb_start_delay_timer", "_bl_start_delay_timer",
                     "_cl_start_delay_timer", "_bc_start_delay_timer"):
            if getattr(self, name, None) is not None:
                return True
        return any(getattr(self.bottom_tabs.widget(i), "_test_running", False)
                   for i in range(self.bottom_tabs.count()))

    def _on_battery_history_test_selected(self, file_path: str, test_panel_type: str) -> None:
        if self._test_active():
            # The History tab is disabled during a test for the same reason
            self.statusbar.showMessage("A test is running: saved tests can be loaded after it ends")
            return
        self._on_history_json_selected(file_path, test_panel_type)

    @Slot()
    def _on_monitor_start(self) -> None:
        """Monitor tab Start: log with the load off."""
        if self._monitor_running or self._test_logging:
            return
        if not self.device or not self.device.is_connected:
            if not self._try_auto_connect():
                return
        if self.monitor_panel.temp_limit_c() is not None:
            status = self.device.last_status
            temp = getattr(status, "ext_temp_c", None) if status is not None else None
            problem = None
            if self._is_ble():
                problem = "over Bluetooth the DL24P reports no external temperature"
            elif status is not None and not probe_connected(temp):
                problem = f"the external probe seems disconnected (it reads {temp:.1f} °C)" \
                    if isinstance(temp, (int, float)) else "the external probe seems disconnected"
            if problem:
                answer = QMessageBox.warning(
                    self, "Temperature Probe",
                    f"The temperature event is on, but {problem}.\n\nStart monitoring anyway?",
                    QMessageBox.StandardButton.Ok | QMessageBox.StandardButton.Cancel,
                    QMessageBox.StandardButton.Cancel)
                if answer != QMessageBox.StandardButton.Ok:
                    return
        # The load stays off: the battery is only watched
        off = False
        try:
            off = self.device.turn_off() is not False
        except Exception as e:
            print(f"Monitor: failed to turn off load: {e}")
        if not off:
            QMessageBox.critical(self, "Monitor",
                                 "The load could not be switched off, so monitoring was not started.")
            return
        self.control_panel.power_switch.setChecked(False)
        self._monitor_load_warned = False
        self._clear_data()
        self._last_completed_session = None
        name = self.monitor_panel.get_info()["name"] or "Monitor"
        self._start_test_logging("monitor", f"Monitor: {name} {datetime.now():%Y-%m-%d %H:%M}")
        self._monitor_running = True
        self.monitor_panel.set_running(True)
        self._disable_controls_during_test()
        self.control_panel.power_switch.setEnabled(False)
        self._set_monitor_plot_axes()
        self.statusbar.showMessage("Monitoring started (load off)")

    @Slot()
    def _on_monitor_stop(self) -> None:
        """Monitor tab Stop: save the run and end logging."""
        if not self._monitor_running:
            return
        self._monitor_running = False
        num_readings = len(self._accumulated_readings)
        saved_path = None
        if self._accumulated_readings:
            saved_path = self._write_test_json(
                self.monitor_panel.generate_test_filename(), self.monitor_panel.get_test_config(),
                self.monitor_panel.get_info(), list(self._accumulated_readings),
                test_panel_type="monitor", summary_extra=self.monitor_panel.summary_extra())
        self._stop_test_logging()
        self.monitor_panel.set_running(False)
        self._enable_controls_after_test()
        self.control_panel.power_switch.setEnabled(bool(self.device and self.device.is_connected))
        self.history_panel.refresh()
        parts = [f"Monitoring stopped. Logged {num_readings} readings."]
        if saved_path:
            parts.append(f"Saved {Path(saved_path).name}.")
        self.statusbar.showMessage(" ".join(parts))

    def _on_monitor_event(self, event: str, values: dict) -> None:
        """A Monitor event fired (once per run): notify and run the event command."""
        name = self.monitor_panel.get_info()["name"] or "Monitor"
        if event == TEMP_LIMIT:
            message = (f"{name}: external temperature {values['temp_c']:.1f} °C reached the "
                       f"{values['limit_c']:g} °C limit.")
        elif event == VOLTAGE_REACHED:
            message = f"{name}: voltage {values['voltage_v']:.3f} V reached {values['limit_v']:g} V."
        else:
            message = f"{name}: {event}"
        message += self._run_event_command(event, values)
        self.statusbar.showMessage(message)
        self._send_notification("Load Test Bench", message, event="safety")
        QTimer.singleShot(0, lambda: QMessageBox.warning(self, "Monitor", message))

    def _check_monitor_load_off(self, status) -> None:
        """Monitor: the load must stay off (it could be switched on with the DL24P's own button)."""
        if not status.load_on:
            return
        off = False
        try:
            off = self.device.turn_off() is not False if self.device else False
        except Exception as e:
            print(f"Monitor: failed to turn off load: {e}")
        if self._monitor_load_warned:
            return  # Warned once; keep switching it off
        self._monitor_load_warned = True
        message = ("Monitor: the load was switched on (e.g. on the DL24P) and would discharge the battery: "
                   + ("switched off again." if off else "it could NOT be switched off, switch it off now!"))
        self.statusbar.showMessage(message)
        self._send_notification("Load Test Bench", message, event="safety")
        QTimer.singleShot(0, lambda: QMessageBox.warning(self, "Monitor", message))

    def _start_test_logging(self, test_type: str, name: str) -> None:
        """Start logging for an automated test.

        If manual logging is active, its session is closed first so the test
        owns the session.  The manual flag stays set so a new manual session
        is created automatically when the test ends.

        Args:
            test_type: Session test_type string (e.g. "battery_capacity")
            name: Human-readable session name
        """
        # Close any existing manual session (test takes over)
        if self._current_session:
            self.database.commit()
            self._current_session.end_time = datetime.now()
            self.database.update_session(self._current_session)
            self._last_completed_session = self._current_session
            self._current_session = None

        self._test_logging = True
        self._ext_temp_cutoff.reset()
        self._test_over_ble = self._is_ble()  # transport the test runs on (used when saving)
        self._logging_start_time = datetime.now()
        self._current_session = TestSession(
            name=name,
            start_time=self._logging_start_time,
            test_type=test_type,
        )
        self.database.create_session(self._current_session)
        self._update_test_complete_alert_state(True)
        self._forced_off = False
        if test_type != "battery_capacity":
            # Another test: an earlier capacity test's steps must not be saved with its data
            self._rate_plan = None
            self._rate_config_used = None
            self._hppc_config_used = None
            self._profile_config_used = None
            self._profile_loops = None
        elif self._rate_plan is not None and self._rate_plan.has_next:
            self._update_test_complete_alert_state(False)  # Intermediate cutoffs do not complete the test
        self._last_log_time = None
        self._last_autosave_time = None
        self._last_db_commit_time = None
        self._load_off_count = 0
        import time as _time
        self._logging_started_at = _time.time()

    def _stop_test_logging(self) -> None:
        """Stop logging for an automated test.

        Commits the database, ends the test session, and clears _test_logging.
        If _manual_logging is still True, a new manual session is created
        automatically so the user's log switch continues working.
        """
        self._test_logging = False
        if self._hppc is not None and self._hppc.in_pulse and self.device is not None:
            # Ended during a pulse: the device must not keep the pulse current for the next Load On
            try:
                self.device.set_current(self._hppc.base_a)
            except Exception as e:
                print(f"Resistance check: could not restore the test current: {e}")
        self._hppc = None  # No pulse may follow the end of the test
        self._profile = None  # Nor a profile segment
        # No further rate step either (the plan stays for saving the results)
        if self._rate_rest_timer is not None:
            self._rate_rest_timer.stop()
            self._rate_rest_timer = None
        self._rate_resting = False
        if self._current_session:
            self.database.commit()
            self._current_session.end_time = datetime.now()
            self.database.update_session(self._current_session)
            self._last_completed_session = self._current_session
            self._current_session = None
        self._update_test_complete_alert_state(False)
        self._logging_start_time = None

        # If manual logging was left on, start a fresh manual session
        if self._manual_logging:
            self._logging_start_time = datetime.now()
            self._current_session = TestSession(
                name=f"Manual Log {self._logging_start_time.strftime('%Y-%m-%d %H:%M')}",
                start_time=self._logging_start_time,
                test_type="manual",
            )
            self.database.create_session(self._current_session)
            self._update_test_complete_alert_state(True)
            self._last_log_time = None
            self._last_autosave_time = None
            self._last_db_commit_time = None
            self._load_off_count = 0

    @Slot(bool)
    def _toggle_show_points(self, show: bool) -> None:
        """Toggle visibility of point markers on plot curves."""
        self.plot_panel.set_show_points(show)

    @Slot()
    def _clear_data(self) -> None:
        """Clear accumulated data - turns off load, resets device counters, and clears plots."""
        if self.device and self.device.is_connected:
            # Turn off the load
            self.device.turn_off()
            self.control_panel.power_switch.setChecked(False)
            # Reset device counters (mAh, Wh, time)
            self.device.reset_counters()
        # Clear plot data, logging time, points count, and accumulated readings
        self.plot_panel.clear_data()
        self.status_panel.clear_logging_time()
        self.status_panel.set_points_count(0)
        self._accumulated_readings.clear()
        self.statusbar.showMessage("Values cleared")

    @Slot()
    def _reset_counters(self) -> None:
        """Reset device counters."""
        if self.device and self.device.is_connected:
            self.device.reset_counters()
            self.statusbar.showMessage("Counters reset")

    @Slot()
    def _save_session(self) -> None:
        """Save current session to default JSON location (~/.atorch/test_data/)."""
        if not self._accumulated_readings:
            QMessageBox.information(self, "No Data", "No session data to save.")
            return
        saved_path = self._save_test_json()
        if saved_path:
            self.statusbar.showMessage(f"Saved to {Path(saved_path).name}")

    @Slot()
    def _save_session_as(self) -> None:
        """Save current session to a user-chosen JSON file."""
        if not self._accumulated_readings:
            QMessageBox.information(self, "No Data", "No session data to save.")
            return

        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        default_name = f"manual_log_{timestamp}.json"

        path, _ = QFileDialog.getSaveFileName(
            self, "Save Session As", default_name, "JSON (*.json)"
        )
        if not path:
            return

        test_config = self.battery_capacity_panel.get_test_config()
        battery_info = self.battery_capacity_panel.get_battery_info()
        result = self._write_test_json(
            Path(path).stem, test_config, battery_info,
            list(self._accumulated_readings)
        )
        if result:
            self.statusbar.showMessage(f"Saved to {path}")
        else:
            QMessageBox.warning(self, "Save Error", "Failed to save session.")

    @Slot()
    def _export_session(self) -> None:
        """Export current or selected session (from menu)."""
        self._export_session_with_name("")

    @Slot(str)
    def _export_session_with_name(self, battery_name: str = "") -> None:
        """Export current or selected session with optional battery name."""
        # Use accumulated readings if available (from Data Logging panel Save button)
        if self._accumulated_readings:
            # Create a session with all accumulated readings for export
            first_reading = self._accumulated_readings[0]
            session = TestSession(
                name=battery_name or "Accumulated Data",
                start_time=first_reading.timestamp,
                test_type="manual",
            )
            session.readings = self._accumulated_readings.copy()
        else:
            session = self._current_session
            if not session:
                # Try the last completed session (from a finished test)
                session = self._last_completed_session
            if not session:
                # Try to get selected from history
                session = self.history_panel.selected_session
        if not session:
            QMessageBox.information(
                self,
                "No Session",
                "No session to export. Start logging or select a session from history.",
            )
            return

        # Generate filename based on battery name and session start time
        if session.start_time:
            timestamp = session.start_time.strftime("%Y%m%d_%H%M%S")
        else:
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        if battery_name:
            default_name = f"{battery_name}_{timestamp}"
        else:
            default_name = f"manual_log_{timestamp}"

        path, filter = QFileDialog.getSaveFileName(
            self,
            "Export Session",
            f"{default_name}.csv",
            "CSV (*.csv);;JSON (*.json);;Excel (*.xlsx)",
        )

        if not path:
            return

        try:
            if path.endswith(".json"):
                export_json(session, path)
            elif path.endswith(".xlsx"):
                export_excel(session, path)
            else:
                export_csv(session, path)
            self.statusbar.showMessage(f"Exported to {path}")
        except Exception as e:
            QMessageBox.warning(self, "Export Error", str(e))

    def _save_test_json_background(self, test_config: dict, battery_info: dict,
                                      filename: str, readings: list) -> None:
        """Save test data to JSON in background thread (periodic auto-save).

        All data must be passed in - do NOT access Qt widgets from this method.

        Args:
            test_config: Test configuration dict (gathered on main thread)
            battery_info: Battery info dict (gathered on main thread)
            filename: Filename to save as (gathered on main thread)
            readings: Copy of readings list (gathered on main thread)
        """
        try:
            self._write_test_json(filename, test_config, battery_info, readings)
        except Exception:
            pass  # Silent fail for background auto-save

    def _write_test_json(self, filename: str, test_config: dict, battery_info: dict,
                         readings: list, test_panel_type: str = "battery_capacity",
                         summary_extra: Optional[dict] = None) -> Optional[str]:
        """Write test data to JSON file (thread-safe, no GUI access).

        Args:
            filename: Filename to save as
            test_config: Test configuration dict
            battery_info: Battery info dict
            readings: List of Reading objects
            test_panel_type: Type of test panel (battery_capacity, battery_load, etc.)

        Returns:
            Path to saved file, or None if failed
        """
        # Use the transport the test ran on, not the one selected now
        if getattr(self, "_test_over_ble", self._is_ble()):
            test_config = self._ble_test_config(test_config, readings)

        # Ensure .json extension
        if not filename.endswith('.json'):
            filename += '.json'

        # Create output directory if needed
        output_dir = get_data_dir() / "test_data"
        output_path = output_dir / filename

        # Build test data structure using Reading.to_dict()
        readings_data = []
        for reading in readings:
            readings_data.append(reading.to_dict())

        # Calculate summary statistics
        if readings_data:
            final_reading = readings_data[-1]
            first_reading = readings_data[0]
            summary = {
                "total_readings": len(readings_data),
                "start_time": first_reading["timestamp"],
                "end_time": final_reading["timestamp"],
                "total_runtime_seconds": active_seconds(readings_data),
            }

            # Add final values for non-battery-charger tests
            # Battery charger tests have multiple voltage steps, so final values aren't meaningful
            if test_panel_type != "battery_charger":
                summary["final_voltage"] = final_reading["voltage_v"]
                summary["final_capacity_mah"] = final_reading["capacity_mah"]
                summary["final_energy_wh"] = final_reading["energy_wh"]

            # Calculate resistance for load tests (battery load and charger)
            if test_panel_type in ("battery_load", "charger") and len(readings_data) >= 2:
                try:
                    # Extract current (A) and voltage (V) data
                    currents = [r["current_a"] for r in readings_data]
                    voltages = [r["voltage_v"] for r in readings_data]

                    # Filter out zero current readings (if any)
                    valid_points = [(c, v) for c, v in zip(currents, voltages) if c > 0]

                    if len(valid_points) >= 2:
                        currents_filtered = [c for c, v in valid_points]
                        voltages_filtered = [v for c, v in valid_points]

                        # Calculate linear regression: V = V0 - I*R
                        # Using numpy polyfit (degree 1 for linear fit)
                        import numpy as np

                        # Fit: voltage = intercept + slope * current
                        # slope is negative of internal resistance
                        coeffs = np.polyfit(currents_filtered, voltages_filtered, 1)
                        slope = coeffs[0]  # dV/dI
                        intercept = coeffs[1]  # V at I=0

                        # Internal resistance is -slope (since V decreases as I increases)
                        battery_resistance = -slope

                        # Calculate R-squared
                        voltages_pred = np.polyval(coeffs, currents_filtered)
                        ss_res = np.sum((np.array(voltages_filtered) - voltages_pred) ** 2)
                        ss_tot = np.sum((np.array(voltages_filtered) - np.mean(voltages_filtered)) ** 2)
                        r_squared = 1 - (ss_res / ss_tot) if ss_tot > 0 else 0

                        summary["battery_resistance_ohm"] = float(battery_resistance)
                        summary["resistance_r_squared"] = float(r_squared)
                except Exception as e:
                    # If calculation fails, don't add resistance values
                    print(f"Warning: Could not calculate battery resistance: {e}")
        else:
            summary = {"total_readings": 0}
        if summary_extra:
            summary.update(summary_extra)

        test_data = {
            "test_panel_type": test_panel_type,
            "test_config": test_config,
            "battery_info": battery_info,
            "summary": summary,
            "readings": readings_data,
        }

        try:
            with open(output_path, 'w') as f:
                json.dump(test_data, f, indent=2)
            return str(output_path)
        except Exception:
            return None

    def _save_test_json(self, filename: Optional[str] = None) -> Optional[str]:
        """Save test data to JSON file (main thread version).

        Saves test configuration, battery info, and all logged readings.

        Args:
            filename: Optional filename to use. If None, uses the filename from automation panel.

        Returns:
            Path to saved file, or None if save failed
        """
        # Get test configuration and battery info from automation panel
        test_config = self.battery_capacity_panel.get_test_config()
        battery_info = self.battery_capacity_panel.get_battery_info()

        # Use provided filename or get from automation panel
        if filename is None:
            filename = self.battery_capacity_panel.filename_edit.text().strip()
            if not filename:
                filename = self.battery_capacity_panel.generate_test_filename()

        points = self.battery_capacity_panel.hppc_points
        summary_extra = {"hppc": [p.to_dict() for p in points]} if points else {}
        # The settings the check actually ran with (None: it did not run), not the current widgets
        test_config["hppc"] = self._hppc_config_used
        test_config["rate_steps"] = self._rate_config_used
        test_config["profile"] = self._profile_config_used
        if self._profile_config_used and self._profile_loops is not None:
            summary_extra["profile_loops"] = self._profile_loops
        if self._rate_plan is not None and self._accumulated_readings:
            # The test just run (a loaded file clears the plan): its last step ends with the data
            self.battery_capacity_panel.set_rate_results(
                self._rate_plan.results(self._accumulated_readings[-1].capacity_mah))
        if self.battery_capacity_panel.rate_results:
            summary_extra["rate_steps"] = [s.to_dict() for s in self.battery_capacity_panel.rate_results]
        summary_extra = summary_extra or None
        result = self._write_test_json(filename, test_config, battery_info,
                                       list(self._accumulated_readings), summary_extra=summary_extra)
        if result is None:
            self.statusbar.showMessage("Failed to save test data")
        return result

    @Slot()
    def _show_settings(self, tab_index: int = 0) -> None:
        """Show settings dialog, optionally opening a specific tab."""
        dialog = SettingsDialog(self.notifier, self,
                                notification_settings=dict(self._notification_settings),
                                database=self.database)
        dialog.tabs.setCurrentIndex(tab_index)
        if dialog.exec() == QDialog.Accepted:
            self._notification_settings = dialog._notification_settings
            self._save_notification_settings(self._notification_settings)
            self._update_notification_icons()

    def _update_main_group_title(self) -> None:
        """Update main group box title from device name or port list."""
        # If connected, use the port combo text (contains product name)
        port_text = self.control_panel.port_combo.currentText()
        if port_text and port_text != "No USB HID devices found" and port_text != "hidapi not installed":
            # Extract the product name (before any serial number in parentheses)
            name = port_text.split("(")[0].strip()
            self.main_group.setTitle(name)
        else:
            self.main_group.setTitle("Main")

    def _update_notification_icons(self) -> None:
        """Update ntfy/Pushover button colors based on current settings."""
        active = (
            "QPushButton { font-size: 10px; font-weight: bold; color: #4CAF50; "
            "border: 1px solid #4CAF50; border-radius: 3px; padding: 1px 4px; }"
            "QPushButton:hover { background: rgba(76,175,80,0.15); }"
        )
        inactive = (
            "QPushButton { font-size: 10px; font-weight: bold; color: #888; "
            "border: 1px solid #888; border-radius: 3px; padding: 1px 4px; }"
            "QPushButton:hover { background: rgba(128,128,128,0.15); }"
        )
        ns = self._notification_settings
        ntfy_on = ns.get("ntfy_enabled") and ns.get("ntfy_topic")
        self.ntfy_btn.setStyleSheet(active if ntfy_on else inactive)
        po_on = ns.get("pushover_enabled") and ns.get("pushover_user_key") and ns.get("pushover_app_token")
        self.pushover_btn.setStyleSheet(active if po_on else inactive)

    @Slot()
    def _show_notification_settings(self) -> None:
        """Show settings dialog with Notifications tab selected."""
        self._show_settings(tab_index=2)

    @Slot()
    def _show_device_settings(self) -> None:
        """Show device settings dialog."""
        dialog = DeviceSettingsDialog(self.device, self)
        dialog.exec()

    @Slot()
    def _show_database_dialog(self) -> None:
        """Show database management dialog."""
        dialog = DatabaseDialog(self.database, self)
        dialog.exec()

    def _launch_test_viewer(self) -> None:
        """Launch the Test Viewer application."""
        if getattr(sys, 'frozen', False):
            # In frozen builds, sys.executable is the app bundle — launch in-process
            self._launch_test_viewer_inprocess()
        else:
            self._launch_test_viewer_subprocess()

    def _launch_test_viewer_inprocess(self) -> None:
        """Launch the Test Viewer as an in-process window (for frozen builds)."""
        try:
            # If already open, just raise the window
            if hasattr(self, '_test_viewer_window') and self._test_viewer_window is not None:
                if self._test_viewer_window.isVisible():
                    self._test_viewer_window.raise_()
                    self._test_viewer_window.activateWindow()
                    return

            from ..viewer.main_window import ViewerMainWindow
            self._test_viewer_window = ViewerMainWindow()
            self._test_viewer_window.show()
        except Exception as e:
            QMessageBox.critical(
                self,
                "Launch Error",
                f"Failed to launch Test Viewer:\n{str(e)}"
            )

    def _launch_test_viewer_subprocess(self) -> None:
        """Launch the Test Viewer as a separate process (for dev/non-frozen)."""
        try:
            # Check if Test Viewer is already running
            if self._test_viewer_process is not None and self._test_viewer_process.poll() is None:
                # Process is still running, try to activate its window
                if sys.platform == 'darwin':
                    try:
                        activate_script = '''
                        tell application "System Events"
                            set processList to every process whose visible is true
                            repeat with proc in processList
                                try
                                    tell proc
                                        set windowList to every window
                                        repeat with win in windowList
                                            if name of win contains "Test Viewer" then
                                                set frontmost to true
                                                perform action "AXRaise" of win
                                                return
                                            end if
                                        end repeat
                                    end tell
                                end try
                            end repeat
                        end tell
                        '''
                        subprocess.run(['osascript', '-e', activate_script], check=False, timeout=2)
                    except Exception:
                        pass
                QMessageBox.information(
                    self,
                    "Test Viewer",
                    "Test Viewer is already running."
                )
                return

            # Launch Test Viewer as a separate process
            self._test_viewer_process = subprocess.Popen([sys.executable, "-m", "atorch.viewer"])
        except Exception as e:
            QMessageBox.critical(
                self,
                "Launch Error",
                f"Failed to launch Test Viewer:\n{str(e)}"
            )

    @Slot()
    def _show_about(self) -> None:
        """Show about dialog."""
        QMessageBox.about(
            self,
            "About Load Test Bench",
            "<h2>Load Test Bench</h2>"
            "<p><b>Version 1.0.0</b></p>"
            "<p>Test automation suite for the Load Test Bench electronic load.</p>"
            "<p>Features:</p>"
            "<ul>"
            "<li>Battery Capacity — discharge testing with mAh/Wh measurement</li>"
            "<li>Battery Load — voltage vs. load characterization</li>"
            "<li>Battery Charger — CC-CV charging profile analysis</li>"
            "<li>Real-time plotting with configurable axes</li>"
            "<li>Preset management and session persistence</li>"
            "<li>JSON, CSV, and Excel export</li>"
            "<li>SQLite database storage with history browser</li>"
            "</ul>"
            ""
            "<p>© 2026 • Built with PySide6 and pyqtgraph</p>"
            "<p>For help, see <b>Help → Test Bench Help</b></p>",
        )

    @Slot(bool)
    def _toggle_tooltips(self, enabled: bool) -> None:
        """Toggle tooltips on/off throughout the application.

        Args:
            enabled: True to show tooltips, False to hide them
        """
        # Save preference
        self._save_tooltip_preference(enabled)

        # Apply to all controls
        self._set_tooltips_enabled(enabled)

    def _save_tooltip_preference(self, enabled: bool) -> None:
        """Save tooltip preference to settings file.

        Args:
            enabled: True if tooltips are enabled
        """
        settings_file = get_data_dir() / "settings.json"

        # Load existing settings or create new
        settings = {}
        if settings_file.exists():
            try:
                with open(settings_file, 'r') as f:
                    settings = json.load(f)
            except Exception:
                pass

        # Update tooltip preference
        settings["tooltips_enabled"] = enabled

        # Save settings
        try:
            with open(settings_file, 'w') as f:
                json.dump(settings, f, indent=2)
        except Exception:
            pass

    def _load_tooltip_preference(self) -> bool:
        """Load tooltip preference from settings file.

        Returns:
            True if tooltips should be enabled (default), False otherwise
        """
        settings_file = get_data_dir() / "settings.json"

        if not settings_file.exists():
            return True  # Default to enabled

        try:
            with open(settings_file, 'r') as f:
                settings = json.load(f)
                return settings.get("tooltips_enabled", True)
        except Exception:
            return True  # Default to enabled on error

    def _save_notification_settings(self, notif: dict) -> None:
        """Save notification settings to settings.json."""
        settings_file = get_data_dir() / "settings.json"

        settings = {}
        if settings_file.exists():
            try:
                with open(settings_file, 'r') as f:
                    settings = json.load(f)
            except Exception:
                pass

        settings["notifications"] = notif
        try:
            with open(settings_file, 'w') as f:
                json.dump(settings, f, indent=2)
        except Exception:
            pass

    def _save_automation_panel_state(self) -> None:
        """Save automation panel state (selected tab, collapsed) to settings.json."""
        settings_file = get_data_dir() / "settings.json"

        settings = {}
        if settings_file.exists():
            try:
                with open(settings_file, 'r') as f:
                    settings = json.load(f)
            except Exception:
                pass

        settings["automation_tab_index"] = self.bottom_tabs.currentIndex()
        # By name: the index changes when a tab is added
        settings["automation_tab_name"] = self.bottom_tabs.tabText(self.bottom_tabs.currentIndex())
        settings["automation_collapsed"] = not self.bottom_tabs.isVisible()

        try:
            with open(settings_file, 'w') as f:
                json.dump(settings, f, indent=2)
        except Exception:
            pass

    def _restore_automation_panel_state(self) -> None:
        """Restore automation panel state from settings.json."""
        settings_file = get_data_dir() / "settings.json"

        if not settings_file.exists():
            return

        try:
            with open(settings_file, 'r') as f:
                settings = json.load(f)
        except Exception:
            return

        # Restore selected tab
        tab_index = settings.get("automation_tab_index", 0)
        tab_names = [self.bottom_tabs.tabText(i) for i in range(self.bottom_tabs.count())]
        if settings.get("automation_tab_name") in tab_names:
            tab_index = tab_names.index(settings["automation_tab_name"])
        elif isinstance(tab_index, int) and 0 <= tab_index < len(self.LEGACY_TAB_NAMES):
            # Saved by index only, before tabs were added: the index meant this tab then
            legacy = self.LEGACY_TAB_NAMES[tab_index]
            tab_index = tab_names.index(legacy) if legacy in tab_names else 0
        if isinstance(tab_index, int) and 0 <= tab_index < self.bottom_tabs.count():
            self.bottom_tabs.setCurrentIndex(tab_index)

        # Restore collapsed state
        if settings.get("automation_collapsed", False):
            self._toggle_battery_capacity_panel()

    def _load_notification_settings(self) -> dict:
        """Load notification settings from settings.json."""
        settings_file = get_data_dir() / "settings.json"
        defaults = {
            "ntfy_enabled": False,
            "ntfy_server": "https://ntfy.sh",
            "ntfy_topic": "",
            "pushover_enabled": False,
            "pushover_user_key": "",
            "pushover_app_token": "",
            "notify_test_started": False,
            "notify_test_ended": True,
            "notify_test_aborted": True,
            "start_delay": 3,
            "ext_temp_cutoff_enabled": False,
            "ext_temp_cutoff_c": DEFAULT_LIMIT_C,
        }
        if not settings_file.exists():
            return defaults
        try:
            with open(settings_file, 'r') as f:
                settings = json.load(f)
                stored = settings.get("notifications", {})
                # Merge with defaults so missing keys get default values
                return {**defaults, **stored}
        except Exception:
            return defaults

    def _set_tooltips_enabled(self, enabled: bool) -> None:
        """Enable or disable all tooltips in the application.

        Args:
            enabled: True to show tooltips, False to hide them
        """
        # Control Panel
        for widget in [
            self.control_panel.port_combo,
            self.control_panel.refresh_btn,
            self.control_panel.connect_btn,
            self.control_panel.disconnect_btn,
            self.control_panel.cc_btn,
            self.control_panel.cp_btn,
            self.control_panel.cv_btn,
            self.control_panel.cr_btn,
            self.control_panel.power_switch,
            self.control_panel.current_spin,
            self.control_panel.set_current_btn,
            self.control_panel.power_spin,
            self.control_panel.set_power_btn,
            self.control_panel.voltage_spin,
            self.control_panel.set_voltage_btn,
            self.control_panel.resistance_spin,
            self.control_panel.set_resistance_btn,
            self.control_panel.cutoff_spin,
            self.control_panel.set_cutoff_btn,
            self.control_panel.discharge_hours_spin,
            self.control_panel.discharge_mins_spin,
            self.control_panel.set_discharge_btn,
        ]:
            if enabled:
                # Restore original tooltip (stored in whatsThis)
                widget.setToolTip(widget.whatsThis() if widget.whatsThis() else widget.toolTip())
            else:
                # Save current tooltip to whatsThis and clear tooltip
                if widget.toolTip() and not widget.whatsThis():
                    widget.setWhatsThis(widget.toolTip())
                widget.setToolTip("")

        # Preset current buttons
        for i in range(self.control_panel.preset_btns.count()):
            widget = self.control_panel.preset_btns.itemAt(i).widget()
            if widget:
                if enabled:
                    widget.setToolTip(widget.whatsThis() if widget.whatsThis() else widget.toolTip())
                else:
                    if widget.toolTip() and not widget.whatsThis():
                        widget.setWhatsThis(widget.toolTip())
                    widget.setToolTip("")

        # Status Panel
        for widget in [
            self.status_panel.log_switch,
            self.status_panel.sample_time_combo,
            self.status_panel.save_btn,
            self.status_panel.clear_log_btn,
            self.status_panel.clear_btn,
        ]:
            if enabled:
                widget.setToolTip(widget.whatsThis() if widget.whatsThis() else widget.toolTip())
            else:
                if widget.toolTip() and not widget.whatsThis():
                    widget.setWhatsThis(widget.toolTip())
                widget.setToolTip("")

    @Slot()
    def _show_help(self) -> None:
        """Open help documentation in the system browser."""
        self._open_help_html()

    @Slot()
    def _show_connection_troubleshooting(self) -> None:
        """Open USB connection troubleshooting in the system browser."""
        self._open_help_html("troubleshooting")

    def _open_help_html(self, anchor: str = "") -> None:
        """Open the standalone help HTML file in the system browser.

        Args:
            anchor: Optional anchor to scroll to (e.g. "troubleshooting")
        """
        help_path = Path(__file__).parent.parent.parent / "resources" / "help" / "help.html"
        if getattr(sys, "frozen", False):
            help_path = Path(sys._MEIPASS) / "resources" / "help" / "help.html"
        url = QUrl.fromLocalFile(str(help_path))
        if anchor:
            url.setFragment(anchor)
        QDesktopServices.openUrl(url)

    @Slot(int)
    def _on_tab_changed(self, index: int) -> None:
        """Handle tab change - refresh history panel when it's activated.

        Args:
            index: The index of the newly activated tab
        """
        # Check if the History tab was activated (it's the last tab)
        if index == self.bottom_tabs.count() - 1:
            self.history_panel.refresh()

        self._save_automation_panel_state()

    @Slot(str, str)
    def _on_history_json_selected(self, file_path: str, test_panel_type: str) -> None:
        """Handle JSON file selection from history panel.

        Args:
            file_path: Path to the JSON file
            test_panel_type: Type of test panel (battery_capacity, battery_load, etc.)
        """
        # Map test panel types to their panel widgets
        panel_type_to_widget = {
            "battery_capacity": self.battery_capacity_panel,
            "battery_load": self.battery_load_panel,
            "battery_charger": self.battery_charger_panel,
            "charger": self.charger_panel,
            "power_bank": self.power_bank_panel,
            "monitor": self.monitor_panel,
        }

        # Switch to the appropriate tab by widget lookup (not index)
        widget = panel_type_to_widget.get(test_panel_type)
        if widget is not None:
            tab_index = self.bottom_tabs.indexOf(widget)
            if tab_index >= 0:
                self.bottom_tabs.setCurrentIndex(tab_index)

        # Only load data for battery_capacity, battery_load, battery_charger, charger, and power_bank types (others are placeholders)
        if test_panel_type not in ("battery_capacity", "battery_load", "battery_charger", "charger", "power_bank",
                                   "monitor"):
            self.statusbar.showMessage(f"Selected {test_panel_type.replace('_', ' ').title()} test file (panel not yet implemented)")
            return

        try:
            with open(file_path, 'r') as f:
                data = json.load(f)
        except Exception as e:
            QMessageBox.warning(self, "Load Error", f"Failed to load file: {e}")
            return

        # Handle battery_charger test type
        if test_panel_type == "battery_charger":
            self._load_battery_charger_history(file_path, data)
            return

        # Handle charger test type
        if test_panel_type == "charger":
            self._load_charger_history(file_path, data)
            return

        # Handle battery_load test type
        if test_panel_type == "battery_load":
            self._load_battery_load_history(file_path, data)
            return

        # Handle power_bank test type
        if test_panel_type == "power_bank":
            self._load_power_bank_history(file_path, data)
            return

        if test_panel_type == "monitor":
            self.monitor_panel.load_saved(data)
            self._set_monitor_plot_axes()
            readings = data.get("readings", [])
            if readings:
                self._on_session_loaded(readings)
            self.statusbar.showMessage(f"Loaded Monitor run: {Path(file_path).name}")
            return

        # Load test configuration into automation panel
        self.battery_capacity_panel._loading_settings = True
        try:
            test_config = data.get("test_config", {})
            if "discharge_type_index" in test_config:
                self.battery_capacity_panel.type_combo.setCurrentIndex(test_config["discharge_type_index"])
            elif "discharge_type" in test_config:
                type_map = {"CC": 0, "CP": 1, "CR": 2}
                self.battery_capacity_panel.type_combo.setCurrentIndex(type_map.get(test_config["discharge_type"], 0))
            if "value" in test_config:
                self.battery_capacity_panel.value_spin.setValue(test_config["value"])
            if "voltage_cutoff" in test_config:
                self.battery_capacity_panel.cutoff_spin.setValue(test_config["voltage_cutoff"])
            if "timed" in test_config:
                self.battery_capacity_panel.timed_checkbox.setChecked(test_config["timed"])
            if "duration_seconds" in test_config:
                self.battery_capacity_panel.duration_spin.setValue(test_config["duration_seconds"])

            # Load battery info
            battery_info = data.get("battery_info", {})
            if battery_info:
                self.battery_capacity_panel.set_battery_info(battery_info)
            self.battery_capacity_panel.set_hppc_points((data.get("summary") or {}).get("hppc"))
            self.battery_capacity_panel.set_hppc_config(test_config.get("hppc"))
            self._hppc_config_used = test_config.get("hppc")  # Save writes the loaded file's settings back
            self.battery_capacity_panel.set_rate_results((data.get("summary") or {}).get("rate_steps"))
            self._rate_plan = None  # The panel now shows the loaded file's steps
            self._rate_config_used = test_config.get("rate_steps")
            self.battery_capacity_panel.set_rate_config(test_config.get("rate_steps"))
            profile = test_config.get("profile") if isinstance(test_config.get("profile"), dict) else None
            if profile:  # Keep the user's profile when the loaded test has none
                self.battery_capacity_panel.set_profile(profile.get("segments"), profile.get("file", ""))
            self._profile_config_used = profile
            self._profile_loops = (data.get("summary") or {}).get("profile_loops")

            # Update filename
            self.battery_capacity_panel.filename_edit.setText(Path(file_path).name)

            # Set graph axes for battery capacity (Voltage vs Time)
            self.plot_panel.x_axis_combo.setCurrentText("Time")
            # Set Y axis to Voltage
            if "Y" in self.plot_panel._axis_dropdowns:
                self.plot_panel._axis_dropdowns["Y"].setCurrentText("Voltage")
                self.plot_panel._axis_checkboxes["Y"].setChecked(True)

            # Load readings for display
            readings = data.get("readings", [])
            if readings:
                self._on_session_loaded(readings)
                # Update test summary with loaded data
                self.battery_capacity_panel._update_summary_from_readings(readings)

            self.statusbar.showMessage(f"Loaded Battery Capacity test: {Path(file_path).name}")

        finally:
            self.battery_capacity_panel._loading_settings = False

    def _load_battery_load_history(self, file_path: str, data: dict) -> None:
        """Load battery load test data from history.

        Args:
            file_path: Path to the JSON file
            data: Parsed JSON data
        """
        # Load test configuration into battery load panel
        self.battery_load_panel._loading_settings = True
        try:
            # The loaded verdict (completed, pulse result) is what Save writes back
            self.battery_load_panel.restore_saved_result(data.get("summary", {}), data.get("readings", []))
            test_config = data.get("test_config", {})
            if "load_type" in test_config:
                self.battery_load_panel.load_type_combo.setCurrentText(test_config["load_type"])
            if "min" in test_config:
                self.battery_load_panel.min_spin.setValue(test_config["min"])
            if "max" in test_config:
                self.battery_load_panel.max_spin.setValue(test_config["max"])
            if "num_steps" in test_config:
                self.battery_load_panel.num_steps_spin.setValue(test_config["num_steps"])
            # Support both old "settle_time" and new "dwell_time" for backwards compatibility
            if "dwell_time" in test_config:
                self.battery_load_panel.dwell_time_spin.setValue(test_config["dwell_time"])
            elif "settle_time" in test_config:
                self.battery_load_panel.dwell_time_spin.setValue(test_config["settle_time"])
            if "voltage_cutoff" in test_config:
                self.battery_load_panel.v_cutoff_spin.setValue(test_config["voltage_cutoff"])
            if "pulse_width_ms" in test_config:
                self.battery_load_panel.pulse_width_spin.setValue(int(test_config["pulse_width_ms"]))

            # Load battery info
            battery_info = data.get("battery_info", {})
            if battery_info:
                self.battery_load_panel.battery_info_widget.set_battery_info(battery_info)

            # Update filename
            self.battery_load_panel.filename_edit.setText(Path(file_path).name)

            # Set graph axes based on load type
            load_type = test_config.get("load_type", "Current")
            x_axis_map = {
                "Current": "Current",
                "Power": "Power",
                "Resistance": "R Load",
                "Pulse": "Time",
            }
            x_axis = x_axis_map.get(load_type, "Current")
            self.plot_panel.x_axis_combo.setCurrentText(x_axis)

            # Enable Voltage on Y-axis for battery load tests
            if "Y" in self.plot_panel._axis_dropdowns:
                self.plot_panel._axis_dropdowns["Y"].setCurrentText("Voltage")
                self.plot_panel._axis_checkboxes["Y"].setChecked(True)

            # Load readings for display
            readings = data.get("readings", [])
            if readings:
                self._on_session_loaded(readings)

                # Calculate and update Test Summary
                summary = data.get("summary", {})
                resistance_ohm = summary.get("battery_resistance_ohm")
                r_squared = summary.get("resistance_r_squared")

                # If resistance not in file, calculate it now
                if resistance_ohm is None and len(readings) >= 2:
                    try:
                        import numpy as np
                        # Extract current and voltage data
                        currents = [r.get("current_a", 0) for r in readings]
                        voltages = [r.get("voltage_v", 0) for r in readings]

                        # Filter out zero current readings
                        valid_points = [(c, v) for c, v in zip(currents, voltages) if c > 0]

                        if len(valid_points) >= 2:
                            currents_filtered = [c for c, v in valid_points]
                            voltages_filtered = [v for c, v in valid_points]

                            # Linear fit: voltage = intercept + slope * current
                            coeffs = np.polyfit(currents_filtered, voltages_filtered, 1)
                            slope = coeffs[0]
                            resistance_ohm = -slope  # Internal resistance is -slope

                            # Calculate R-squared
                            voltages_pred = np.polyval(coeffs, currents_filtered)
                            ss_res = np.sum((np.array(voltages_filtered) - voltages_pred) ** 2)
                            ss_tot = np.sum((np.array(voltages_filtered) - np.mean(voltages_filtered)) ** 2)
                            r_squared = 1 - (ss_res / ss_tot) if ss_tot > 0 else 0

                            # Update the JSON file with calculated values
                            if "summary" not in data:
                                data["summary"] = {}
                            data["summary"]["battery_resistance_ohm"] = float(resistance_ohm)
                            data["summary"]["resistance_r_squared"] = float(r_squared)

                            try:
                                with open(file_path, 'w') as f:
                                    json.dump(data, f, indent=2)
                            except Exception as e:
                                print(f"Warning: Could not update JSON file with resistance: {e}")
                    except Exception as e:
                        print(f"Warning: Could not calculate battery resistance: {e}")

                # Update Test Summary table
                runtime_s = summary.get("total_runtime_seconds", 0)
                if (not runtime_s or runtime_s < 0) and readings:
                    runtime_s = active_seconds(readings)

                self.battery_load_panel.update_test_summary(
                    runtime_s=runtime_s,
                    load_type=test_config.get("load_type", "Current"),
                    min_val=test_config.get("min", 0),
                    max_val=test_config.get("max", 0),
                    resistance_ohm=resistance_ohm,
                    r_squared=r_squared,
                    max_voltage_v=max((r.get("voltage_v") for r in readings if r.get("voltage_v")), default=None),
                    battery_info=battery_info,
                    completed=summary.get("completed"),
                    max_current_a=max((r.get("current_a") or 0 for r in readings), default=None),
                    levels=current_levels(r.get("current_a") for r in readings),
                    steps=step_resistances((r.get("current_a"), r.get("voltage_v")) for r in readings),
                    battery_temp_c=loaded_temperature(readings),
                    pulse_result=summary.get("pulse_result"),
                    samples=[(r.get("current_a"), r.get("voltage_v")) for r in readings],
                )

            self.statusbar.showMessage(f"Loaded Battery Load test: {Path(file_path).name}")

        finally:
            self.battery_load_panel._loading_settings = False

    def _load_power_bank_history(self, file_path: str, data: dict) -> None:
        """Load power bank test data from history.

        Args:
            file_path: Path to the JSON file
            data: Parsed JSON data
        """
        # Load test configuration into power bank panel
        self.power_bank_panel._loading_settings = True
        try:
            test_config = data.get("test_config", {})
            if "load_type_index" in test_config:
                self.power_bank_panel.type_combo.setCurrentIndex(test_config["load_type_index"])
            elif "output_voltage_index" in test_config:
                pass  # Legacy field, ignore
            if "value" in test_config:
                self.power_bank_panel.value_spin.setValue(test_config["value"])
            elif "current" in test_config:
                self.power_bank_panel.value_spin.setValue(test_config["current"])
            if "voltage_cutoff" in test_config:
                self.power_bank_panel.cutoff_spin.setValue(test_config["voltage_cutoff"])
            if "timed" in test_config:
                self.power_bank_panel.timed_checkbox.setChecked(test_config["timed"])
            if "duration_seconds" in test_config:
                self.power_bank_panel.duration_spin.setValue(test_config["duration_seconds"])
                self.power_bank_panel._sync_hours_minutes()

            # Load power bank info
            power_bank_info = data.get("power_bank_info", {})
            if "name" in power_bank_info:
                self.power_bank_panel.power_bank_name_edit.setText(power_bank_info["name"])
            if "manufacturer" in power_bank_info:
                self.power_bank_panel.manufacturer_edit.setText(power_bank_info["manufacturer"])
            if "model" in power_bank_info:
                self.power_bank_panel.model_edit.setText(power_bank_info["model"])
            if "serial_number" in power_bank_info:
                self.power_bank_panel.serial_number_edit.setText(power_bank_info["serial_number"])
            if "rated_capacity_mah" in power_bank_info:
                self.power_bank_panel.rated_capacity_spin.setValue(power_bank_info["rated_capacity_mah"])
            if "rated_energy_wh" in power_bank_info:
                self.power_bank_panel.rated_energy_spin.setValue(power_bank_info["rated_energy_wh"])
            if "max_output_power_w" in power_bank_info:
                self.power_bank_panel.max_output_power_spin.setValue(power_bank_info["max_output_power_w"])
            if "notes" in power_bank_info:
                self.power_bank_panel.notes_edit.setPlainText(power_bank_info["notes"])

            # Update filename
            self.power_bank_panel.filename_edit.setText(Path(file_path).name)

            # Set graph axes for power bank tests (Time vs Voltage)
            self.plot_panel.x_axis_combo.setCurrentText("Time")
            if "Y" in self.plot_panel._axis_dropdowns:
                self.plot_panel._axis_dropdowns["Y"].setCurrentText("Voltage")
                self.plot_panel._axis_checkboxes["Y"].setChecked(True)

            # Load readings for display
            readings = data.get("readings", [])
            if readings:
                self._on_session_loaded(readings)

            self.statusbar.showMessage(f"Loaded Power Bank Capacity test: {Path(file_path).name}")

        finally:
            self.power_bank_panel._loading_settings = False

    def _load_charger_history(self, file_path: str, data: dict) -> None:
        """Load charger test data from history.

        Args:
            file_path: Path to the JSON file
            data: Parsed JSON data
        """
        # Load test configuration into charger panel
        self.charger_panel._loading_settings = True
        try:
            test_config = data.get("test_config", {})
            if "load_type" in test_config:
                self.charger_panel.load_type_combo.setCurrentText(test_config["load_type"])
            if "min" in test_config:
                self.charger_panel.min_spin.setValue(test_config["min"])
            if "max" in test_config:
                self.charger_panel.max_spin.setValue(test_config["max"])
            if "num_steps" in test_config:
                self.charger_panel.num_steps_spin.setValue(test_config["num_steps"])
            if "dwell_time" in test_config:
                self.charger_panel.dwell_time_spin.setValue(test_config["dwell_time"])

            # Load charger info
            charger_info = data.get("charger_info", {})
            if "name" in charger_info:
                self.charger_panel.charger_name_edit.setText(charger_info["name"])
            if "manufacturer" in charger_info:
                self.charger_panel.manufacturer_edit.setText(charger_info["manufacturer"])
            if "model" in charger_info:
                self.charger_panel.model_edit.setText(charger_info["model"])
            if "rated_output_w" in charger_info:
                self.charger_panel.rated_output_spin.setValue(charger_info["rated_output_w"])
            if "rated_voltage_v" in charger_info:
                self.charger_panel.rated_voltage_spin.setValue(charger_info["rated_voltage_v"])
            if "rated_current_a" in charger_info:
                self.charger_panel.rated_current_spin.setValue(charger_info["rated_current_a"])
            if "usb_ports" in charger_info:
                self.charger_panel.usb_ports_edit.setText(charger_info["usb_ports"])
            if "usb_pd" in charger_info:
                self.charger_panel.usb_pd_checkbox.setChecked(charger_info["usb_pd"])
            if "gan" in charger_info:
                self.charger_panel.gan_checkbox.setChecked(charger_info["gan"])
            if "notes" in charger_info:
                self.charger_panel.notes_edit.setPlainText(charger_info["notes"])

            # Update filename
            self.charger_panel.filename_edit.setText(Path(file_path).name)

            # Set graph axes based on load type (similar to battery load)
            load_type = test_config.get("load_type", "Current")
            x_axis_map = {
                "Current": "Current",
                "Power": "Power",
                "Resistance": "R Load",
            }
            x_axis = x_axis_map.get(load_type, "Current")
            self.plot_panel.x_axis_combo.setCurrentText(x_axis)

            # Enable Voltage on Y-axis for charger tests
            if "Y" in self.plot_panel._axis_dropdowns:
                self.plot_panel._axis_dropdowns["Y"].setCurrentText("Voltage")
                self.plot_panel._axis_checkboxes["Y"].setChecked(True)

            # Load readings for display
            readings = data.get("readings", [])
            if readings:
                self._on_session_loaded(readings)

            self.statusbar.showMessage(f"Loaded Charger test: {Path(file_path).name}")

        finally:
            self.charger_panel._loading_settings = False

    def _load_battery_charger_history(self, file_path: str, data: dict) -> None:
        """Load battery charger test data from history.

        Args:
            file_path: Path to the JSON file
            data: Parsed JSON data
        """
        # Load test configuration into battery charger panel
        self.battery_charger_panel._loading_settings = True
        try:
            test_config = data.get("test_config", {})
            if "chemistry" in test_config:
                self.battery_charger_panel.chemistry_combo.setCurrentText(test_config["chemistry"])
            if "min_voltage" in test_config:
                self.battery_charger_panel.min_voltage_spin.setValue(test_config["min_voltage"])
            if "max_voltage" in test_config:
                self.battery_charger_panel.max_voltage_spin.setValue(test_config["max_voltage"])
            if "num_steps" in test_config:
                self.battery_charger_panel.num_steps_spin.setValue(test_config["num_steps"])
            if "dwell_time" in test_config:
                self.battery_charger_panel.dwell_time_spin.setValue(test_config["dwell_time"])

            # Load charger info
            charger_info = data.get("charger_info", {})
            if "name" in charger_info:
                self.battery_charger_panel.charger_name_edit.setText(charger_info["name"])
            if "manufacturer" in charger_info:
                self.battery_charger_panel.manufacturer_edit.setText(charger_info["manufacturer"])
            if "model" in charger_info:
                self.battery_charger_panel.model_edit.setText(charger_info["model"])
            if "chemistry" in charger_info:
                self.battery_charger_panel.charger_chemistry_combo.setCurrentText(charger_info["chemistry"])
            if "rated_output_current_a" in charger_info:
                self.battery_charger_panel.rated_current_spin.setValue(charger_info["rated_output_current_a"])
            if "rated_voltage_v" in charger_info:
                self.battery_charger_panel.rated_voltage_spin.setValue(charger_info["rated_voltage_v"])
            if "notes" in charger_info:
                self.battery_charger_panel.charger_notes_edit.setPlainText(charger_info["notes"])

            # Update filename
            self.battery_charger_panel.filename_edit.setText(Path(file_path).name)

            # Set graph axes for battery charger tests (Voltage vs Current)
            self.plot_panel.x_axis_combo.setCurrentText("Voltage")
            if "Y" in self.plot_panel._axis_dropdowns:
                self.plot_panel._axis_dropdowns["Y"].setCurrentText("Current")
                self.plot_panel._axis_checkboxes["Y"].setChecked(True)

            # Load readings for display
            readings = data.get("readings", [])
            if readings:
                self._on_session_loaded(readings)

            self.statusbar.showMessage(f"Loaded Battery Charger test: {Path(file_path).name}")

        finally:
            self.battery_charger_panel._loading_settings = False

    @Slot()
    def _sync_battery_info_on_startup(self) -> None:
        """Sync battery info on startup using most recently modified session file."""
        data_dir = get_data_dir()
        capacity_session = data_dir / "sessions" / "battery_capacity_session.json"
        load_session = data_dir / "sessions" / "battery_load_session.json"

        # Determine which session file was modified most recently
        capacity_mtime = capacity_session.stat().st_mtime if capacity_session.exists() else 0
        load_mtime = load_session.stat().st_mtime if load_session.exists() else 0

        # Sync from the more recently modified session file
        if capacity_mtime >= load_mtime:
            # Battery Capacity is more recent, sync to Battery Load
            self._sync_battery_info_to_load()
        else:
            # Battery Load is more recent, sync to Battery Capacity
            self._sync_battery_info_to_capacity()

    def _sync_battery_info_to_load(self) -> None:
        """Sync battery info from Battery Capacity panel to Battery Load panel."""
        # Avoid sync loops - check if battery load panel is currently loading settings
        if not self.battery_load_panel._loading_settings:
            battery_info = self.battery_capacity_panel.get_battery_info()
            self.battery_load_panel.battery_info_widget.set_battery_info(battery_info)

            # Also sync the preset dropdown selection
            src_widget = self.battery_capacity_panel.battery_info_widget
            preset_name = src_widget.presets_combo.currentText()
            if preset_name and not preset_name.startswith("---"):
                self.battery_load_panel.battery_info_widget.select_preset(preset_name)
            else:
                # No preset (e.g. only the category was changed): mirror that
                self.battery_load_panel.battery_info_widget.clear_preset(src_widget.category_combo.currentText())

    @Slot()
    def _sync_battery_info_to_capacity(self) -> None:
        """Sync battery info from Battery Load panel to Battery Capacity panel."""
        # Avoid sync loops - check if automation panel is currently loading settings
        if not self.battery_capacity_panel._loading_settings:
            battery_info = self.battery_load_panel.battery_info_widget.get_battery_info()
            self.battery_capacity_panel.set_battery_info(battery_info)

            # Also sync the preset dropdown selection
            src_widget = self.battery_load_panel.battery_info_widget
            preset_name = src_widget.presets_combo.currentText()
            if preset_name and not preset_name.startswith("---"):
                self.battery_capacity_panel.battery_info_widget.select_preset(preset_name)
            else:
                # No preset (e.g. only the category was changed): mirror that
                self.battery_capacity_panel.battery_info_widget.clear_preset(src_widget.category_combo.currentText())

    @Slot(int, float, float, int)
    def _on_automation_start(self, discharge_type: int, value: float, voltage_cutoff: float, duration_s: int) -> None:
        """Handle test start request from automation panel.

        Args:
            discharge_type: 0=CC, 1=CP, 2=CR
            value: Current (A), Power (W), or Resistance (Ω) depending on type
            voltage_cutoff: Voltage cutoff in V
            duration_s: Duration in seconds (0 for no limit)
        """
        if discharge_type == 0 and value == 0 and voltage_cutoff == 0:
            # Cancel start delay timer if active
            if hasattr(self, '_start_delay_timer') and self._start_delay_timer is not None:
                self._start_delay_timer.stop()
                self._start_delay_timer.deleteLater()
                self._start_delay_timer = None
            # Stop request - turn off the load, save data and turn off logging
            if self.device and self.device.is_connected:
                self.device.turn_off()
                self.control_panel.power_switch.setChecked(False)
            num_readings = len(self._accumulated_readings)
            saved_path = None
            if self._test_logging:
                # Save test data to JSON if auto-save is enabled
                if self.battery_capacity_panel.autosave_checkbox.isChecked():
                    saved_path = self._save_test_json()
                self._stop_test_logging()
            self._enable_controls_after_test()

            # Always send notification when test stops (even if load-off abort already disabled logging)
            bat_name = self.battery_capacity_panel.battery_info_widget.battery_name_edit.text().strip() or "Battery"
            now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
            runtime_txt = self.battery_capacity_panel.summary_runtime_item.text()
            capacity_txt = self.battery_capacity_panel.summary_capacity_item.text()
            energy_txt = self.battery_capacity_panel.summary_energy_item.text()
            voltage_txt = self.battery_capacity_panel.summary_voltage_item.text()
            msg = (
                f"Battery Capacity test on {bat_name} ended at {now_str}\n"
                f"Runtime: {runtime_txt}, Capacity: {capacity_txt}, "
                f"Energy: {energy_txt}, Median V: {voltage_txt}"
            )
            push_status = self._send_notification("Load Test Bench", msg, event="ended")
            parts = [f"Test ended. Logged {num_readings} readings."]
            if saved_path:
                parts.append(f"Auto-saved {Path(saved_path).name}.")
            parts.append(push_status + ".")
            self.statusbar.showMessage(" ".join(parts))
            return

        # Auto-connect if DL24 device detected and not connected
        if not self.device or not self.device.is_connected:
            if not self._try_auto_connect():
                # After the panel's own _update_ui_running(), which follows this signal
                QTimer.singleShot(0, self.battery_capacity_panel._update_ui_stopped)
                return
        if not self._confirm_temp_probe():
            QTimer.singleShot(0, self.battery_capacity_panel._update_ui_stopped)
            return

        # Turn off load first to ensure known starting state
        if self.device and self.device.is_connected:
            self.device.turn_off()
            self.control_panel.power_switch.setChecked(False)

        # Clear data and previous session before starting new test
        self._clear_data()
        self._last_completed_session = None

        # Clear device counters (mAh, Wh, time)
        self.device.reset_counters()

        # Set mode and value based on discharge type
        mode_names = {0: "CC", 2: "CR"}
        if discharge_type == 0:  # Constant Current
            self.control_panel.mode_btn_group.button(0).setChecked(True)  # CC button
            self.control_panel.current_spin.setValue(value)
            self.device.set_current(value)
            mode_str = f"{value}A"
        elif discharge_type == 2:  # Constant Resistance
            self.control_panel.mode_btn_group.button(3).setChecked(True)  # CR button
            self.control_panel.resistance_spin.setValue(value)
            self.device.set_resistance(value)
            mode_str = f"{value}Ω"

        # Resistance check: pulses during the test (CC only, needs current control and the nominal capacity)
        self._hppc = None
        hppc = self.battery_capacity_panel.hppc_config() if discharge_type == 0 and not self._is_ble() else None
        nominal = self.battery_capacity_panel.get_battery_info().get("nominal_capacity_mah") or 0
        if hppc is not None and nominal > 0 and hppc["pulse_a"] > value:
            self._hppc = HppcRunner(nominal, hppc["step_pct"], value, hppc["pulse_a"], hppc["pulse_s"],
                                    voltage_cutoff)
        self._hppc_config_used = hppc if self._hppc is not None else None  # Saved with the results
        # Rate steps: continue at lower currents after each cutoff
        self._rate_plan = None
        rates = self.battery_capacity_panel.rate_config() if discharge_type == 0 and not self._is_ble() else None
        if rates is not None:
            self._rate_plan = RatePlan(value, rates["currents"], rates["rest_s"])
        self._rate_config_used = rates
        # Load profile: the current follows the profile's segments (started at the first segment)
        profile = self.battery_capacity_panel.profile_config() if discharge_type == 0 and not self._is_ble() else None
        self._profile = ProfileRunner(profile["segments"]) if profile else None
        self._profile_loops = 0 if profile else None
        self._profile_config_used = profile  # Saved with the results (not the widgets at save time)

        # Set voltage cutoff in control panel and device
        self.control_panel.cutoff_spin.setValue(voltage_cutoff)
        self.device.set_voltage_cutoff(voltage_cutoff)

        # Always send discharge time to device (0h 0m clears any previous limit)
        hours = duration_s // 3600 if duration_s > 0 else 0
        minutes = (duration_s % 3600) // 60 if duration_s > 0 else 0
        self.control_panel.discharge_hours_spin.setValue(hours)
        self.control_panel.discharge_mins_spin.setValue(minutes)
        if hasattr(self.device, 'set_discharge_time'):
            self.device.set_discharge_time(hours, minutes)

        # Configure plot for Battery Capacity test: Time vs Voltage
        self.plot_panel.x_axis_combo.setCurrentText("Time")
        if "Y" in self.plot_panel._axis_dropdowns:
            self.plot_panel._axis_dropdowns["Y"].setCurrentText("Voltage")
            self.plot_panel._axis_checkboxes["Y"].setChecked(True)

        # Lock UI controls during test
        self._disable_controls_during_test()

        # Get start delay from Settings
        start_delay = self._notification_settings.get("start_delay", 3)

        # Start test logging
        if not self._test_logging:
            bat_name = self.battery_capacity_panel.battery_info_widget.battery_name_edit.text().strip() or "Battery"
            self._start_test_logging(
                "battery_capacity",
                f"Battery Capacity: {bat_name} {self._logging_start_time or datetime.now():%Y-%m-%d %H:%M}",
            )
            if start_delay > 0:
                # Set up countdown timer to turn on load after delay
                self._start_delay_remaining = start_delay
                self.battery_capacity_panel.update_start_delay_countdown(start_delay)
                self._start_delay_timer = QTimer(self)
                self._start_delay_timer.timeout.connect(self._on_start_delay_tick)
                self._start_delay_timer.start(1000)
                self.statusbar.showMessage(
                    f"Test started: {self._setpoint_text(mode_names[discharge_type], mode_str)}, "
                    f"{self._cutoff_text(voltage_cutoff)} (load on in {start_delay}s)"
                )
            else:
                # No delay — turn on load immediately
                if not self._capacity_cutoff_still_safe():
                    return
                if self.device and self.device.is_connected:
                    self.device.turn_on()
                    self.control_panel.power_switch.setChecked(True)
                import time as _time
                self._logging_started_at = _time.time()
                self.statusbar.showMessage(
                    f"Test started: {self._setpoint_text(mode_names[discharge_type], mode_str)}, "
                    f"{self._cutoff_text(voltage_cutoff)}"
                )

            # Send "started" notification
            now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
            self._send_notification(
                "Load Test Bench",
                f"Battery Capacity test on {bat_name} started at {now_str}",
                event="started",
            )

    @Slot()
    def _on_start_delay_tick(self) -> None:
        """Handle start delay countdown tick (called every 1s)."""
        self._start_delay_remaining -= 1
        if self._start_delay_remaining <= 0:
            # Delay complete - turn on the load
            self._start_delay_timer.stop()
            self._start_delay_timer.deleteLater()
            self._start_delay_timer = None
            if not self._capacity_cutoff_still_safe():
                return
            if self.device and self.device.is_connected:
                self.device.turn_on()
                self.control_panel.power_switch.setChecked(True)
            # Reset grace period start so load-off detection starts fresh
            import time as _time
            self._logging_started_at = _time.time()
            self.battery_capacity_panel.status_label.setText("Running")
            self.battery_capacity_panel.status_label.setStyleSheet("color: orange; font-weight: bold;")
            self.statusbar.showMessage("Load turned on")
        else:
            # Update countdown
            self.battery_capacity_panel.update_start_delay_countdown(self._start_delay_remaining)

    @Slot()
    def _on_pb_start_delay_tick(self) -> None:
        """Handle power bank start delay countdown tick (called every 1s)."""
        self._pb_start_delay_remaining -= 1
        if self._pb_start_delay_remaining <= 0:
            # Delay complete - turn on the load
            self._pb_start_delay_timer.stop()
            self._pb_start_delay_timer.deleteLater()
            self._pb_start_delay_timer = None
            if self.device and self.device.is_connected:
                self.device.turn_on()
                self.control_panel.power_switch.setChecked(True)
            # Reset grace period start so load-off detection starts fresh
            import time as _time
            self._logging_started_at = _time.time()
            self.power_bank_panel.status_label.setText("Running")
            self.power_bank_panel.status_label.setStyleSheet("color: orange; font-weight: bold;")
            self.statusbar.showMessage("Load turned on")
        else:
            # Update countdown
            self.power_bank_panel.update_start_delay_countdown(self._pb_start_delay_remaining)
            self.statusbar.showMessage(f"Starting in {self._pb_start_delay_remaining} seconds")

    @Slot()
    def _on_automation_pause(self) -> None:
        """Handle pause request from automation panel - stop logging and load, keep data."""
        # Stop test logging (but don't clear data)
        if self._test_logging:
            self._stop_test_logging()
            self._enable_controls_after_test()  # Unlock UI controls when paused

        # Turn off load
        if self.device and self.device.is_connected:
            self.device.turn_off()
            self.control_panel.power_switch.setChecked(False)

        self.statusbar.showMessage("Test paused - data preserved")

    @Slot()
    def _on_automation_resume(self) -> None:
        """Handle resume request from automation panel - restart logging and load."""
        # Restart test logging (without clearing accumulated data)
        if not self._test_logging:
            self._start_test_logging(
                "battery_capacity",
                f"Battery Capacity Resume {datetime.now():%Y-%m-%d %H:%M}",
            )
            self._disable_controls_during_test()  # Lock UI controls during resumed test

        # Turn on load
        if self.device and self.device.is_connected:
            self.device.turn_on()
            self.control_panel.power_switch.setChecked(True)

        self.statusbar.showMessage("Test resumed")

    @Slot(str)
    def _on_manual_save(self, filename: str) -> None:
        """Handle manual save request from automation panel.

        Args:
            filename: The filename to save as
        """
        if not self._accumulated_readings:
            self.statusbar.showMessage("No data to save")
            return

        saved_path = self._save_test_json(filename)
        if saved_path:
            self.statusbar.showMessage(f"Saved: {saved_path}")

    @Slot()
    def _on_battery_load_start(self) -> None:
        """Handle test start from battery load panel."""
        # Auto-connect if DL24 device detected and not connected
        if not self.device or not self.device.is_connected:
            if not self._try_auto_connect():
                self.battery_load_panel._finish_test("Connection Failed")
                return
            # Auto-connect succeeded, update device reference on panel
            self.battery_load_panel.set_device_and_plot(self.device, self.plot_panel)
        if not self._confirm_temp_probe():
            self.battery_load_panel._finish_test("Cancelled")
            return

        # Turn off load first to ensure known starting state
        self.device.turn_off()
        self.control_panel.power_switch.setChecked(False)

        # Clear data and previous session before starting new test
        self._clear_data()
        self._last_completed_session = None

        # Clear device counters (mAh, Wh, time)
        self.device.reset_counters()

        # Show point markers by default for Battery Load tests
        self.plot_panel.show_points_checkbox.setChecked(True)

        # Lock UI controls during test
        self._disable_controls_during_test()

        # Get start delay from Settings
        start_delay = self._notification_settings.get("start_delay", 3)

        if start_delay > 0:
            # Start countdown before beginning test
            self._bl_start_delay_remaining = start_delay
            self._bl_start_delay_timer = QTimer(self)
            self._bl_start_delay_timer.timeout.connect(self._on_bl_start_delay_tick)
            self._bl_start_delay_timer.start(1000)
            self.statusbar.showMessage(f"Battery Load test — starting in {start_delay} seconds")
        else:
            self._battery_load_continue_start()

    def _on_bl_start_delay_tick(self) -> None:
        """Handle battery load start delay countdown tick."""
        self._bl_start_delay_remaining -= 1
        if self._bl_start_delay_remaining <= 0:
            self._bl_start_delay_timer.stop()
            self._bl_start_delay_timer.deleteLater()
            self._bl_start_delay_timer = None
            self._battery_load_continue_start()
        else:
            self.statusbar.showMessage(f"Battery Load test — starting in {self._bl_start_delay_remaining} seconds")

    def _battery_load_continue_start(self) -> None:
        """Continue battery load test start after delay."""
        bat_name = self.battery_load_panel.battery_info_widget.battery_name_edit.text().strip() or "Battery"
        if not self._test_logging:
            self._start_test_logging(
                "battery_load",
                f"Battery Load: {bat_name} {datetime.now():%Y-%m-%d %H:%M}",
            )

        # Signal panel to proceed with device configuration
        self.battery_load_panel.continue_after_init()
        if not self.battery_load_panel._test_running:
            return  # Not started (device rejected a setting, test not safe): the panel reported why

        self.statusbar.showMessage("Battery Load test started")

        now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
        self._send_notification(
            "Load Test Bench",
            f"Battery Load test on {bat_name} started at {now_str}",
            event="started",
        )

    def _update_battery_load_summary(self) -> None:
        """Fit the logged readings and update the Battery Load Test Summary."""
        # Calculate resistance before saving/displaying
        resistance_ohm = None
        r_squared = None
        if len(self._accumulated_readings) >= 2:
            try:
                import numpy as np
                # Extract current and voltage data
                currents = [r.current_a for r in self._accumulated_readings]
                voltages = [r.voltage_v for r in self._accumulated_readings]

                # Filter out zero current readings
                valid_points = [(c, v) for c, v in zip(currents, voltages) if c > 0]

                if len(valid_points) >= 2:
                    currents_filtered = [c for c, v in valid_points]
                    voltages_filtered = [v for c, v in valid_points]

                    # Linear fit: voltage = intercept + slope * current
                    coeffs = np.polyfit(currents_filtered, voltages_filtered, 1)
                    slope = coeffs[0]
                    resistance_ohm = -slope  # Internal resistance is -slope

                    # Calculate R-squared
                    voltages_pred = np.polyval(coeffs, currents_filtered)
                    ss_res = np.sum((np.array(voltages_filtered) - voltages_pred) ** 2)
                    ss_tot = np.sum((np.array(voltages_filtered) - np.mean(voltages_filtered)) ** 2)
                    r_squared = 1 - (ss_res / ss_tot) if ss_tot > 0 else 0
            except Exception as e:
                print(f"Warning: Could not calculate battery resistance: {e}")

        # Get test parameters
        test_config = self.battery_load_panel.get_test_config()
        runtime_s = active_seconds(self._accumulated_readings)

        # Update summary table
        self.battery_load_panel.update_test_summary(
            runtime_s=runtime_s,
            load_type=test_config["load_type"],
            min_val=test_config["min"],
            max_val=test_config["max"],
            resistance_ohm=resistance_ohm,
            r_squared=r_squared,
            max_voltage_v=max((r.voltage_v for r in self._accumulated_readings if r.voltage_v), default=None),
            completed=self.battery_load_panel.last_test_completed,
            max_current_a=max((r.current_a for r in self._accumulated_readings), default=None),
            levels=current_levels(r.current_a for r in self._accumulated_readings),
            steps=step_resistances((r.current_a, r.voltage_v) for r in self._accumulated_readings),
            pulse_result=self.battery_load_panel.last_pulse_result,
            battery_temp_c=battery_temperature(r.ext_temp_c for r in self._accumulated_readings
                                               if (r.current_a or 0) > 0.01),
            samples=[(r.current_a, r.voltage_v) for r in self._accumulated_readings],
        )

    def _capacity_cutoff_still_safe(self) -> bool:
        """Check the capacity test cutoff (and CR current) again with the live voltage, just before load-on.

        At Start the device may not have been connected, so a mistyped Rated
        Voltage could not be caught then. Stops the test if the cutoff is unsafe.
        """
        info = self.battery_capacity_panel.battery_info_widget.get_battery_info()
        live = self._live_battery_voltage()
        warning = check_cutoff(self.battery_capacity_panel.cutoff_spin.value(), info.get("technology", ""),
                               info.get("rated_voltage") or 0, live)
        message = warning.message if warning else None
        # Constant resistance: the current depends on the real voltage, known only now
        panel = self.battery_capacity_panel
        if message is None and panel.type_combo.currentIndex() == 1 and not getattr(panel, "_ble_mode", False):
            current = estimated_cr_current(panel.value_spin.value(), live)
            c_warning = check_c_rate(current, capacity_for_limits(info), MAX_C_RATE_DISCHARGE,
                                     info.get("max_discharge_a")) if current else None
            if c_warning:
                message = c_warning.message + f"\n\n(Constant resistance at the measured {live:.2f} V.)"
        if message is None:
            return True
        self.battery_capacity_panel._update_ui_stopped()
        if self._test_logging:
            self._stop_test_logging()
        self._enable_controls_after_test()
        QMessageBox.critical(self, "Test Not Safe",
                             message + "\n\nThe test was stopped before the load was switched on.")
        return False

    def _live_battery_voltage(self) -> Optional[float]:
        """Latest measured battery voltage, or None when not connected or the reading is stale."""
        if self.device is None or not self.device.is_connected:
            return None
        if time.time() - getattr(self, "_last_status_at", 0.0) > LIVE_VOLTAGE_MAX_AGE_S:
            return None  # Old reading (e.g. from before the battery was swapped)
        status = self.device.last_status
        return status.voltage_v if status else None

    @Slot()
    def _on_battery_load_stop(self) -> None:
        """Handle test stop from battery load panel."""
        # Cancel start delay timer if active
        if hasattr(self, '_bl_start_delay_timer') and self._bl_start_delay_timer is not None:
            self._bl_start_delay_timer.stop()
            self._bl_start_delay_timer.deleteLater()
            self._bl_start_delay_timer = None
        num_readings = len(self._accumulated_readings)
        saved_path = None

        # Stop logging and save data if auto-save is enabled
        if self._test_logging or self._current_session:
            self._update_battery_load_summary()

            # Save test data to JSON if auto-save is enabled
            if self.battery_load_panel.autosave_checkbox.isChecked():
                saved_path = self._save_battery_load_json()
                if saved_path:
                    self.history_panel.refresh()
            self._stop_test_logging()
        self._enable_controls_after_test()

        # Always send notification when test stops (even if load-off abort already disabled logging)
        bat_name = self.battery_load_panel.battery_info_widget.battery_name_edit.text().strip() or "Battery"
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
        runtime_txt = self.battery_load_panel.summary_runtime_item.text()
        loadtype_txt = self.battery_load_panel.summary_loadtype_item.text()
        loadrange_txt = self.battery_load_panel.summary_loadrange_item.text()
        resistance_txt = self.battery_load_panel.summary_resistance_item.text()
        msg = (
            f"Battery Load test on {bat_name} ended at {now_str}\n"
            f"Runtime: {runtime_txt}, Load: {loadtype_txt} {loadrange_txt}, "
            f"Resistance: {resistance_txt}"
        )
        push_status = self._send_notification("Load Test Bench", msg, event="ended")
        parts = [f"Test ended. Logged {num_readings} readings."]
        if saved_path:
            parts.append(f"Auto-saved {Path(saved_path).name}.")
        parts.append(push_status + ".")
        self.statusbar.showMessage(" ".join(parts))

    @Slot(str)
    def _on_battery_load_save(self, filename: str) -> None:
        """Handle manual save request from battery load panel.

        Args:
            filename: The filename to save as
        """
        if not self._accumulated_readings:
            self.statusbar.showMessage("No data to save")
            return

        saved_path = self._save_battery_load_json(filename)
        if saved_path:
            self.statusbar.showMessage(f"Saved: {saved_path}")
            # Refresh history panel to show new file
            self.history_panel.refresh()

    def _save_battery_load_json(self, filename: Optional[str] = None) -> Optional[str]:
        """Save battery load test data to JSON file.

        Args:
            filename: Optional filename to use. If None, uses the filename from battery load panel.

        Returns:
            Path to saved file, or None if save failed
        """
        # Get test configuration and battery info from battery load panel
        test_config = self.battery_load_panel.get_test_config()
        battery_info = self.battery_load_panel.get_battery_info()

        # Use provided filename or get from battery load panel
        if filename is None:
            filename = self.battery_load_panel.filename_edit.text().strip()
            if not filename:
                filename = self.battery_load_panel.generate_test_filename()

        completed = self.battery_load_panel.last_test_completed
        summary_extra = {} if completed is None else {"completed": completed}
        pulse_result = self.battery_load_panel.pulse_result_for_saving()
        if test_config.get("load_type") == "Pulse" and pulse_result is not None:
            summary_extra["pulse_result"] = pulse_result
        result = self._write_test_json(filename, test_config, battery_info,
                                       list(self._accumulated_readings),
                                       test_panel_type="battery_load",
                                       summary_extra=summary_extra or None)
        if result is None:
            self.statusbar.showMessage("Failed to save test data")
        return result

    @Slot()
    def _on_charger_start(self) -> None:
        """Handle test start from charger panel."""
        # Auto-connect if DL24 device detected and not connected
        if not self.device or not self.device.is_connected:
            if not self._try_auto_connect():
                self.charger_panel._finish_test("Connection Failed")
                return
        if not self._confirm_temp_probe():
            self.charger_panel._finish_test("Cancelled")
            return

        # Turn off load first to ensure known starting state
        self.device.turn_off()
        self.control_panel.power_switch.setChecked(False)

        # Clear data and previous session before starting new test
        self._clear_data()
        self._last_completed_session = None

        # Clear device counters (mAh, Wh, time)
        self.device.reset_counters()

        # Show point markers by default for Charger Load tests
        self.plot_panel.show_points_checkbox.setChecked(True)

        # Get start delay from Settings
        start_delay = self._notification_settings.get("start_delay", 3)

        if start_delay > 0:
            self._cl_start_delay_remaining = start_delay
            self._cl_start_delay_timer = QTimer(self)
            self._cl_start_delay_timer.timeout.connect(self._on_cl_start_delay_tick)
            self._cl_start_delay_timer.start(1000)
            self.statusbar.showMessage(f"Charger Load test — starting in {start_delay} seconds")
        else:
            self._charger_load_continue_start()

    def _on_cl_start_delay_tick(self) -> None:
        """Handle charger load start delay countdown tick."""
        self._cl_start_delay_remaining -= 1
        if self._cl_start_delay_remaining <= 0:
            self._cl_start_delay_timer.stop()
            self._cl_start_delay_timer.deleteLater()
            self._cl_start_delay_timer = None
            self._charger_load_continue_start()
        else:
            self.statusbar.showMessage(f"Charger Load test — starting in {self._cl_start_delay_remaining} seconds")

    def _charger_load_continue_start(self) -> None:
        """Continue charger load test start after delay."""
        if not self._test_logging:
            charger_name = self.charger_panel.charger_name_edit.text().strip() or "Device"
            self._start_test_logging(
                "charger_load",
                f"Charger Load: {charger_name} {datetime.now():%Y-%m-%d %H:%M}",
            )

        self.statusbar.showMessage("Charger test started")

        bat_name = self.charger_panel.charger_name_edit.text().strip() or "Device"
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
        self._send_notification(
            "Load Test Bench",
            f"Charger Load test on {bat_name} started at {now_str}",
            event="started",
        )

    @Slot()
    def _on_charger_stop(self) -> None:
        """Handle test stop from charger panel."""
        # Cancel start delay timer if active
        if hasattr(self, '_cl_start_delay_timer') and self._cl_start_delay_timer is not None:
            self._cl_start_delay_timer.stop()
            self._cl_start_delay_timer.deleteLater()
            self._cl_start_delay_timer = None
        num_readings = len(self._accumulated_readings)
        saved_path = None

        # Calculate resistance from V vs I data
        resistance_ohm = None
        r_squared = None
        if len(self._accumulated_readings) >= 2:
            try:
                import numpy as np
                # Extract current and voltage data
                currents = [r.current_a for r in self._accumulated_readings]
                voltages = [r.voltage_v for r in self._accumulated_readings]

                # Filter out zero current readings
                valid_points = [(c, v) for c, v in zip(currents, voltages) if c > 0]

                if len(valid_points) >= 2:
                    currents_filtered = [c for c, v in valid_points]
                    voltages_filtered = [v for c, v in valid_points]

                    # Linear fit: voltage = intercept + slope * current
                    coeffs = np.polyfit(currents_filtered, voltages_filtered, 1)
                    slope = coeffs[0]
                    resistance_ohm = -slope  # Internal resistance is -slope

                    # Calculate R-squared
                    voltages_pred = np.polyval(coeffs, currents_filtered)
                    ss_res = np.sum((np.array(voltages_filtered) - voltages_pred) ** 2)
                    ss_tot = np.sum((np.array(voltages_filtered) - np.mean(voltages_filtered)) ** 2)
                    r_squared = 1 - (ss_res / ss_tot) if ss_tot > 0 else 0
            except Exception as e:
                print(f"Warning: Could not calculate resistance: {e}")

        # Get test parameters and update summary table
        test_config = self.charger_panel.get_test_config()
        runtime_s = active_seconds(self._accumulated_readings)

        self.charger_panel.update_test_summary(
            runtime_s=runtime_s,
            load_type=test_config["load_type"],
            min_val=test_config["min"],
            max_val=test_config["max"],
            resistance_ohm=resistance_ohm,
            r_squared=r_squared
        )

        # Stop logging and save data if auto-save is enabled
        if self._test_logging or self._current_session:
            if self.charger_panel.autosave_checkbox.isChecked():
                saved_path = self._save_charger_json()
                if saved_path:
                    self.history_panel.refresh()
            self._stop_test_logging()
        self._enable_controls_after_test()

        # Always send notification when test stops (even if load-off abort already disabled logging)
        bat_name = self.charger_panel.charger_name_edit.text().strip() or "Device"
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
        runtime_txt = self.charger_panel.summary_runtime_item.text()
        loadtype_txt = self.charger_panel.summary_loadtype_item.text()
        loadrange_txt = self.charger_panel.summary_loadrange_item.text()
        msg = (
            f"Charger Load test on {bat_name} ended at {now_str}\n"
            f"Runtime: {runtime_txt}, Load: {loadtype_txt} {loadrange_txt}"
        )
        push_status = self._send_notification("Load Test Bench", msg, event="ended")
        parts = [f"Test ended. Logged {num_readings} readings."]
        if saved_path:
            parts.append(f"Auto-saved {Path(saved_path).name}.")
        parts.append(push_status + ".")
        self.statusbar.showMessage(" ".join(parts))

    @Slot(str)
    def _on_charger_save(self, filename: str) -> None:
        """Handle manual save request from charger panel.

        Args:
            filename: The filename to save as
        """
        if not self._accumulated_readings:
            self.statusbar.showMessage("No data to save")
            return

        saved_path = self._save_charger_json(filename)
        if saved_path:
            self.statusbar.showMessage(f"Saved: {saved_path}")
            # Refresh history panel to show new file
            self.history_panel.refresh()

    def _save_charger_json(self, filename: Optional[str] = None) -> Optional[str]:
        """Save charger test data to JSON file.

        Args:
            filename: Optional filename to use. If None, uses the filename from charger panel.

        Returns:
            Path to saved file, or None if save failed
        """
        # Get test configuration and charger info from charger panel
        test_config = self.charger_panel.get_test_config()
        charger_info = self.charger_panel.get_charger_info()

        # Use provided filename or get from charger panel
        if filename is None:
            filename = self.charger_panel.filename_edit.text().strip()
            if not filename:
                filename = self.charger_panel.generate_test_filename()

        result = self._write_test_json(filename, test_config, charger_info,
                                       list(self._accumulated_readings),
                                       test_panel_type="charger")
        if result is None:
            self.statusbar.showMessage("Failed to save test data")
        return result

    @Slot()
    def _on_battery_charger_initialized(self) -> None:
        """Handle test initialization from battery charger panel.

        This is called when the user clicks Start, BEFORE the settle phase begins.
        This is where we clear accumulated data and reset counters.
        """
        # Auto-connect if DL24 device detected and not connected
        if not self.device or not self.device.is_connected:
            if not self._try_auto_connect():
                self.battery_charger_panel._abort_test("Connection Failed")
                return
        if not self._confirm_temp_probe():
            self.battery_charger_panel._abort_test("Cancelled")
            return

        # Turn off load first to ensure known starting state
        self.device.turn_off()
        self.control_panel.power_switch.setChecked(False)

        # Clear accumulated data and reset counters BEFORE test begins
        self.plot_panel.clear_data()
        self.status_panel.clear_logging_time()
        self.status_panel.set_points_count(0)
        self._accumulated_readings.clear()
        self._last_completed_session = None
        # Reset device counters (mAh, Wh, time)
        self.device.reset_counters()
        # Lock UI controls during test
        self._disable_controls_during_test()

        # Get start delay from Settings
        start_delay = self._notification_settings.get("start_delay", 3)

        if start_delay > 0:
            self._bc_start_delay_remaining = start_delay
            self._bc_start_delay_timer = QTimer(self)
            self._bc_start_delay_timer.timeout.connect(self._on_bc_start_delay_tick)
            self._bc_start_delay_timer.start(1000)
            self.statusbar.showMessage(f"Battery Charger test — starting in {start_delay} seconds")
        else:
            self._battery_charger_continue_init()

    def _on_bc_start_delay_tick(self) -> None:
        """Handle battery charger start delay countdown tick."""
        self._bc_start_delay_remaining -= 1
        if self._bc_start_delay_remaining <= 0:
            self._bc_start_delay_timer.stop()
            self._bc_start_delay_timer.deleteLater()
            self._bc_start_delay_timer = None
            self._battery_charger_continue_init()
        else:
            self.statusbar.showMessage(f"Battery Charger test — starting in {self._bc_start_delay_remaining} seconds")

    def _battery_charger_continue_init(self) -> None:
        """Continue battery charger initialization after delay.

        Signals the panel that initialization is complete so it can proceed
        with device setup and the settle phase.
        """
        self.battery_charger_panel.continue_after_init()

    @Slot()
    def _on_battery_charger_start(self) -> None:
        """Handle logging start from battery charger panel.

        This is called when the settle phase completes and logging should begin.
        Data has already been cleared in _on_battery_charger_initialized.
        """
        # Start logging WITHOUT turning on load (panel controls load)
        if not self._test_logging:
            charger_name = self.battery_charger_panel.charger_name_edit.text().strip() or "Device"
            self._start_test_logging(
                "stepped",
                f"Battery Charger Test {datetime.now():%Y-%m-%d %H:%M}",
            )
            self.statusbar.showMessage("Logging started")

            now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
            self._send_notification(
                "Load Test Bench",
                f"Battery Charger test on {charger_name} started at {now_str}",
                event="started",
            )
        else:
            # Resume logging (for subsequent steps)
            self._test_logging = True  # Re-enable after pause between steps
            self.statusbar.showMessage("Logging resumed")

    @Slot()
    def _on_battery_charger_stop(self) -> None:
        """Handle test stop from battery charger panel.

        Note: Battery Charger panel manages the load state directly.
        This handler only controls logging, not the load.
        """
        # Cancel start delay timer if active
        if hasattr(self, '_bc_start_delay_timer') and self._bc_start_delay_timer is not None:
            self._bc_start_delay_timer.stop()
            self._bc_start_delay_timer.deleteLater()
            self._bc_start_delay_timer = None
        # Check if this is final stop (end of test) or pause between steps
        # If panel is still running, this is a pause; otherwise it's final stop
        is_final_stop = not self.battery_charger_panel._test_running

        saved_path = None
        if self._test_logging and is_final_stop:
            # Final stop - end logging and save
            num_readings = len(self._accumulated_readings)
            # Save test data to JSON if auto-save is enabled
            if self.battery_charger_panel.autosave_checkbox.isChecked():
                saved_path = self._save_battery_charger_json()
                if saved_path:
                    self.history_panel.refresh()
            self._stop_test_logging()

        if is_final_stop:
            # Unlock UI controls after test (always, even if logging wasn't enabled)
            self._enable_controls_after_test()
            # Always send notification on final stop (even if load-off abort already disabled logging)
            charger_name = self.battery_charger_panel.charger_name_edit.text().strip() or "Device"
            now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
            num_readings = len(self._accumulated_readings)
            runtime_s = active_seconds(self._accumulated_readings)
            h, m, s = runtime_s // 3600, (runtime_s % 3600) // 60, runtime_s % 60
            msg = (
                f"Battery Charger test on {charger_name} ended at {now_str}\n"
                f"Runtime: {h}h {m}m {s}s, Readings: {num_readings}"
            )
            push_status = self._send_notification("Load Test Bench", msg, event="ended")
            parts = [f"Test ended. Logged {num_readings} readings."]
            if saved_path:
                parts.append(f"Auto-saved {Path(saved_path).name}.")
            parts.append(push_status + ".")
            self.statusbar.showMessage(" ".join(parts))
        elif self._test_logging:
            # Pause between steps - just stop logging temporarily
            self._test_logging = False
            self.statusbar.showMessage("Logging paused")

    @Slot(str)
    def _on_battery_charger_save(self, filename: str) -> None:
        """Handle manual save request from battery charger panel.

        Args:
            filename: The filename to save as
        """
        if not self._accumulated_readings:
            self.statusbar.showMessage("No data to save")
            return

        saved_path = self._save_battery_charger_json(filename)
        if saved_path:
            self.statusbar.showMessage(f"Saved: {saved_path}")
            # Refresh history panel to show new file
            self.history_panel.refresh()

    def _save_battery_charger_json(self, filename: Optional[str] = None) -> Optional[str]:
        """Save battery charger test data to JSON file.

        Args:
            filename: Optional filename to use. If None, uses the filename from battery charger panel.

        Returns:
            Path to saved file, or None if save failed
        """
        # Get test configuration and charger info from battery charger panel
        test_config = self.battery_charger_panel.get_test_config()
        charger_info = self.battery_charger_panel.get_charger_info()

        # Use provided filename or get from battery charger panel
        if filename is None:
            filename = self.battery_charger_panel.filename_edit.text().strip()
            if not filename:
                filename = self.battery_charger_panel.generate_test_filename()

        result = self._write_test_json(filename, test_config, charger_info,
                                       list(self._accumulated_readings),
                                       test_panel_type="battery_charger")
        if result is None:
            self.statusbar.showMessage("Failed to save test data")
        return result

    def _pb_auto_voltage_start(self, discharge_type: int, value: float, voltage_cutoff: float, duration_s: int) -> None:
        """Start the auto-voltage detection sequence: turn off load, wait 5s, read voltage, wait 5s, then start test."""
        # Reset frozen state for fresh detection
        self._pb_auto_voltage_frozen = False
        # Always turn off load to ensure we read open-circuit voltage
        self.device.turn_off()
        self.control_panel.power_switch.setChecked(False)
        self.statusbar.showMessage("Auto: Load off, measuring open-circuit voltage...")

        # Store pending start parameters
        self._pb_pending_start = (discharge_type, value, voltage_cutoff, duration_s)
        self._pb_auto_voltage_remaining = 5

        # Start 1s countdown timer
        self._pb_auto_voltage_timer = QTimer(self)
        self._pb_auto_voltage_timer.timeout.connect(self._on_pb_auto_voltage_tick)
        self._pb_auto_voltage_timer.start(1000)
        self.power_bank_panel.status_label.setText("Starting in 5 seconds")
        self.power_bank_panel.status_label.setStyleSheet("color: orange; font-weight: bold;")
        self.statusbar.showMessage("Auto: Measuring open-circuit voltage — starting in 5 seconds")

    def _on_pb_auto_voltage_tick(self) -> None:
        """Handle auto-voltage countdown tick."""
        self._pb_auto_voltage_remaining -= 1
        if self._pb_auto_voltage_remaining > 0:
            self.power_bank_panel.status_label.setText(
                f"Starting in {self._pb_auto_voltage_remaining} seconds"
            )
            self.statusbar.showMessage(
                f"Auto: Measuring open-circuit voltage — starting in {self._pb_auto_voltage_remaining} seconds"
            )
            return

        # Timer done - read voltage
        self._pb_auto_voltage_timer.stop()
        self._pb_auto_voltage_timer.deleteLater()
        self._pb_auto_voltage_timer = None

        # Read the no-load voltage and freeze it
        if self._last_device_voltage is not None and self._last_device_voltage > 0:
            voltage = round(self._last_device_voltage, 2)
            self.power_bank_panel.ps_voltage_spin.blockSignals(True)
            self.power_bank_panel.ps_voltage_spin.setValue(voltage)
            self.power_bank_panel.ps_voltage_spin.blockSignals(False)
            self._pb_auto_voltage_frozen = True
            self._pb_auto_detected_voltage = voltage
        else:
            self._pb_auto_detected_voltage = None

        # Wait another 5 seconds before starting the test
        self._pb_auto_start_remaining = 5
        self._pb_auto_start_timer = QTimer(self)
        self._pb_auto_start_timer.timeout.connect(self._on_pb_auto_start_tick)
        self._pb_auto_start_timer.start(1000)
        self.power_bank_panel.status_label.setText("Starting in 5 seconds")
        if self._pb_auto_detected_voltage is not None:
            self.statusbar.showMessage(f"Auto: Voltage set to {self._pb_auto_detected_voltage:.2f} V — starting in 5 seconds")
        else:
            self.statusbar.showMessage("Auto: Starting in 5 seconds")

    def _on_pb_auto_start_tick(self) -> None:
        """Handle the second countdown before starting the test."""
        self._pb_auto_start_remaining -= 1
        if self._pb_auto_start_remaining > 0:
            self.power_bank_panel.status_label.setText(
                f"Starting in {self._pb_auto_start_remaining} seconds"
            )
            if getattr(self, '_pb_auto_detected_voltage', None) is not None:
                self.statusbar.showMessage(
                    f"Auto: Voltage set to {self._pb_auto_detected_voltage:.2f} V — starting in {self._pb_auto_start_remaining} seconds"
                )
            else:
                self.statusbar.showMessage(f"Auto: Starting in {self._pb_auto_start_remaining} seconds")
            return

        # Timer done - start the test
        self._pb_auto_start_timer.stop()
        self._pb_auto_start_timer.deleteLater()
        self._pb_auto_start_timer = None

        # Continue with the test start
        discharge_type, value, voltage_cutoff, duration_s = self._pb_pending_start
        self._pb_pending_start = None
        self._pb_continue_start(discharge_type, value, voltage_cutoff, duration_s)

    @Slot()
    @Slot(int, float, float, int)
    def _on_power_bank_start(self, discharge_type: int, value: float, voltage_cutoff: float, duration_s: int) -> None:
        """Handle test start request from power bank panel.

        Args:
            discharge_type: Always 0 (CC mode for power banks)
            value: Current in A
            voltage_cutoff: Voltage cutoff in V
            duration_s: Duration in seconds (0 for no limit)
        """
        if discharge_type == 0 and value == 0 and voltage_cutoff == 0:
            # Cancel auto-voltage timers if active
            if hasattr(self, '_pb_auto_voltage_timer') and self._pb_auto_voltage_timer is not None:
                self._pb_auto_voltage_timer.stop()
                self._pb_auto_voltage_timer.deleteLater()
                self._pb_auto_voltage_timer = None
            if hasattr(self, '_pb_auto_start_timer') and self._pb_auto_start_timer is not None:
                self._pb_auto_start_timer.stop()
                self._pb_auto_start_timer.deleteLater()
                self._pb_auto_start_timer = None
            self._pb_pending_start = None
            self._pb_auto_voltage_frozen = False
            # Re-enable UI controls
            self._enable_controls_after_test()
            # Cancel start delay timer if active
            if hasattr(self, '_pb_start_delay_timer') and self._pb_start_delay_timer is not None:
                self._pb_start_delay_timer.stop()
                self._pb_start_delay_timer.deleteLater()
                self._pb_start_delay_timer = None
            # Stop request - save data and turn off logging
            num_readings = len(self._accumulated_readings)
            saved_path = None
            if self._test_logging:
                if self.power_bank_panel.autosave_checkbox.isChecked():
                    saved_path = self._save_power_bank_json()
                self._stop_test_logging()

            # Send abort notification
            pb_name = self.power_bank_panel.power_bank_name_edit.text().strip() or "Power Bank"
            now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
            runtime_txt = self.power_bank_panel.elapsed_label.text()
            capacity_txt = self.power_bank_panel.summary_capacity_item.text()
            energy_txt = self.power_bank_panel.summary_energy_item.text()
            avg_v_txt = self.power_bank_panel.summary_avg_voltage_item.text()
            msg = (
                f"Power Bank Capacity test on {pb_name} ended at {now_str}\n"
                f"Runtime: {runtime_txt}, Capacity: {capacity_txt}, "
                f"Energy: {energy_txt}, Avg V: {avg_v_txt}"
            )
            push_status = self._send_notification("Load Test Bench", msg, event="ended")
            parts = [f"Test ended. Logged {num_readings} readings."]
            if saved_path:
                parts.append(f"Auto-saved {Path(saved_path).name}.")
            parts.append(push_status + ".")
            self.statusbar.showMessage(" ".join(parts))
            return

        # Auto-connect if DL24 device detected and not connected
        if not self.device or not self.device.is_connected:
            if not self._try_auto_connect():
                # Reset panel to stopped state, after its _update_ui_running() that follows this signal
                QTimer.singleShot(0, self.power_bank_panel._update_ui_stopped)
                return
        if not self._confirm_temp_probe():
            QTimer.singleShot(0, self.power_bank_panel._update_ui_stopped)
            return

        # Turn off load first to ensure known starting state
        self.device.turn_off()
        self.control_panel.power_switch.setChecked(False)

        # Lock UI controls immediately when Start is clicked
        self._disable_controls_during_test()

        # If Auto voltage is checked, start the no-load voltage detection sequence
        if self.power_bank_panel.ps_auto_checkbox.isChecked():
            self._pb_auto_voltage_start(discharge_type, value, voltage_cutoff, duration_s)
            return

        self._pb_continue_start(discharge_type, value, voltage_cutoff, duration_s)

    def _pb_continue_start(self, discharge_type: int, value: float, voltage_cutoff: float, duration_s: int) -> None:
        """Continue the power bank test start after auto-voltage detection (or immediately if not auto)."""
        # Clear data and previous session before starting new test
        self._clear_data()
        self._last_completed_session = None

        # Clear device counters (mAh, Wh, time)
        self.device.reset_counters()

        # Set mode and value based on discharge type
        # GUI button IDs: 0=CC, 1=CP, 2=CV, 3=CR
        if discharge_type == 0:  # CC
            self.control_panel.mode_btn_group.button(0).setChecked(True)
            self.control_panel.current_spin.setValue(value)
            self.device.set_mode(0, value)
        elif discharge_type == 1:  # CP
            self.control_panel.mode_btn_group.button(1).setChecked(True)
            self.control_panel.power_spin.setValue(value)
            self.device.set_mode(1, value)
        elif discharge_type == 2:  # CR
            self.control_panel.mode_btn_group.button(3).setChecked(True)
            self.control_panel.resistance_spin.setValue(value)
            self.device.set_mode(3, value)

        # Set voltage cutoff
        self.device.set_voltage_cutoff(voltage_cutoff)
        self.control_panel.cutoff_spin.setValue(voltage_cutoff)

        # Always send discharge time (0h 0m clears a limit left over from an earlier test)
        hours = duration_s // 3600 if duration_s > 0 else 0
        minutes = (duration_s % 3600) // 60 if duration_s > 0 else 0
        self.control_panel.discharge_hours_spin.setValue(hours)
        self.control_panel.discharge_mins_spin.setValue(minutes)
        if hasattr(self.device, 'set_discharge_time'):
            self.device.set_discharge_time(hours, minutes)

        # Configure plot for time vs voltage
        self.plot_panel.x_axis_combo.setCurrentText("Time")
        if "Y" in self.plot_panel._axis_dropdowns:
            self.plot_panel._axis_dropdowns["Y"].setCurrentText("Voltage")
            self.plot_panel._axis_checkboxes["Y"].setChecked(True)

        load_type = self.power_bank_panel.type_combo.currentText()
        units = {"Current": "A", "Resistance": "\u03a9", "Power": "W"}
        value_str = f"{value}{units.get(load_type, '')}"

        # Get start delay from Settings (skip if auto-voltage already handled the delay)
        start_delay = self._notification_settings.get("start_delay", 3)
        if self._pb_auto_voltage_frozen:
            start_delay = 0  # Auto-voltage already waited with load off

        # Start test logging
        if not self._test_logging:
            pb_name = self.power_bank_panel.power_bank_name_edit.text().strip() or "Power Bank"
            self._start_test_logging(
                "power_bank",
                f"Power Bank: {pb_name} {datetime.now():%Y-%m-%d %H:%M}",
            )
            if start_delay > 0:
                # Set up countdown timer to turn on load after delay
                self._pb_start_delay_remaining = start_delay
                self.power_bank_panel.update_start_delay_countdown(start_delay)
                self._pb_start_delay_timer = QTimer(self)
                self._pb_start_delay_timer.timeout.connect(self._on_pb_start_delay_tick)
                self._pb_start_delay_timer.start(1000)
                self.statusbar.showMessage(
                    f"Power Bank Capacity test: {self._setpoint_text(load_type, value_str)} — "
                    f"starting in {start_delay} seconds"
                )
            else:
                self.statusbar.showMessage(
                    f"Power Bank Capacity test started: {self._setpoint_text(load_type, value_str)}"
                )

            # Send "started" notification
            now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
            self._send_notification(
                "Load Test Bench",
                f"Power Bank Capacity test on {pb_name} started at {now_str}",
                event="started",
            )

    @Slot(str)
    def _on_power_bank_save(self, filename: str) -> None:
        """Handle manual save request from power bank panel.

        Args:
            filename: The filename to save as
        """
        if not self._accumulated_readings:
            self.statusbar.showMessage("No data to save")
            return

        saved_path = self._save_power_bank_json(filename)
        if saved_path:
            self.statusbar.showMessage(f"Saved: {saved_path}")
            self.history_panel.refresh()

    def _save_power_bank_json(self, filename: Optional[str] = None) -> Optional[str]:
        """Save power bank test data to JSON file.

        Args:
            filename: Optional filename to use. If None, uses the filename from power bank panel.

        Returns:
            Path to saved file, or None if save failed
        """
        # Get test configuration and power bank info from power bank panel
        test_config = self.power_bank_panel.get_test_config()
        power_bank_info = self.power_bank_panel.get_power_bank_info()

        # Use provided filename or get from power bank panel
        if filename is None:
            filename = self.power_bank_panel.filename_edit.text().strip()
            if not filename:
                filename = self.power_bank_panel.generate_test_filename()

        result = self._write_test_json(filename, test_config, power_bank_info,
                                       list(self._accumulated_readings),
                                       test_panel_type="power_bank")
        if result is None:
            self.statusbar.showMessage("Failed to save test data")
        return result

    @Slot(list)
    def _on_session_loaded(self, readings: list) -> None:
        """Handle loaded session data from automation panel.

        Args:
            readings: List of reading dicts from loaded JSON file
        """
        # Clear existing data
        self.plot_panel.clear_data()
        self._accumulated_readings.clear()

        # Get start time from first reading to calculate relative times
        start_time = None
        if readings:
            try:
                start_time = datetime.fromisoformat(readings[0].get("timestamp", ""))
            except Exception:
                pass

        # Convert readings to Reading objects and populate accumulated_readings
        for reading_dict in readings:
            try:
                timestamp = datetime.fromisoformat(reading_dict.get("timestamp", ""))

                # Calculate runtime as time elapsed from first measurement
                if start_time:
                    runtime_s = int((timestamp - start_time).total_seconds())
                else:
                    # Fallback to stored runtime if timestamp calculation fails
                    runtime_s = reading_dict.get("runtime_s", reading_dict.get("runtime_seconds", 0))

                reading = Reading(
                    timestamp=timestamp,
                    # Handle both old and new parameter names for backwards compatibility
                    voltage_v=reading_dict.get("voltage_v", reading_dict.get("voltage", 0)),
                    current_a=reading_dict.get("current_a", reading_dict.get("current", 0)),
                    power_w=reading_dict.get("power_w", reading_dict.get("power", 0)),
                    energy_wh=reading_dict.get("energy_wh", 0),
                    capacity_mah=reading_dict.get("capacity_mah", 0),
                    mosfet_temp_c=reading_dict.get("mosfet_temp_c", reading_dict.get("temperature_c", 0)),
                    ext_temp_c=reading_dict.get("ext_temp_c", reading_dict.get("ext_temperature_c", 0)),
                    fan_speed_rpm=reading_dict.get("fan_speed_rpm", reading_dict.get("fan_rpm", 0)),
                    load_r_ohm=reading_dict.get("load_r_ohm", reading_dict.get("load_resistance_ohm")),
                    battery_r_ohm=reading_dict.get("battery_r_ohm", reading_dict.get("battery_resistance_ohm")),
                    runtime_s=runtime_s,
                    # Setpoint fields (parameters sent to tester)
                    # Handle both old (set_mode, set_resistance_r) and new (load_mode, set_resistance_ohm) names
                    load_mode=reading_dict.get("load_mode", reading_dict.get("set_mode")),
                    set_current_a=reading_dict.get("set_current_a"),
                    set_voltage_v=reading_dict.get("set_voltage_v"),
                    set_power_w=reading_dict.get("set_power_w"),
                    set_resistance_ohm=reading_dict.get("set_resistance_ohm", reading_dict.get("set_resistance_r")),
                    cutoff_voltage_v=reading_dict.get("cutoff_voltage_v"),
                )
                self._accumulated_readings.append(reading)
            except Exception:
                continue  # Skip invalid readings

        # Load readings into plot panel for display
        if self._accumulated_readings:
            self.plot_panel.load_readings(self._accumulated_readings)
            self.status_panel.set_points_count(len(self._accumulated_readings))
            self.statusbar.showMessage(f"Loaded {len(self._accumulated_readings)} readings")

    @Slot()
    def _on_export_csv(self) -> None:
        """Handle Export CSV button - export accumulated readings to CSV file."""
        if not self._accumulated_readings:
            QMessageBox.warning(self, "Export Error", "No data to export.")
            return

        # Default to test_data directory
        default_dir = str(get_data_dir() / "test_data")

        # Generate default filename from current JSON filename
        json_filename = self.battery_capacity_panel.filename_edit.text().strip()
        if json_filename.endswith('.json'):
            default_filename = json_filename[:-5] + '.csv'
        else:
            default_filename = json_filename + '.csv' if json_filename else 'export.csv'

        file_path, _ = QFileDialog.getSaveFileName(
            self,
            "Export CSV",
            str(Path(default_dir) / default_filename),
            "CSV Files (*.csv)"
        )

        if not file_path:
            return

        try:
            # Get battery info from automation panel
            battery_info = self.battery_capacity_panel.get_battery_info()
            battery_name = battery_info.get("name", "Unknown")
            test_type = self.battery_capacity_panel.type_combo.currentText()

            with open(file_path, "w", newline="") as f:
                writer = csv.writer(f)

                # Write header with metadata as comments
                f.write(f"# Battery: {battery_name}\n")
                f.write(f"# Test Type: {test_type}\n")
                if self._accumulated_readings:
                    f.write(f"# Start: {self._accumulated_readings[0].timestamp.isoformat()}\n")
                    f.write(f"# End: {self._accumulated_readings[-1].timestamp.isoformat()}\n")
                f.write("#\n")

                # Write column headers
                writer.writerow([
                    "timestamp",
                    "runtime_s",
                    "voltage_V",
                    "current_A",
                    "power_W",
                    "energy_Wh",
                    "capacity_mAh",
                    "mosfet_temp_C",
                    "ext_temp_C",
                    "fan_speed_RPM",
                    "load_r_ohm",
                    "battery_r_ohm",
                ])

                # Write readings
                start_time = self._accumulated_readings[0].timestamp if self._accumulated_readings else None
                for reading in self._accumulated_readings:
                    # Calculate runtime from timestamps
                    if start_time and reading.timestamp:
                        runtime = (reading.timestamp - start_time).total_seconds()
                    else:
                        runtime = reading.runtime_s

                    writer.writerow([
                        reading.timestamp.isoformat(),
                        f"{runtime:.1f}",
                        f"{reading.voltage_v:.3f}",
                        f"{reading.current_a:.4f}",
                        f"{reading.power_w:.2f}",
                        f"{reading.energy_wh:.4f}",
                        f"{reading.capacity_mah:.1f}",
                        reading.mosfet_temp_c,
                        reading.ext_temp_c,
                        reading.fan_speed_rpm if hasattr(reading, 'fan_speed_rpm') else 0,
                        f"{reading.load_r_ohm:.2f}" if hasattr(reading, 'load_r_ohm') and reading.load_r_ohm else "",
                        f"{reading.battery_r_ohm:.2f}" if hasattr(reading, 'battery_r_ohm') and reading.battery_r_ohm else "",
                    ])

            self.statusbar.showMessage(f"Exported {len(self._accumulated_readings)} readings to {Path(file_path).name}")

        except Exception as e:
            QMessageBox.warning(self, "Export Error", f"Failed to export CSV: {e}")

    def _connect_ble_responsive(self, address: str) -> None:
        """Run BLEDevice.connect() in a worker thread while the GUI keeps running.

        Callers (Connect button, auto-connect on test start) still get a synchronous
        result; a nested event loop processes GUI events until the connect finishes.
        """
        import threading
        from PySide6.QtWidgets import QApplication

        result = {}
        done = threading.Event()

        def worker():
            try:
                self.device.connect(address)
            except Exception as e:  # re-raised on the GUI thread
                result["error"] = e
            finally:
                done.set()

        self.control_panel.connect_btn.setEnabled(False)
        self.statusbar.showMessage("Connecting via Bluetooth...")
        QApplication.setOverrideCursor(Qt.WaitCursor)
        loop = QEventLoop()
        timer = QTimer()
        timer.timeout.connect(lambda: done.is_set() and loop.quit())
        try:
            threading.Thread(target=worker, daemon=True).start()
            timer.start(50)
            loop.exec()
        finally:
            timer.stop()
            QApplication.restoreOverrideCursor()
            self.control_panel.connect_btn.setEnabled(True)
        if "error" in result:
            raise result["error"]

    def _is_ble(self) -> bool:
        return isinstance(self.device, BLEDevice)

    @staticmethod
    def _ble_test_config(test_config: dict, readings: list) -> dict:
        """Describe a Bluetooth test honestly in the saved config.

        The setpoint cannot be set or read over Bluetooth, so the hidden panel
        value is replaced by the measured average current while the load was on.
        """
        cfg = dict(test_config)
        currents = [r.current_a for r in readings if getattr(r, "current_a", 0) > 0.005]
        avg_current = round(sum(currents) / len(currents), 3) if currents else 0.0
        for key in ("discharge_type", "load_type"):
            if key in cfg:
                cfg[key] = "Current"
        for key in ("discharge_type_index", "load_type_index"):
            if key in cfg:
                cfg[key] = 0
        cfg["value"] = avg_current
        if "value_unit" in cfg:
            cfg["value_unit"] = "A"
        cfg["connection"] = "bluetooth"
        cfg["setpoint_source"] = "device (not settable over Bluetooth); value = measured average current"
        cfg["cutoff_source"] = "software (app, 0.1 V resolution)"
        return cfg

    def _setpoint_text(self, mode_name: str, value_str: str) -> str:
        """Describe the load setpoint for status messages.

        Over Bluetooth the setpoint cannot be set, so the test runs at whatever
        is configured on the device; do not echo the (hidden) panel value.
        """
        if self._is_ble():
            return "setpoint from device"
        return f"{mode_name} {value_str}"

    def _cutoff_text(self, voltage_cutoff: float) -> str:
        return f"{'SW cutoff' if self._is_ble() else 'cutoff'} {voltage_cutoff}V"

    @Slot(int, float, float, int)
    def _on_apply_settings(self, discharge_type: int, value: float, voltage_cutoff: float, duration_s: int) -> None:
        """Apply test configuration settings to the device without starting a test.

        Args:
            discharge_type: 0=CC, 1=CP, 2=CR
            value: Current (A), Power (W), or Resistance (Ω) depending on type
            voltage_cutoff: Voltage cutoff in V
            duration_s: Duration in seconds (0 for no limit)
        """
        if not self.device or not self.device.is_connected:
            self.statusbar.showMessage("Cannot apply settings: device not connected")
            return

        mode_names = ["CC", "CP", "CR"]

        # Set mode and value based on discharge type
        # GUI button IDs: 0=CC, 1=CP, 2=CV, 3=CR
        if discharge_type == 0:  # Constant Current
            self.control_panel.mode_btn_group.button(0).setChecked(True)
            self.control_panel.current_spin.setValue(value)
            self.device.set_mode(0, value)  # Set mode with value
            mode_str = f"{value}A"
        elif discharge_type == 1:  # Constant Power
            self.control_panel.mode_btn_group.button(1).setChecked(True)
            self.control_panel.power_spin.setValue(value)
            self.device.set_mode(1, value)  # Set mode with value
            mode_str = f"{value}W"
        elif discharge_type == 2:  # Constant Resistance
            self.control_panel.mode_btn_group.button(3).setChecked(True)
            self.control_panel.resistance_spin.setValue(value)
            self.device.set_mode(3, value)  # Set mode with value
            mode_str = f"{value}Ω"

        # Update mode controls in control panel
        self.control_panel._current_mode = discharge_type if discharge_type < 2 else 3
        self.control_panel._update_mode_controls()

        # Set voltage cutoff
        self.control_panel.cutoff_spin.setValue(voltage_cutoff)
        self.device.set_voltage_cutoff(voltage_cutoff)

        # Set duration (or clear if 0)
        if duration_s > 0:
            hours = duration_s // 3600
            minutes = (duration_s % 3600) // 60
            self.control_panel.discharge_hours_spin.setValue(hours)
            self.control_panel.discharge_mins_spin.setValue(minutes)
            if hasattr(self.device, 'set_discharge_time'):
                self.device.set_discharge_time(hours, minutes)
            time_str = f", {'SW ' if self._is_ble() else ''}time limit {hours}h {minutes}m"
        else:
            self.control_panel.discharge_hours_spin.setValue(0)
            self.control_panel.discharge_mins_spin.setValue(0)
            if hasattr(self.device, 'set_discharge_time'):
                self.device.set_discharge_time(0, 0)
            time_str = ""

        self.statusbar.showMessage(
            f"Applied: {self._setpoint_text(mode_names[discharge_type], mode_str)}, "
            f"{self._cutoff_text(voltage_cutoff)}{time_str}")

    def _on_device_status(self, status: DeviceStatus) -> None:
        """Handle device status update (called from device thread).

        IMPORTANT: This runs in a background thread - only emit signals here,
        do NOT access GUI elements or perform database operations directly.
        """
        self._last_status_at = time.time()  # Freshness of device.last_status (_live_battery_voltage)
        # Reception time in the device thread: the GUI may process the status later (pulse test).
        # USB HID already stamps it when the measurement (COUNTERS) arrives.
        try:
            if getattr(status, "received_at", None) is None:
                status.received_at = time.monotonic()
        except AttributeError:
            pass
        # Skip if still processing previous update (prevents signal queue buildup)
        if self._processing_status:
            return
        # Emit signal to handle on main thread
        self.status_updated.emit(status)

    def _on_device_error(self, message: str) -> None:
        """Handle device error (called from device thread)."""
        # Emit signal to handle on main thread
        self.error_occurred.emit(message)

    def _on_prepare_needed(self) -> None:
        """Handle device needing USB prepare (called from device thread)."""
        # Emit signal to handle on main thread
        self.prepare_needed.emit()

    # Timeout for the macOS password dialog before giving up
    USB_PREPARE_TIMEOUT = 60  # seconds

    @Slot()
    def _run_usb_prepare(self) -> None:
        """Run USB prepare script with admin privileges to initialize device.

        On macOS, the DL24P requires a SET_IDLE HID class request after power-cycling
        that macOS doesn't send during USB enumeration (Windows does). This runs
        usb_prepare.py via osascript to prompt for admin credentials.
        """
        if sys.platform != 'darwin':
            QMessageBox.information(
                self, "Device Not Responding",
                "The device was detected but is not responding.\n\n"
                "Try unplugging and re-plugging the USB cable, then reconnect."
            )
            return

        # If USB prepare already succeeded this session, just try reconnecting
        if self._usb_prepare_done:
            self.statusbar.showMessage("Device not responding — attempting reconnect...")
            self._reconnect_after_prepare()
            return

        self.statusbar.showMessage("No response from device — USB initialization needed")

        # Locate usb_prepare.py
        if getattr(sys, 'frozen', False):
            bundle_dir = Path(getattr(sys, '_MEIPASS', Path(sys.executable).parent))
            usb_prepare_path = bundle_dir / 'usb_prepare.py'
        else:
            usb_prepare_path = Path(__file__).resolve().parent.parent.parent / 'usb_prepare.py'

        if not usb_prepare_path.exists():
            QMessageBox.warning(
                self, "Device Not Responding",
                "The device was detected but is not responding.\n\n"
                "The USB initialization script could not be found.\n"
                "Run manually in a terminal:\n\n"
                "  sudo python usb_prepare.py"
            )
            self.statusbar.showMessage("Disconnected — USB init script not found")
            return

        # Explain what's about to happen
        explain = QMessageBox(self)
        explain.setIcon(QMessageBox.Information)
        explain.setWindowTitle("USB Device Initialization Required")
        explain.setText(
            "The DL24P was detected but is not responding to commands."
        )
        explain.setInformativeText(
            "After power-cycling, the device needs a one-time USB reset that "
            "requires administrator privileges.\n\n"
            "macOS will ask for your password to perform this initialization. "
            "This is safe — it sends a standard USB HID reset command to the device."
        )
        explain.setStandardButtons(QMessageBox.Ok | QMessageBox.Cancel)
        explain.setDefaultButton(QMessageBox.Ok)
        explain.button(QMessageBox.Ok).setText("Continue")
        if explain.exec() != QMessageBox.Ok:
            self.statusbar.showMessage("USB initialization cancelled — device not connected")
            return

        # Disconnect first so usb_prepare.py can claim the device
        self.statusbar.showMessage("Releasing USB device for initialization...")
        from PySide6.QtWidgets import QApplication
        QApplication.processEvents()  # Ensure dialog is dismissed and status bar updates
        if self.device and self.device.is_connected:
            self.device.disconnect()
            self.connection_changed.emit(False)

        self.statusbar.showMessage("Requesting administrator authorization...")
        QApplication.processEvents()

        # Build the shell command for osascript
        # In frozen builds, sys.executable is the app binary, not Python
        if getattr(sys, 'frozen', False):
            import shutil
            python_exec = shutil.which('python3') or '/usr/bin/python3'
        else:
            python_exec = sys.executable
        cmd_str = (
            f'DYLD_LIBRARY_PATH=/opt/homebrew/lib '
            f'{python_exec} -B {usb_prepare_path}'
        )
        cmd_str_escaped = cmd_str.replace('\\', '\\\\').replace('"', '\\"')

        # Use 'with prompt' to show "Test Bench" in the macOS auth dialog
        prompt_text = (
            "Test Bench needs to send a USB reset command to initialize "
            "the DL24P device."
        )
        prompt_escaped = prompt_text.replace('\\', '\\\\').replace('"', '\\"')
        applescript = (
            f'do shell script "{cmd_str_escaped}" '
            f'with prompt "{prompt_escaped}" '
            f'with administrator privileges'
        )

        try:
            result = subprocess.run(
                ['osascript', '-e', applescript],
                capture_output=True, text=True, timeout=self.USB_PREPARE_TIMEOUT
            )
            if result.returncode == 0:
                self._usb_prepare_done = True
                self.statusbar.showMessage("USB device initialized — waiting for device to re-enumerate...")
                self._reconnect_after_prepare()
            else:
                stderr = result.stderr.strip()
                if 'User canceled' in stderr or 'canceled' in stderr.lower():
                    self.statusbar.showMessage("Disconnected — USB initialization cancelled")
                    self._show_prepare_cancelled_dialog()
                else:
                    self.statusbar.showMessage("Disconnected — USB initialization failed")
                    QMessageBox.warning(
                        self, "USB Initialization Failed",
                        f"The initialization did not complete successfully.\n\n{stderr[:200]}"
                    )
        except subprocess.TimeoutExpired:
            self.statusbar.showMessage("Disconnected — password dialog timed out")
            self._show_prepare_cancelled_dialog()
        except Exception as e:
            self.statusbar.showMessage("Disconnected — USB initialization error")
            QMessageBox.warning(
                self, "USB Initialization Error",
                f"An unexpected error occurred:\n\n{e}"
            )

    def _show_prepare_cancelled_dialog(self) -> None:
        """Show dialog explaining that the device cannot work without USB init."""
        dlg = QMessageBox(self)
        dlg.setIcon(QMessageBox.Warning)
        dlg.setWindowTitle("Connection Not Established")
        dlg.setText("The device could not be initialized.")
        dlg.setInformativeText(
            "The DL24P requires a USB reset command after power-cycling, "
            "which needs your macOS password.\n\n"
            "Without this step, the device will not respond to the app.\n\n"
            "To try again, click Connect."
        )
        dlg.setStandardButtons(QMessageBox.Ok)
        dlg.exec()

    # Retry parameters for reconnect after USB prepare
    RECONNECT_POLL_INTERVAL_MS = 500  # Check for device every 500ms
    RECONNECT_MAX_ATTEMPTS = 10  # Up to 5 seconds of polling

    def _reconnect_after_prepare(self) -> None:
        """Reconnect to device after USB prepare, polling for HID re-enumeration."""
        self._reconnect_attempts = 0
        self._reconnect_poll_timer = QTimer(self)
        self._reconnect_poll_timer.timeout.connect(self._try_reconnect)
        self._reconnect_poll_timer.start(self.RECONNECT_POLL_INTERVAL_MS)

    def _try_reconnect(self) -> None:
        """Single reconnect attempt — called by polling timer."""
        self._reconnect_attempts += 1

        # Check if device has re-enumerated on the USB bus
        try:
            import hid as hid_mod
            devices = hid_mod.enumerate(0x0483, 0x5750)
        except Exception:
            devices = []

        if devices:
            self._reconnect_poll_timer.stop()
            self.statusbar.showMessage("Device found — reconnecting...")
            try:
                self.control_panel._refresh_ports()
                self._connect_device()
            except Exception as e:
                self.statusbar.showMessage(f"Reconnect failed: {e}")
                self._show_reconnect_failed_dialog()
            return

        if self._reconnect_attempts >= self.RECONNECT_MAX_ATTEMPTS:
            self._reconnect_poll_timer.stop()
            self.statusbar.showMessage("Device did not re-enumerate — reconnect failed")
            self._show_reconnect_failed_dialog()
            return

        self.statusbar.showMessage(
            f"Waiting for device to re-enumerate... "
            f"({self._reconnect_attempts}/{self.RECONNECT_MAX_ATTEMPTS})"
        )

    def _show_reconnect_failed_dialog(self) -> None:
        """Show a simple failure dialog after reconnect attempts are exhausted."""
        QMessageBox.warning(
            self, "Reconnect Failed",
            "The device did not reappear after USB initialization.\n\n"
            "Click Connect to try again manually."
        )

    @Slot(bool)
    def _on_ble_link_changed(self, connected: bool) -> None:
        """Bluetooth link dropped or came back (BLEDevice reconnects on its own)."""
        if connected:
            self.statusbar.showMessage("Bluetooth reconnected - software cutoff/time limit active again")
            # Same channel as the "connection lost" notice, so whoever got that one gets this too
            self._send_notification("Load Test Bench", "Bluetooth connection restored.", event="aborted")
            return
        test_running = self._test_logging
        msg = ("Bluetooth connection lost. The load may still be ON and the software "
               "cutoff/time limit is NOT active until the app reconnects (retrying every few seconds). "
               "Only the cutoff set on the device itself protects the battery now.")
        self.statusbar.showMessage("Bluetooth connection lost - reconnecting... (load may still be ON)")
        self._send_notification("Load Test Bench", msg, event="aborted")
        if test_running:
            box = QMessageBox(QMessageBox.Warning, "Bluetooth connection lost", msg, QMessageBox.Ok, self)
            box.setModal(False)
            box.show()

    @Slot(str)
    def _show_error_message(self, message: str) -> None:
        """Show error message in status bar (runs on main thread)."""
        self.statusbar.showMessage(f"Error: {message}")

    def _on_test_progress(self, progress: TestProgress) -> None:
        """Handle test progress update."""
        self.test_progress.emit(progress)

    def _on_test_complete(self, session: TestSession) -> None:
        """Handle test completion."""
        self.history_panel.refresh()
        self.statusbar.showMessage(
            f"Test complete: {session.final_capacity_mah:.0f}mAh / {session.final_energy_wh:.2f}Wh"
        )

    @Slot(DeviceStatus)
    def _update_ui_status(self, status: DeviceStatus) -> None:
        """Update UI with device status (runs on main thread via signal)."""
        # Mark as processing to prevent signal queue buildup
        self._processing_status = True
        try:
            self._do_update_ui_status(status)
        finally:
            self._processing_status = False

    def _do_update_ui_status(self, status: DeviceStatus) -> None:
        """Internal method to update UI with device status."""
        # Track last device voltage for auto-detect feature
        self._last_device_voltage = status.voltage_v

        # Update live voltage in Auto PS voltage field (Power Bank)
        # Skip if voltage has been frozen by auto-detect sequence
        if status.voltage_v > 0 and not self._pb_auto_voltage_frozen:
            if self.power_bank_panel.ps_auto_checkbox.isChecked():
                self.power_bank_panel.ps_voltage_spin.blockSignals(True)
                self.power_bank_panel.ps_voltage_spin.setValue(round(status.voltage_v, 2))
                self.power_bank_panel.ps_voltage_spin.blockSignals(False)

        # Show "Communication established" on first successful response after connect
        if self._awaiting_first_status:
            self._awaiting_first_status = False
            if isinstance(self.device, BLEDevice):
                self.statusbar.showMessage(
                    f"Communication established (Bluetooth LE) — {status.voltage_v:.1f}V; "
                    "set current/mode on the device, cutoff/time limit enforced by the app"
                )
            else:
                conn_type_str = "USB HID" if isinstance(self.device, USBHIDDevice) else "Serial"
                self.statusbar.showMessage(
                    f"Communication established ({conn_type_str}) — {status.voltage_v:.2f}V"
                )

        # Log data first (before UI update) if enabled
        if self._logging_active and self._current_session:
            # Check if enough time has elapsed since last log
            import time
            current_time = time.time()
            should_log = False

            if self._last_log_time is None:
                # First reading - always log
                should_log = True
            elif (current_time - self._last_log_time) >= self._sample_interval:
                # Enough time has elapsed
                should_log = True

            if should_log:
                self._last_log_time = current_time

                # Determine setpoint fields based on current mode
                # Device mode: 0=CC, 1=CV, 2=CR, 3=CP
                load_mode = None
                set_current_a = None
                set_voltage_v = None
                set_power_w = None
                set_resistance_ohm = None

                if status.mode is not None and status.value_set is not None:
                    if status.mode == 0:  # CC mode
                        load_mode = "CC"
                        set_current_a = status.value_set
                    elif status.mode == 1:  # CV mode
                        load_mode = "CV"
                        set_voltage_v = status.value_set
                    elif status.mode == 2:  # CR mode
                        load_mode = "CR"
                        set_resistance_ohm = status.value_set
                    elif status.mode == 3:  # CP mode
                        load_mode = "CP"
                        set_power_w = status.value_set

                # Get cutoff voltage (available for all modes)
                cutoff_voltage_v = status.voltage_cutoff if status.voltage_cutoff is not None else None

                reading = Reading(
                    timestamp=datetime.now(),
                    voltage_v=status.voltage_v,
                    current_a=status.current_a,
                    power_w=status.power_w,
                    energy_wh=status.energy_wh,
                    capacity_mah=status.capacity_mah,
                    mosfet_temp_c=status.mosfet_temp_c,
                    ext_temp_c=status.ext_temp_c,
                    fan_speed_rpm=status.fan_speed_rpm,
                    load_r_ohm=status.load_r_ohm,
                    battery_r_ohm=status.battery_r_ohm,
                    runtime_s=status.runtime_seconds,
                    load_mode=load_mode,
                    set_current_a=set_current_a,
                    set_voltage_v=set_voltage_v,
                    set_power_w=set_power_w,
                    set_resistance_ohm=set_resistance_ohm,
                    cutoff_voltage_v=cutoff_voltage_v,
                )
                # Queue reading for background database writer (non-blocking)
                try:
                    self._db_queue.put_nowait((self._current_session.id, reading))
                except:
                    pass  # Drop if queue full (very unlikely with 10k capacity)

                # Don't append to _current_session.readings - it's an unbounded list that causes GUI hang
                # All data is preserved in database and _accumulated_readings (bounded deque)
                self._accumulated_readings.append(reading)

        # Check alerts
        self.notifier.check(status)

        # Update test progress bar in automation panel
        if self._test_logging:
            elapsed = self.plot_panel.get_elapsed_time()
            if (status.load_on and getattr(status, "measurement_valid", True)
                    and (status.current_a or 0) > 0.01):  # Same readings as loaded_temperature
                self.battery_capacity_panel.add_battery_temperature(getattr(status, "ext_temp_c", None))
            if self._hppc is not None and status.load_on and getattr(status, "measurement_valid", True):
                self._step_hppc(status)
            # The profile time starts when current flows; then every reading counts (0 A segments too)
            if (self._profile is not None and status.load_on and getattr(status, "measurement_valid", True)
                    and (self._profile.started or (status.current_a or 0) > 0.01)):
                self._step_profile()
            # Readings during a resistance-check pulse or a rest between rate steps do not count
            # in the median voltage
            in_pulse = self._hppc is not None and self._hppc.in_pulse
            self.battery_capacity_panel.update_test_progress(elapsed, status.capacity_mah,
                                                      0.0 if in_pulse or self._rate_resting else status.voltage_v,
                                                      status.energy_wh)
            if self._rate_resting and self._rate_rest_timer is not None and self._rate_plan is not None:
                remaining = max(0, self._rate_rest_timer.remainingTime() // 1000)
                self.battery_capacity_panel.status_label.setText(
                    f"Rest {remaining} s, then {self._rate_plan.current_a:g} A")
            self.power_bank_panel.update_test_progress(elapsed, status.capacity_mah,
                                                      status.voltage_v, status.energy_wh, status.current_a)

        # Pulse communication indicator to show data received
        self.control_panel.pulse_comm_indicator()

        self.status_panel.update_status(status)
        self.battery_load_panel.update_status(status)
        self._check_ext_temp_cutoff(status)
        if self._monitor_running and getattr(status, "measurement_valid", True):
            self._check_monitor_load_off(status)
            for monitor_event, values in self.monitor_panel.update_status(status):
                self._on_monitor_event(monitor_event, values)

        # Poll load state during test — abort test if load is off
        # This only applies to automated tests, not manual logging. Only real measurements
        # count: a status without a COUNTERS reply carries a placeholder load_on=False.
        # Monitor runs with the load off on purpose
        if (self._test_logging and self._current_session and getattr(status, "measurement_valid", True)
                and not self._monitor_running and not self._rate_resting):
            import time as _time
            if status.load_on:
                self._load_off_count = 0  # Reset counter when load is on
            else:
                # Allow a 3-second grace period after load turn-on for it to take effect
                # During start delay, the timer is active so skip load-off detection entirely
                if (getattr(self, '_start_delay_timer', None) is not None or
                        getattr(self, '_pb_start_delay_timer', None) is not None):
                    grace_elapsed = False
                else:
                    grace_elapsed = (_time.time() - getattr(self, '_logging_started_at', 0)) > 3.0
                if grace_elapsed:
                    self._load_off_count += 1

                if (self._load_off_count >= self._load_off_abort_threshold
                        and not self._rate_step_after_cutoff(status)):
                    # Load has been off for multiple consecutive polls — abort test
                    num_readings = len(self._accumulated_readings)
                    self._load_off_count = 0
                    self._stop_test_logging()
                    self._enable_controls_after_test()

                    # Determine which test was running before stopping panels
                    pb_was_running = self.power_bank_panel.start_btn.text() == "Abort"
                    bl_was_running = self.battery_load_panel._test_running
                    cl_was_running = self.charger_panel._test_running

                    # Stop the automation test if running
                    self.battery_capacity_panel._update_ui_stopped()

                    # Stop power bank test if running
                    if pb_was_running:
                        self.power_bank_panel._update_ui_stopped()

                    # Stop battery load test if running
                    if bl_was_running:
                        # Pulse test: tripped (on the temperature cutoff, if that switched the load off)
                        self.battery_load_panel.record_load_off(
                            TEMPERATURE if getattr(self, "_temp_cutoff_tripped", False) else None)
                        self.battery_load_panel._test_timer.stop()
                        self.battery_load_panel.start_btn.setText("Start")
                        self.battery_load_panel.start_btn.setEnabled(True)
                        self.battery_load_panel.status_label.setText("Test Aborted (Load Off)")
                        self.battery_load_panel.progress_bar.setValue(100)
                        self.battery_load_panel._test_running = False
                        # Not a complete sweep (e.g. the device's own cutoff): no rating,
                        # but show the fit of the partial sweep like a normal stop does
                        self.battery_load_panel.last_test_completed = False
                        self._update_battery_load_summary()

                    # Stop charger load test if running
                    if cl_was_running:
                        self.charger_panel._test_timer.stop()
                        self.charger_panel.start_btn.setText("Start")
                        self.charger_panel.start_btn.setEnabled(True)
                        self.charger_panel.status_label.setText("Test Aborted (Load Off)")
                        self.charger_panel.progress_bar.setValue(100)
                        self.charger_panel._test_running = False

                    # Determine which test was running
                    if pb_was_running:
                        test_type = "Power Bank Capacity"
                        bat_name = self.power_bank_panel.power_bank_name_edit.text().strip() or "Power Bank"
                    elif bl_was_running:
                        test_type = "Battery Load"
                        bat_name = self.battery_load_panel.battery_info_widget.battery_name_edit.text().strip() or "Battery"
                    elif cl_was_running:
                        test_type = "Charger Load"
                        bat_name = self.charger_panel.charger_name_edit.text().strip() or "Device"
                    else:
                        test_type = "Battery Capacity"
                        bat_name = self.battery_capacity_panel.battery_info_widget.battery_name_edit.text().strip() or "Battery"

                    # Save test data if auto-save is enabled
                    saved_path = None
                    if pb_was_running:
                        if self.power_bank_panel.autosave_checkbox.isChecked():
                            saved_path = self._save_power_bank_json()
                            if saved_path:
                                self.history_panel.refresh()
                    elif bl_was_running:
                        # Save with the panel that ran the test, not the first one with autosave
                        if self.battery_load_panel.autosave_checkbox.isChecked():
                            saved_path = self._save_battery_load_json()
                            if saved_path:
                                self.history_panel.refresh()
                    elif cl_was_running:
                        if self.charger_panel.autosave_checkbox.isChecked():
                            saved_path = self._save_charger_json()
                            if saved_path:
                                self.history_panel.refresh()
                    elif self.battery_capacity_panel.autosave_checkbox.isChecked():
                        saved_path = self._save_test_json()

                    now_str = datetime.now().strftime("%Y-%m-%d %H:%M")

                    # Build test-specific summary for notification
                    if bl_was_running:
                        runtime_txt = self.battery_load_panel.summary_runtime_item.text()
                        loadtype_txt = self.battery_load_panel.summary_loadtype_item.text()
                        loadrange_txt = self.battery_load_panel.summary_loadrange_item.text()
                        resistance_txt = self.battery_load_panel.summary_resistance_item.text()
                        msg = (
                            f"{test_type} test on {bat_name} aborted (load off) at {now_str}\n"
                            f"Runtime: {runtime_txt}, Load: {loadtype_txt} {loadrange_txt}, "
                            f"Resistance: {resistance_txt}"
                        )
                    elif cl_was_running:
                        runtime_txt = self.charger_panel.summary_runtime_item.text()
                        loadtype_txt = self.charger_panel.summary_loadtype_item.text()
                        loadrange_txt = self.charger_panel.summary_loadrange_item.text()
                        msg = (
                            f"{test_type} test on {bat_name} aborted (load off) at {now_str}\n"
                            f"Runtime: {runtime_txt}, Load: {loadtype_txt} {loadrange_txt}"
                        )
                    elif pb_was_running:
                        runtime_txt = self.power_bank_panel.elapsed_label.text()
                        capacity_txt = self.power_bank_panel.summary_capacity_item.text()
                        energy_txt = self.power_bank_panel.summary_energy_item.text()
                        avg_v_txt = self.power_bank_panel.summary_avg_voltage_item.text()
                        msg = (
                            f"{test_type} test on {bat_name} aborted (load off) at {now_str}\n"
                            f"Runtime: {runtime_txt}, Capacity: {capacity_txt}, "
                            f"Energy: {energy_txt}, Avg V: {avg_v_txt}"
                        )
                    else:
                        # Battery Capacity
                        runtime_txt = self.battery_capacity_panel.summary_runtime_item.text()
                        capacity_txt = self.battery_capacity_panel.summary_capacity_item.text()
                        energy_txt = self.battery_capacity_panel.summary_energy_item.text()
                        voltage_txt = self.battery_capacity_panel.summary_voltage_item.text()
                        msg = (
                            f"{test_type} test on {bat_name} aborted (load off) at {now_str}\n"
                            f"Runtime: {runtime_txt}, Capacity: {capacity_txt}, "
                            f"Energy: {energy_txt}, Median V: {voltage_txt}"
                        )

                    push_status = self._send_notification("Load Test Bench", msg, event="aborted")
                    parts = [f"Test aborted (load off). Logged {num_readings} readings."]
                    if saved_path:
                        parts.append(f"Auto-saved {Path(saved_path).name}.")
                    parts.append(push_status + ".")
                    self.statusbar.showMessage(" ".join(parts))

        self._prev_load_on = status.load_on

        # Only add data to plot when logging is active
        if self._logging_active:
            self.plot_panel.add_data_point(status)

        # Update logged time and points count display
        elapsed = self.plot_panel.get_elapsed_time()
        if elapsed > 0:
            self.status_panel.set_logging_time(elapsed)
        points = self.plot_panel.get_points_count()
        self.status_panel.set_points_count(points)

        self.control_panel.update_status(status)

    @Slot(bool)
    def _update_ui_connection(self, connected: bool) -> None:
        """Update UI for connection state change."""
        self.control_panel.set_connected(connected)
        self.status_panel.set_connected(connected)
        self.battery_capacity_panel.set_connected(connected)
        self.battery_load_panel.set_connected(connected)
        self.charger_panel.set_connected(connected)
        self.battery_charger_panel.set_connected(connected)
        self.power_bank_panel.set_connected(connected)

        # Update menu actions
        self.connect_action.setEnabled(not connected)
        self.disconnect_action.setEnabled(connected)
        self.reset_action.setEnabled(connected)
        self.device_settings_action.setEnabled(connected)

        if not connected:
            self.status_panel.clear()

    @Slot()
    def _toggle_battery_capacity_panel(self) -> None:
        """Toggle visibility of the Test Automation panel content."""
        is_visible = self.bottom_tabs.isVisible()
        panel_height = 380

        if is_visible:
            # Collapse: store current window height, hide tabs, shrink window
            self._expanded_window_height = self.height()
            self.bottom_tabs.setVisible(False)
            self.automation_content.setFixedHeight(0)
            self.battery_capacity_toggle.setArrowType(Qt.RightArrow)
            # Shrink window
            self.setFixedHeight(self.height() - panel_height)
            # Remove fixed height constraint to allow future resizing
            self.setMinimumHeight(200)
            self.setMaximumHeight(16777215)  # QWIDGETSIZE_MAX
        else:
            # Expand: restore tabs and window height
            self.automation_content.setFixedHeight(panel_height)
            self.bottom_tabs.setVisible(True)
            self.battery_capacity_toggle.setArrowType(Qt.DownArrow)
            # Restore window height
            target_height = getattr(self, '_expanded_window_height', self.height() + panel_height)
            self.setFixedHeight(target_height)
            # Remove fixed height constraint
            self.setMinimumHeight(400)
            self.setMaximumHeight(16777215)

        self._save_automation_panel_state()

    @Slot()
    def _on_timer(self) -> None:
        """Periodic UI update."""
        # Refresh port list occasionally
        pass

    @Slot()
    def _show_debug_window(self) -> None:
        """Show the debug console window."""
        self.debug_window.show()
        self.debug_window.raise_()

    def _on_device_debug(self, event_type: str, message: str, data: bytes) -> None:
        """Handle debug event from device (called from device thread)."""
        # Emit signal to handle in main thread
        self.debug_message.emit(event_type, message, data)

    @Slot(str, str, bytes)
    def _debug_file_writer(self) -> None:
        """Background thread that writes debug messages to file."""
        import queue
        while self._debug_writer_running:
            try:
                # Wait up to 1 second for a message
                log_line = self._debug_queue.get(timeout=1.0)
                if log_line is None:  # Shutdown signal
                    break
                # Write to file
                with open(self.DEBUG_LOG_FILE, 'a') as f:
                    f.write(log_line)
            except queue.Empty:
                continue
            except Exception:
                pass  # Silently ignore errors in background thread

    def _database_writer(self) -> None:
        """Background thread that writes readings to database."""
        import queue
        import time
        pending_readings = []
        last_commit_time = time.time()

        while self._db_writer_running:
            try:
                # Wait up to 1 second for a reading
                item = self._db_queue.get(timeout=1.0)
                if item is None:  # Shutdown signal
                    break

                session_id, reading = item
                # Add reading without commit
                self.database.add_reading(session_id, reading, commit=False)
                pending_readings.append(reading)

                # Commit every 10 seconds or 100 readings (whichever comes first)
                current_time = time.time()
                if (current_time - last_commit_time >= 10.0) or (len(pending_readings) >= 100):
                    self.database.commit()
                    pending_readings.clear()
                    last_commit_time = current_time

            except queue.Empty:
                # Timeout - commit any pending readings
                if pending_readings:
                    try:
                        self.database.commit()
                        pending_readings.clear()
                        last_commit_time = time.time()
                    except:
                        pass
                continue
            except Exception:
                pass  # Silently ignore errors in background thread

        # Final commit on shutdown
        if pending_readings:
            try:
                self.database.commit()
            except:
                pass

    def _on_debug_message(self, event_type: str, message: str, data: bytes) -> None:
        """Handle debug message in main thread."""
        # Queue to file if debug logging is enabled (written by background thread)
        if hasattr(self, 'logging_action') and self.logging_action.isChecked():
            try:
                timestamp = datetime.now().strftime("%H:%M:%S.%f")[:-3]
                log_line = f"[{timestamp}] {event_type}: {message}"
                if data:
                    log_line += f" | data={data[:20].hex()}"
                log_line += "\n"
                # Non-blocking put - will drop if queue is full
                self._debug_queue.put_nowait(log_line)
            except:
                pass  # Drop message if queue is full

        # Only update debug window if it's visible (prevents 21,600+ GUI ops/hour when hidden)
        if not self.debug_window.isVisible():
            return

        if event_type in ("SEND", "RECV"):
            self.debug_window.log(message, event_type)
            if data:
                self.debug_window.log_bytes(data, event_type)
        elif event_type == "PARSE":
            self.debug_window.log_parsed(message)
        elif event_type == "ERROR":
            self.debug_window.log_error(message)
        else:
            self.debug_window.log_info(message)

    @Slot(bytes)
    def _send_raw_command(self, data: bytes) -> None:
        """Send raw command bytes to device."""
        if self.device and self.device.is_connected:
            self.device.send_command(data)
        else:
            self.debug_window.log_error("Not connected to device")

    def _cancel_start_delays(self) -> None:
        """Stop every pending test start countdown (each would configure the device and switch the load on)."""
        for name in ("_start_delay_timer", "_pb_start_delay_timer", "_bl_start_delay_timer",
                     "_cl_start_delay_timer", "_bc_start_delay_timer"):
            timer = getattr(self, name, None)
            if timer is not None:
                timer.stop()
                setattr(self, name, None)

    def closeEvent(self, event: QCloseEvent) -> None:
        """Handle window close."""
        if self.test_runner and self.test_runner.is_running:
            reply = QMessageBox.question(
                self,
                "Test Running",
                "A test is currently running. Stop it and quit?",
                QMessageBox.Yes | QMessageBox.No,
            )
            if reply == QMessageBox.No:
                event.ignore()
                return
            self.test_runner.stop()

        # Sweep and pulse tests run on panel timers, outside the test runner: stop them and
        # switch the load off before the device is disconnected (a pulse may be on right now)
        sweep_panels = [p for p in (self.battery_load_panel, self.charger_panel, self.battery_charger_panel)
                        if getattr(p, "_test_running", False)]
        if sweep_panels:
            reply = QMessageBox.question(
                self, "Test Running", "A test is currently running. Stop it and quit?",
                QMessageBox.Yes | QMessageBox.No)
            if reply == QMessageBox.No:
                event.ignore()
                return

        # Quitting: no start countdown may switch the load on any more (dialogs below run the
        # event loop, in which a pending countdown would otherwise fire)
        self._cancel_start_delays()

        if self._monitor_running:
            self._on_monitor_stop()  # Save the run (the load is off anyway)

        if sweep_panels:
            off = self.battery_load_panel.stop_for_shutdown()
            for panel in (self.charger_panel, self.battery_charger_panel):
                if getattr(panel, "_test_running", False):
                    panel._test_timer.stop()
                    panel._test_running = False
            if self.device and self.device.is_connected:
                try:
                    off = self.device.turn_off() is not False  # The final attempt decides
                except Exception:
                    off = False
            if not off:
                QMessageBox.critical(self, "Load Still On",
                                     "The load could NOT be switched off. Switch it off on the DL24P now.")

        # Save automation panel state before closing
        self._save_automation_panel_state()

        # End any manual logging session
        if self._current_session:
            self._current_session.end_time = datetime.now()
            self.database.update_session(self._current_session)

        # Stop background writer threads
        self._debug_writer_running = False
        self._db_writer_running = False
        try:
            self._debug_queue.put(None, timeout=1.0)  # Send shutdown signal
            self._db_queue.put(None, timeout=1.0)
            self._debug_writer_thread.join(timeout=2.0)  # Wait up to 2 seconds
            self._db_writer_thread.join(timeout=2.0)
        except:
            pass

        if self.device:
            self.device.disconnect()
        self.database.close()
        event.accept()
