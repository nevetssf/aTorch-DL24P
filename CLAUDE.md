# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

aTorch DL24P Control is a PySide6 GUI application for controlling the aTorch DL24P electronic load via USB HID. Used primarily for battery discharge testing with real-time data visualization.

## Development Guidelines

**IMPORTANT**: Always verify method names and API calls before implementing functionality:
- Do NOT assume method names - always check the actual implementation in the codebase
- Use Grep or Read tools to verify the correct method signatures
- Example: Device control uses `turn_on()` and `turn_off()`, NOT `set_load_on()`
- Check both `Device` and `USBHIDDevice` classes as they should have identical APIs
- When in doubt, search the codebase for existing usage patterns

## Environment

Activate the virtual environment before running anything:

```bash
source .venv/bin/activate
```

## Commands

```bash
# Run the application (Test Bench - device control + testing)
python -m load_test_bench.main

# Run the Test Viewer (standalone, no device needed)
python -m load_test_bench.viewer

# Run all tests
pytest

# Run a single test file
pytest tests/test_protocol.py

# Run with verbose output
pytest -v
```

## Launching the App

**IMPORTANT**: When launching the app (`python -m load_test_bench.main` or `python -m load_test_bench.viewer`):
1. **Kill previous instance first**: Before launching, find and kill any previous instance that you launched. Use the background task ID from the previous launch to stop it — do NOT do a blanket `pkill python` or similar, as the user may have other Python processes running.
2. **Run in background**: Always launch the app non-blocking (using `run_in_background`) so the user can continue interacting with you while the app is running.

## Architecture

### Device Communication (`load_test_bench/protocol/`)

Device classes with identical APIs:
- `Device` - Serial communication (legacy, unused)
- `USBHIDDevice` - USB HID communication (primary, VID=0x0483, PID=0x5750)
- `BLEDevice` (`ble_device.py`) - Bluetooth LE via `bleak` (limited, see "Protocol Differences" below)

Both use a polling thread that queries the device every 500ms for:
1. Counters (sub-cmd 0x05) - voltage, current, capacity, temperature, load state
2. Live data (sub-cmd 0x03) - mode settings, value_set, voltage cutoff

**USB HID Protocol Format:**
- Commands: `55 05 [cmd_type] [sub_cmd] [data...] EE FF` (64 bytes zero-padded, no checksum)
- Responses: `AA 05 [cmd_type] [sub_cmd] [payload...] EE FF`
- Init: `55 05 [01-0a] 04 00 00 00 00 EE FF` (fire-and-forget, ~160ms apart)
- Queries: `55 05 01 [03|05] EE FF` (device responds with payload)
- Set value: `55 05 01 [sub_cmd] [4-byte IEEE 754 float] EE FF`

**Mode Numbering Mismatch:**
- GUI buttons: 0=CC, 1=CP, 2=CV, 3=CR
- Device internal: 0=CC, 1=CV, 2=CR, 3=CP
- Translation required when reading mode from device status

**Control Panel Mode-Specific Inputs:**
When re-enabling controls after a test ends/aborts, only the input for the active mode should be enabled:
- CC → Current spinbox + Set button + preset current buttons only
- CP → Power spinbox + Set button only
- CV → Voltage spinbox + Set button only
- CR → Resistance spinbox + Set button only
- Shared controls (cutoff, discharge time, mode buttons) are always enabled
- Use `control_panel._update_mode_controls()` to apply this — never enable all spinboxes blindly

### GUI Structure (`load_test_bench/gui/`)

- `MainWindow` (`main_window.py`) - Orchestrates device connection, manages `TestRunner`, routes status updates to all panels
- `ControlPanel` - Connection UI, mode buttons (CC/CP/CV/CR), load on/off, parameter spinboxes
- `PlotPanel` - Real-time pyqtgraph plots with auto-scaling
- `StatusPanel` - Live readings display (voltage, current, power, temperature)
- `HistoryPanel` - Browses past sessions from the database/JSON files and loads them back into the plot
- `DatabaseDialog` - Database statistics and purge (Tools → Database Management)
- `SettingsDialog` / `DeviceSettingsDialog` - App and device settings, including test start delay
- `DebugWindow` - Raw protocol SEND/RECV log (see Debug Window Optimization below)

**Test panels** (one per test type, each a `QWidget` embedded in the bottom tabs — there is no single generic "AutomationPanel"):
- `BatteryCapacityPanel` - Discharge tests (CC mode, voltage cutoff, time limit)
- `BatteryLoadPanel` - Load curve characterization (current/resistance sweep) and pulse test
- `BatteryChargerPanel` - Charger output characterization
- `ChargerPanel` - AC adapter / charger load testing
- `PowerBankPanel` - Power bank capacity and efficiency testing
- `MonitorPanel` - Logs voltage and external temperature with the load off (e.g. a battery on a charger)
- `PlaceholderPanel` - Stand-in for not-yet-implemented test types
- `BatteryInfoWidget` - Shared battery metadata fields (name, manufacturer, capacity, manufactured date) reused across test panels

Each test panel follows the state-persistence pattern described in "Test Automation Panel State Persistence" below and drives a `TestRunner` (see `load_test_bench/automation/`).

### Test Automation (`load_test_bench/automation/`)

- `TestRunner` (`test_runner.py`) - Drives a running test: state machine (`TestState`), progress tracking (`TestProgress`), voltage-cutoff/time-limit stop conditions, pre-test reset sequence
- `profiles.py` - `TestProfile` base class and variants (`DischargeProfile`, `CycleProfile`, `TimedProfile`, `SteppedProfile`), serialized as JSON in `profiles/`
- `scheduler.py` - `Scheduler` / `ScheduledTest` for queuing tests to run automatically

### Alerts (`load_test_bench/alerts/`)

- `conditions.py` - `AlertCondition` subclasses evaluated against live readings: `VoltageAlert`, `TemperatureAlert`, `OvercurrentAlert`, `OvervoltageAlert`, `CapacityAlert`, `TestCompleteAlert`
- `notifier.py` - `Notifier` dispatches alert results (e.g. system notifications)

### Data Layer (`load_test_bench/data/`)

- `models.py` - `Reading` and `TestSession` dataclasses
- `database.py` - `Database` class wrapping `tests.db` (SQLite); see "Database Commit Overhead" fix below for the batched-commit pattern
- `export.py` - CSV/JSON/Excel export from `_accumulated_readings`

### Test Viewer (`load_test_bench/viewer/`)

Standalone app (`python -m load_test_bench.viewer`, entry point `viewer/__main__.py`) for offline analysis of saved test data — no device connection required.

- `ViewerMainWindow` (`viewer/main_window.py`) - Auto-discovers and categorizes JSON test files from the data dir, auto-reloads on file changes
- `TestListPanel` - Checkbox-based multi-file selection, per-dataset color picking (`ColorButton`), sort/filter by test type
- `PlotControlsPanel` / `PlotPanelContainer` - X-axis selection (Time, Current, Power, Load R, etc.), Y-axis toggles
- Rendering backends, selected independently per test type: `SeabornPlotPanel` (matplotlib+seaborn, publication-quality) and `PlotlyPlotPanel`
- `JsonViewerDialog` / `DataViewerDialog` - Raw JSON / tabular data inspection
- `DebugConsole` - Viewer-side debug log window

### Data Flow

1. `USBHIDDevice._poll_loop()` queries device, parses response into `DeviceStatus`
2. Status callback triggers `MainWindow._on_status_updated()`
3. MainWindow emits `status_updated` signal to all panels
4. Each panel updates its UI from the `DeviceStatus` dataclass

**Data Storage During Logging:**
- Readings are stored in TWO places (NOT in `_current_session.readings`):
  1. **Database** - Background thread writes every reading via `_db_queue`
  2. **`_accumulated_readings`** - Bounded deque (maxlen=172800, ~48 hours at 1Hz)
- JSON export uses `_accumulated_readings`, NOT `_current_session.readings`
- IMPORTANT: Do NOT append to `_current_session.readings` - it's an unbounded list that causes GUI hang

### Graph Display Configuration by Test Type

When loading test data from the History panel, the graph axes should be configured appropriately for each test type:

**Battery Capacity:**
- X-axis: Time
- Y-axis: Voltage (V) enabled by default
- Purpose: Shows voltage discharge curve over time

**Battery Load:**
- X-axis: Current, Power, or Load R (depending on load_type in test_config)
  - Current tests: X = Current (A)
  - Power tests: X = Power (W)
  - Resistance tests: X = Load R (Ω)
- Y-axis: Voltage (V) enabled by default
- Purpose: Shows voltage vs. load characteristic curve

**Future Test Types:**
As new test panels are implemented, add their graph configurations here:
- Monitor: X = Time, Y = Voltage and Y1 = Temp External (`_set_monitor_plot_axes`)
- Battery Charger: TBD
- Charger Load: TBD
- Power Bank Capacity: TBD

Implementation: See `_on_history_json_selected()` and `_load_battery_load_history()` in `main_window.py`

### Test Automation (`load_test_bench/automation/`)

`TestRunner` manages discharge tests with configurable:
- Current setpoint
- Voltage cutoff (stop condition)
- Time limit (hours/minutes)

Profiles saved as JSON in `profiles/` directory.

## Key Files

- `load_test_bench/protocol/device.py` - USB HID communication, packet building, response parsing
- `load_test_bench/protocol/atorch_protocol.py` - `DeviceStatus` dataclass, serial protocol (legacy)
- `load_test_bench/gui/control_panel.py` - Mode switching, parameter sync between GUI and device
- `load_test_bench/gui/main_window.py` - Application lifecycle, device connection handling

## Known Protocol Details

- Temperatures from device are in milli-°C (divide by 1000)
- Energy is in mWh at offset 20 of counters response
- Load on/off flag at byte 48 of counters payload
- Query commands must NOT include extra data bytes (breaks checksum)

## USB HID Sub-Commands

| Sub-Cmd | Description |
|---------|-------------|
| 0x03 | Get live data (mode, value_set, voltage cutoff) |
| 0x05 | Get counters (voltage, current, capacity, temperature) |
| 0x21 | Set current/power/voltage/resistance (mode-dependent) |
| 0x22 | Set voltage cutoff |
| 0x25 | Power on/off (0x01=on, 0x00=off) |
| 0x31 | Set discharge time (hours/minutes) |
| 0x33 | Restore factory defaults |
| 0x34 | Clear accumulated data (mAh, Wh, time) |

## Qt Threading Safety

**Critical**: Device status callbacks run in a background thread. Never access GUI elements or perform database operations directly from callbacks.

Pattern used:
1. Device callback emits a signal: `self.status_updated.emit(status)`
2. Main thread slot handles UI updates: `@Slot(DeviceStatus) def _update_ui_status()`

## Lock Timeout for GUI Operations

**Problem**: When screen turns off or system enters power management, macOS suspends/throttles USB devices. This causes USB I/O to become slow (1-3+ seconds instead of 500ms), and the poll thread holds the device lock during this slow I/O. Any GUI operation that needs the device (turn on/off, change settings) blocks waiting for the lock, making the GUI sluggish.

**Solution**: All device methods called from GUI use a 1-second lock timeout:
```python
GUI_LOCK_TIMEOUT = 1.0  # seconds

def turn_on(self) -> bool:
    return self._send_command(..., lock_timeout=self.GUI_LOCK_TIMEOUT)
```

**Benefits**:
- GUI operations fail gracefully after 1 second instead of blocking indefinitely
- User gets immediate feedback (button press doesn't hang)
- Command-response atomicity maintained (lock still held during USB I/O)
- Poll thread unaffected (uses no timeout, blocks as needed)

**Tradeoff**: GUI operations might fail if device is busy, but this is preferable to a frozen UI.

## Debug Window Optimization

**Problem**: Debug window was updated on every device poll (6 messages/second = 21,600/hour) even when hidden, causing GUI sluggishness over time. Each update performs HTML formatting, DOM updates, line counting, and scrolling on the main thread.

**Solution**: Only update debug window when visible:
```python
def _on_debug_message(self, event_type: str, message: str, data: bytes) -> None:
    # ... file logging ...

    if not self.debug_window.isVisible():
        return  # Skip GUI updates when hidden

    self.debug_window.log(message, event_type)
```

**Impact**: Eliminates 21,600+ GUI operations per hour when debug window is closed, significantly improving long-term responsiveness.

## User Data Locations

All user data stored in the OS-standard data directory (see `load_test_bench/config.py` → `get_data_dir()`, e.g. `~/Library/Application Support/Load Test Bench/` on macOS). On first run, `config.py` auto-migrates any legacy `~/.atorch/` data to this location.
- `sessions/` - Panel state files (`*_session.json`, restored on app restart)
- `presets/` - User-saved presets organized by test type (`battery_presets/`, `test_presets/`, etc.)
- `test_data/` - Auto-saved JSON test results
- `tests.db` - SQLite database for test sessions (permanent storage, accessible via Tools → Database Management)

## Test Automation Panel State Persistence

**IMPORTANT**: All Test Automation panels MUST save and restore their state on app restart.

Each panel should:
1. Save all UI settings to a panel-specific JSON file in `sessions/` (e.g., `sessions/battery_capacity_session.json`)
2. Implement `_save_session()` - saves all form fields to JSON
3. Implement `_load_session()` - restores all form fields from JSON on startup
4. Implement `_connect_save_signals()` - connects all UI widgets to trigger auto-save
5. Use `_loading_settings` flag to prevent recursive saves during load
6. Save whenever any field changes (auto-save pattern)

State to persist includes:
- Test configuration parameters (all spinboxes, combos, checkboxes)
- Battery info fields (name, manufacturer, capacity, etc.)
- Selected presets (both battery and test presets)
- Any other user-configurable settings

Pattern:
```python
self._loading_settings = False
self._session_file = self._atorch_dir / "sessions" / "panel_name_session.json"

def _connect_save_signals(self):
    # Connect all widgets to _on_settings_changed
    self.some_widget.valueChanged.connect(self._on_settings_changed)

def _on_settings_changed(self):
    if not self._loading_settings:
        self._save_session()
```

## Preset Organization

Default battery presets in `resources/battery_capacity/`, shown in Battery Info as a category combo plus a preset combo (`DEFAULT_PRESET_FILES` in `gui/battery_info_widget.py`; user presets form the "My batteries" category):
- `presets_camera.json` - Camera: camera batteries (Canon, Leica, Lumix, Nikon, etc.)
- `presets_cylindrical.json` - Cylindrical: 18650/21700/14500/16340/18350/26650 Li-ion and LiFePO4 cells
- `presets_household.json` - AA/AAA/9V: Eneloop NiMH, Imuto 1.5 V Li-Ion, 9V NiMH
- `presets_pouch.json` - LiPo pouch: sizes by code (e.g. 503450 = 5.0 x 34 x 50 mm), ordered by capacity
- `presets_rc_lipo.json` - RC LiPo: 2S-4S packs, `max_discharge_a` = C rating x capacity
- `presets_coin.json` - Coin: LIR2025/2032/2450
- `presets_lead_acid.json` - Lead acid: 6 V/12 V SLA blocks
- `presets_test.json` - Battery Capacity test presets (CC, CP, CR modes)

Battery Load test presets are in `resources/battery_load/presets_test.json` (current/resistance sweeps, "Quick Health" presets from 0.06 A to 5 A, each with at least 3 current levels for a rated fit, and the pulse presets).

Battery preset fields: `name`, `manufacturer`, `oem_equivalent`, `rated_voltage`, `technology` (Li-Ion, LiPo, LiFePO4, NiMH, NiCd, Lead Acid), `nominal_capacity`, `nominal_energy`, optional `color` (wrap color, also tints the battery icon), `connector` (terminals/connector, e.g. JST-PH 2.0, XT60; free text), `dimensions_mm` (`length`/`width`/`thickness`; cylinders: width = thickness = diameter) `max_discharge_a` (datasheet maximum continuous current; the Battery Info field also accepts a C rating such as "15C" and converts it with the capacity) and `protected` (cell with a protection board: the rating allows 50 mΩ for it and, without `max_discharge_a`, the test current is limited to 3 A).

## Safety Checks at Test Start

Battery Load and Battery Capacity check the test against Battery Info before starting (`gui/cutoff_warning.py`):
- Current: above `max_discharge_a`, or without it above 2C (load sweep) / 1C (capacity test), the test is not started (no override). CR tests use the estimated current V/R.
- Cutoff: below the per-cell minimum for the pack (cell count from rated voltage or the live voltage) only the suggested cutoff or Cancel is offered.
- Battery Load current sweeps: after the first step the resistance of battery + leads is estimated; if the highest step would drop below the cutoff, the test is stopped (`automation/resistance_probe.py`).

The Battery Load summary rates the measured resistance per cell (`automation/resistance_rating.py`); the limits include leads and contacts (the DL24P measures 2-wire) and are raised for cells below 1000 mAh. An unreliable fit (R² < 0.98 or fewer than 3 current levels) gives "Inconclusive", unless every step measured against the open-circuit voltage before the load is above the "possibly bad" limit (`step_resistances`).

The "Est." button next to the capacity gives a conservative capacity of a LiPo pouch cell from its dimensions (`estimate_pouch_capacity_mah` in `automation/plausibility.py`, about 70-85 % of a typical cell), for unreadable labels.

Battery Load "Pulse" load type (`automation/pulse_test.py`): `min` = base current, `max` = pulse current, `num_steps` = number of pulses, `dwell_time` = interval between pulse starts, `pulse_width_ms` = pulse length (switched by `set_current` with a single-shot QTimer, so approximate). The DL24P is read once per second and averages, so the dip during a pulse is not measured; instead, 1.5 s after each pulse the panel checks that the battery still supplies the base current: ~0 V = the battery's protection board switched off, load off = the DL24P's cutoff. Result "Passed"/"Low margin"/"Tripped" in the Rating column, saved as `summary.pulse_result` together with the estimate from every reading (`estimate`, used by the summary instead of the possibly sparse log; `null` = no usable estimate, only files without the field are recomputed from the log). At start every device setting (mode, cutoff, initial value, load on) must be accepted, otherwise the test is not started (all Battery Load load types). Voltage and current are averaged over the same window, so the averaged readings still fit V = V0 - R*I: the summary shows that R and `estimate_pulse_voltage` estimates the voltage during a pulse (lowest base voltage - R * (pulse - base)); within 5 % of the cutoff gives "Low margin". The DL24P's own cutoff reacts to the averaged voltage and misses sub-second dips, so after each pulse the panel also fits R over every status of the test so far (MainWindow forwards each status via `BatteryLoadPanel.update_status()`, independent of the logging interval; the estimate needs at least one reading that shows part of a pulse) and stops the test as "Tripped" (`BELOW_CUTOFF`) when the estimate is below the cutoff; older saved tests that ran through show "Below cutoff". Pulse presets by model class (RC toy car, RC car driven in bursts (1-4 A x6) and with stuck wheels (1.5 s pulses, longer than the averaging, so the dip is measured), 1:18 brushed, 1:18 punch, tiny whoop, RX/servo pack) and "ESP32 WiFi (coarse)" use approximate class values; their `note` field is shown as the preset tooltip. The first pulse waits until the load draws the base current. If MainWindow's load-off detection stops the test first, it calls `record_load_off()`. Safety: pulse settings are fixed at Start (`_pulse_cfg`, Pulse Width locked); a pulse the device does not accept stops the test; a pulse only counts once a reading received after it confirms the battery (`DeviceStatus.received_at`, a `time.monotonic()` stamp taken under the device lock when the COUNTERS reply arrives (`USBHIDDevice._send_and_receive_timed`); a status without a complete COUNTERS reply (missing, too short for the load flag at offset 48, or another sub-command) has `measurement_valid = False` and is ignored by the pulse check and by MainWindow's load-off detection; when that detection stops a Pulse test, `record_load_off()` switches the load off so no pulse current stays on (other devices: set in the device thread by `MainWindow._on_device_status`), so a status queued in the GUI during the pulse does not count) (no reading within 5 s stops the test); if returning to the base current fails, the load is switched off before results are processed and the user is warned if that fails too. Steps of every Battery Load test follow the configuration checked at Start (`_pending_*`), and Load is disabled while a test runs; closing the window during a sweep or pulse test asks, cancels every start countdown (`_cancel_start_delays`), stops the panel timers and switches the load off before disconnecting (the warning depends on the final switch-off attempt). Loading a saved file restores its verdict (`restore_saved_result`), so Save writes it back unchanged; a copy of an older file without a stored estimate keeps the field absent (`pulse_result_for_saving`), so it is rated from its readings exactly like the original.

External temperature cutoff (`automation/temp_cutoff.py`, Settings → Testing → Safety, stored as `ext_temp_cutoff_enabled`/`ext_temp_cutoff_c` with the notification settings): the DL24P only protects its own heatsink and does not act on the external probe, so during any test (also between Battery Charger steps, when logging is paused with the load on) MainWindow switches the load off after 2 consecutive valid readings at or above the limit (default 60 °C, range 50-90 °C); the load-off detection then ends and saves the test (a Pulse test records reason `temperature` via `BatteryLoadPanel.note_temperature_cutoff()`; a Battery Charger test is aborted, so its next step does not switch the load on again). Without a probe the DL24P reports a constant ~47.48 °C, hence the 50 °C minimum (stored values are clamped, `clamp_limit`): Start asks once, before anything is switched on, whether to run without temperature protection when the probe seems disconnected (also over Bluetooth, which has no external temperature; `_confirm_temp_probe`, Cancel stops the start). Software only: works while the app runs and is connected.

Monitor tab (`gui/monitor_panel.py`, `automation/monitor.py`): logs voltage and the external probe temperature with the load off (switched off at Start, Load switch disabled; the DL24P cannot measure an external charger's current). `MonitorWatch` fires `temp_limit` (30-90 °C, default 45 °C, the usual Li-ion charging limit; readings near the no-probe value never count) and `voltage_reached` once each after 2 consecutive readings; each event shows a warning, sends a notification (event `safety`: always sent, not tied to the per-test switches) and runs the event command. Start refuses to run if the load cannot be switched off, and a status with the load on (e.g. switched on at the DL24P) switches it off again with a one-time warning. History shows a saved run in the status labels without changing the settings of the next run; the selected tab is restored by name (`automation_tab_name`). MainWindow's load-off detection skips Monitor runs (`_monitor_running`). Stop, disconnect and quitting save `Monitor_<name>_<timestamp>.json` (`test_panel_type: "monitor"`, summary `events` and `max_temp_c`); History loads it back (Time vs Voltage and Temp External).

Event command (`automation/event_command.py`, Settings → Testing → Safety, `event_command`): runs without a shell on the temperature cutoff of a test (`temp_cutoff`) and on Monitor events, e.g. to switch off a smart plug with the charger. The event is passed in `ATORCH_EVENT`, `ATORCH_TEMP_C`, `ATORCH_LIMIT_C`, `ATORCH_VOLTAGE_V`, `ATORCH_LIMIT_V`; it runs in a worker thread (`MainWindow.event_command_finished` signal) in its own process group with its output in a temporary file (a background child cannot block it), and the group is killed after 60 s; on Windows the command line is passed unsplit; and a failure is shown in the status bar and sent as a notification. The Test button runs it in the background with `ATORCH_EVENT=test`.

Note: the DL24P does not draw current below about 20 mA (a 0.02 A step reads 0 A), so sweep steps should start at 0.03 A.

Battery History (`automation/battery_history.py`, `gui/battery_history_dialog.py`; Tools → Battery History, or the History tab's "Battery History" button for the selected test's battery): groups the saved JSON tests by the Battery Info Serial Number and shows them with a state-of-health and a resistance trend. SoH = capacity / nominal of capacity tests whose last loaded reading is within 3 % above the cutoff, or would be by extrapolating the last two (long logging interval) (`reached_cutoff`; assumes a full charge at the start), below 80 % = worn out. Resistance only from current sweeps the Battery Load summary would rate too (completed, highest current ≥ 90 % of max, ≥ 3 current levels, R² ≥ 0.98), rated with `rate_resistance` like the summary; pulse tests show `PulseResult.label`. Each resistance carries the 95 % interval of its fit (`fit_uncertainty`: 1.96 x standard error of the slope over the loaded readings), shown as error bars, as ± in the table and in a tooltip per point (R², readings, current range); a change since the first sweep is reported only when it exceeds both intervals together and the ~10 mΩ repeatability of reconnecting a battery (`REPEATABILITY_OHM`, seen between repeated sweeps), else "no significant change". The time axis always shows the date (`DateTimeAxis`; pyqtgraph's DateAxisItem shows only times for a short range). Several names under one serial are reported (likely a typo). Files are read in a worker thread and cached by mtime/size (they can be large); malformed files are skipped. Double-clicking a test loads it like the History tab, but not while a test runs (`_test_active`). The History tab button asks for the selected test's battery and refuses a test without a serial; History rows map to files by the filename item's path (`_file_info_at`), since the table can be sorted. The "Discharge curves" tab overlays voltage vs capacity of the battery's capacity tests (not load profiles; the latest `MAX_CURVES`, oldest dark to newest bright, dashed = did not reach the cutoff, legend with date and current); `discharge_curve` reads the loaded readings thinned to `MAX_CURVE_POINTS` in a worker thread (cached by mtime/size, a newer selection wins), and the battery report uses it too.

Battery report (`automation/battery_report.py`, "Report..." in Battery History): one page per battery (serial) with its info (from the latest test's `battery_info`), the verdict (`BatterySummary.text`), charts made with matplotlib (Agg backend: SoH and resistance over time, the latest capacity test's discharge curve; two per row to fit A4) and the list of tests. `build_report` returns HTML referring to images by name; `standalone_html` embeds them as data URIs for an .html file, and `save_pdf` (battery_history_dialog.py) renders the same HTML with QTextDocument (images as resources) to an A4 PDF via QPdfWriter (the path is opened first and the result checked, since QPdfWriter does not report a file it cannot write). The report is built in a worker thread (`_report_built` signal; it reads whole test files) and written on the GUI thread (`report_saved`/`report_failed`). The save dialog's chosen format sets a missing suffix, and an existing file with that suffix is only replaced on a yes. The button is connected through a lambda (clicked passes `checked`), enabled only for a shown battery with tests. Names are HTML-escaped; malformed files give a report without that data.

Cell Matching (`automation/cell_matching.py`, `gui/cell_matching_dialog.py`, Tools → Cell Matching): one cell per Serial Number from the Battery History records, with its latest capacity to the cutoff (SoH) and latest reliable resistance (both at 25 °C when the probe was on). Grades A ≥ 90 % SoH, B ≥ 80 %, C below, ? without a capacity test; a resistance above 1.5x the median of the cells (≥ 3 known) is flagged. `match(cells, size, count)` leaves out untested, ungraded (no nominal capacity), worn-out and high-resistance cells (`left_out_reason`, high resistance flagged against the whole batch), sorts by capacity, picks groups of consecutive cells with the least capacity spread (dynamic programming, so one odd cell can be skipped) and then swaps cells between groups and with unused cells while capacity spread + 0.5 x resistance spread falls (a heuristic; degenerate data costs infinity). A series pack's capacity = its weakest cell; good match = ≤ 3 % capacity and ≤ 15 % resistance spread. Capacities measured at test currents more than 10 % apart are reported as not comparable (`mixed_currents`; `TestRecord.test_current_a`). The user can uncheck cells (kept across a refresh, which clears old packs); files are read in a worker thread (cached like Battery History).

Temperature compensation (`automation/temp_compensation.py`): with the external probe on the battery, capacity and resistance are converted to 25 °C so tests at different room temperatures are comparable. Battery temperature = median of the probe readings while the load draws current (readings near the no-probe value ignored, and exactly 0 °C, the placeholder of Bluetooth and other sources without the probe (`probe_connected`); ≥ 3 needed). Resistance: Arrhenius with B per chemistry (Li-ion 2250 K, R about doubles from 25 to 0 °C); capacity: a loss per °C below 25 °C (Li-ion 0.5 %/°C), no correction above. Only within 0-45 °C; typical models, approximate. Shown in the Battery Capacity summary ("At 25 °C", probe readings fed by MainWindow via `add_battery_temperature`) and the Battery Load summary ("R@25°C", `battery_temp_c` of `update_test_summary`, only for a reliable current sweep like the rating); the ratings still use the measured values. Above 25 °C the capacity is not converted and History does not mark it as converted. Battery History uses the converted values for SoH and the resistance trend.

Resistance Check of the Battery Capacity test (`automation/hppc.py`, HPPC-like; group "Resistance Check" in Test Conditions, saved as `test_config.hppc` and in the session): CC tests only, not over Bluetooth, needs the nominal capacity and a pulse current above the test current (checked like a short test, `MAX_C_RATE_SHORT_TEST`). `HppcRunner` is fed every valid loaded status by MainWindow (`_step_hppc`): every `step_pct` of the nominal capacity discharged (the first right at the start), after 3 readings at the test current, it asks for the pulse current for `pulse_s` seconds and back; R = (V before - V at the end of the pulse) / (I pulse - I before), SoC = 100 % - discharged / nominal (assumes a full start). A pulse whose voltage, predicted with a conservative R (last R plus its last rise, x1.3), would come within 5 % of the cutoff is skipped and the check ends (it would end the test early); the first pulse needs the voltage 10 % above the cutoff. A failed current change (which may still have reached the DL24P) ends the check and sets the test current again (twice), else switches the load off and warns honestly if that fails too; a test ending during a pulse sets the test current back (`_stop_test_logging`). Readings during a pulse do not count in the median voltage. Points go to the panel ("R vs SoC" button under the summary, usable during a test, `gui/hppc_dialog.py`) and are saved as `summary.hppc`; `test_config.hppc` holds the settings the check actually ran with (`_hppc_config_used`, None if it did not run); History restores both. The pulse capacity counts in the test's capacity.

Rate Steps of the Battery Capacity test (`automation/rate_capacity.py`, group "Rate Steps": further currents, comma separated, each lower than the one before, and a rest; CC only, not over Bluetooth; saved as `test_config.rate_steps` = the settings the test ran with, `_rate_config_used`): when the load-off detection sees the DL24P's voltage cutoff end a step (the last loaded readings at the cutoff, `reached_cutoff`; not after the temperature cutoff, an emergency switch-off by the app (`_forced_off`) or a stop on the device), `_rate_step_after_cutoff` records the capacity counter, rests with the load off (`_rate_resting` pauses the load-off detection), then `_start_next_rate_step` sets the next current and switches the load on; a step that cannot start switches the load off and ends the test, and the device's own time limit ends it (compared with the device's runtime, which does not count the rests). Rest readings do not count in the median voltage (the status shows the rest countdown); the "test complete" alert is off until the last step starts; another test or manual logging clears the plan so its steps are not saved with other data. A test ended before the lowest current has no percentages (`percent_of_total` None). The capacity at the end of each step is what the battery delivers at that current (`RatePlan.results`, saved as `summary.rate_steps`, "Rates" button under the summary, `gui/rate_dialog.py`). The resistance check pulses only in the first step (it is dropped at the first cutoff, also during a pulse).

Load profile (`automation/load_profile.py`, Battery Capacity discharge type "Profile", combo index 2, run as CC): a CSV of segments "duration_s, current_a" (comments, a header line; ≥ 1 s per segment, ≤ 1000 segments, the first segment ≥ 0.03 A; examples in `resources/load_profiles/`; segments from a session or a saved test are checked the same way, `validate`) repeated until the cutoff or the time limit, so the runtime and capacity show how long a battery lasts with that device. The highest current is checked at Start like a CC current; not over Bluetooth; rate steps and the resistance check are CC-only and off for a profile. `ProfileRunner` starts with the first reading that draws current and is then driven by every status, 0 A segments included (`MainWindow._step_profile`, about 1 s resolution, so short segments are approximate; the current is re-applied whenever the (loop, segment) changes, also when readings are a whole cycle apart); a current change the DL24P refuses twice switches the load off (`_forced_off`) and ends the test. Saved as `test_config.profile` (file name and segments the test ran with, `_profile_config_used`; `value` = the highest current) and `summary.profile_loops`; the session keeps the path and segments; History and the panel's Load restore them (a test without a profile keeps the user's). Battery History lists profile tests without a state of health (they end at the profile's peaks).

## Database Management

The database management dialog (`Tools → Database Management`) provides:

**Statistics Display:**
- File location (with "Show in Folder" button)
- File size (human-readable format: B/KB/MB/GB)
- Created date/time
- Last modified date/time
- Number of sessions stored
- Total number of readings

**Database Purge:**
- Permanently deletes all sessions and readings from `tests.db`
- Two-step confirmation: dialog + type "DELETE" to confirm
- Exported JSON/CSV files are NOT affected (remain on disk)
- Use case: Clean up test database after long testing periods

**Implementation:** `load_test_bench/gui/database_dialog.py` - DatabaseDialog class

## Collapsible Panel Implementation

The Test Automation panel uses a custom collapse approach:
- Toggle button with arrow (▼/▶) controls visibility
- Only `bottom_tabs` is hidden, header stays visible
- Window height adjusted via `setFixedHeight()` during toggle, then constraints removed
- `automation_content.setFixedHeight(0)` when collapsed prevents layout issues

## PyInstaller Builds

Build script: `build.py` using `run_load_test_bench.py` as entry point (handles frozen imports).

```bash
python build.py  # Creates dist/Load Test Bench.app (macOS) or .exe (Windows)
```

Hidden imports required: PySide6, pyqtgraph, numpy, pandas, serial, hid

## Debugging

When debugging device communication issues:
1. **Always check `debug.log`** in the project root - it contains timestamped SEND/RECV/INFO/ERROR events
2. Run the app with Debug Log checkbox enabled (on by default)
3. Look for:
   - `RECV` entries to confirm data is being received
   - `PARSE` entries to see decoded packet contents
   - `ERROR` entries for communication failures
4. Use `tail -f debug.log` to monitor in real-time

## Protocol Differences: USB HID vs Bluetooth

**USB HID** (primary, working):
- Host must poll device - device does NOT push data
- Uses custom HID protocol with `55 05` header
- Polling every 500ms for counters (0x05) and live data (0x03)

**Bluetooth** (`BLEDevice`, limited - the firmware offers no more):
- Two modules: `DL24_BLE` (BLE, service FFE0, char FFE1 notify+write) and `DL24_SPP` (classic SPP, PIN 1234). Both carry the same generic Atorch meter protocol as the official "E-test" phone app; the app only uses BLE.
- Device pushes a 36-byte DC report `FF 55 01 02 ...` every second (BLE: split over 2 notifications), parsed by `AtorchProtocol.parse_dc_report()`: V /10 (0.1 V resolution!), I mA, capacity x10 mAh, energy x10 Wh, temperature, hours only. No set value, cutoff, mode or load state.
- Commands (`MeterCommand`): `FF 55 11 02 <cmd> 00 <3-byte value> <sum(bytes 2..8) ^ 0x44>` - 0x01/0x02/0x03 reset Wh/Ah/time, 0x21 backlight, 0x22 price, 0x31-0x34 buttons Setup/OK/+/-.
- No set-current/cutoff/mode/on-off command. Load on/off = short press of OK/Start (0x32, toggles). Load state is inferred: current > 5 mA = on, voltage without current = off, no voltage = unknown (last state kept, no toggle when unknown). A toggle is verified after 3 s; all decisions run on the BLE event-loop thread. Long press cannot be emulated (each command = short press).
- The backlight command 0x21 is ignored by the DL24P (verified), so no device setting is changeable over BLE.
- On unexpected link loss `BLEDevice` reconnects every 5 s and reports via `set_connection_callback()`; MainWindow warns (status bar, notification, dialog during a test). Until reconnected only the device's own cutoff protects the battery.
- R Load over BLE = V/I computed by `BLEDevice`; R Battery, external temperature and fan are not available (shown as n/a, greyed out in plot). Saved test config records `connection: bluetooth` and the measured average current instead of the hidden setpoint (`MainWindow._ble_test_config`).
- Voltage cutoff is enforced in software by `BLEDevice.set_voltage_cutoff()`: load is switched off after 2 consecutive reports below the cutoff (may trigger up to ~0.1 V early due to resolution; only works while the app is connected). `set_discharge_time()` is likewise a software time limit counted from load-on.
- GUI in BLE mode (`gui/ble_mode.py`, `set_ble_mode()` on each test panel, driven by `ControlPanel.connection_type_changed`): mode/setpoint widgets are hidden, cutoff and time limit are labelled "SW ...". Sweep tests (Battery Load, Charger Load, Battery Charger Output) need setpoint control: their tabs are disabled in BLE mode (`MainWindow._on_connection_type_changed`), and their Start is additionally blocked.
- HID `55 05` queries get no answer over BLE or SPP. The vendor PC software is HID-only.
- Only one BLE connection at a time: the phone app must be disconnected.
- **Recommendation**: USB HID for tests; Bluetooth for basic monitoring and load on/off.

## External Resources

- **DL24 Protocol Documentation**: https://www.improwis.com/projects/sw_dl24/
  - Covers both PX100 (legacy) and Atorch protocols
  - Packet structures, checksum calculation, command codes
  - Hardware architecture details (HC32F030E8PA MCU, RN8209C power measurement)

## GUI Freezing Issues - Session Notes (2026-02-09)

### Problem
The GUI was freezing after ~1-1.5 hours of continuous test running. User reported freezes at 30min, 1h26m, and 1h30m intervals.

### Root Causes Identified

1. **Signal Queue Overflow**: Device status updates were emitted at 2 Hz (0.5s intervals), but if `_update_ui_status()` occasionally took longer than 0.5s, Qt signals would queue up faster than they were processed. Over hours, this queue could grow to thousands of pending signals.

2. **Database Commit Overhead**: `database.add_reading()` was calling `commit()` after every single INSERT. At 1 Hz logging, that's 5400+ commits over 1.5 hours. SQLite commits involve fsync which is expensive.

3. **Periodic Auto-save (removed)**: Was writing full JSON files every 30 seconds, which blocked the main thread.

### Fixes Implemented

1. **Signal Queue Prevention** (`main_window.py`):
   ```python
   self._processing_status = False  # Flag in __init__

   def _on_device_status(self, status):
       if self._processing_status:
           return  # Skip if still processing previous update
       self.status_updated.emit(status)

   def _update_ui_status(self, status):
       self._processing_status = True
       try:
           self._do_update_ui_status(status)
       finally:
           self._processing_status = False
   ```

2. **Database Commit Batching** (`database.py`, `main_window.py`):
   - `add_reading()` now has `commit=False` default parameter
   - Added `database.commit()` method
   - Main window commits every 10 seconds via `_last_db_commit_time` tracking
   - Explicit `database.commit()` called when session ends

3. **Reduced Polling Rate** (`device.py`):
   - Changed `USBHIDDevice.POLL_INTERVAL` from 0.5s to 1.0s
   - Now matches serial device rate, reduces main thread pressure

4. **Removed Periodic Auto-save**:
   - JSON auto-save during acquisition was removed
   - Data only saved when test completes (load turns off) or user clicks Save

5. **Stopped Appending to `_current_session.readings`** (unbounded list):
   - This was an unbounded Python list that grew indefinitely, causing memory pressure
   - All data is preserved in two places:
     - Database: Background thread writes every reading (permanent storage)
     - `_accumulated_readings`: Bounded deque with maxlen=172800 (48 hours at 1Hz)
   - JSON export uses `_accumulated_readings`, NOT `_current_session.readings`
   - `TestSession.readings` is now left empty during logging (only used for count display)

### Key Code Locations

- `main_window.py:95` - `_processing_status` flag initialization
- `main_window.py:988-992` - Signal queue prevention in `_on_device_status`
- `main_window.py:1014-1022` - `_update_ui_status` wrapper with try/finally
- `main_window.py:1039-1044` - Periodic database commit logic
- `database.py:149-185` - Modified `add_reading()` with optional commit
- `device.py:591` - `POLL_INTERVAL = 1.0`

### Testing Status

User is currently running a long-duration test to verify fixes. Previous freezes occurred at:
- ~30 minutes
- ~1 hour 26 minutes
- ~1 hour 30 minutes

If freezing persists, investigate:
1. Debug file logging (`_on_debug_message`) - writes to file on every device message if enabled
2. Plot panel memory usage - pyqtgraph with 3600+ points (added downsampling/clipping optimizations)
3. `_accumulated_readings` is bounded (maxlen=172800) so should not be an issue

### Reference
Forum post on PySide threading issues: https://forum.pythonguis.com/t/struggling-with-pyside-i-want-help-with-ui-freezing-issue/1951

Key insight: Use QThreadPool with QRunnable for heavy operations, or implement rate limiting to prevent signal queue buildup.

## Test Coverage

118 tests total across 6 test files:
- `test_protocol.py` (38) - Atorch protocol encoding/decoding
- `test_database.py` (13) - SQLite operations and models
- `test_profiles.py` (12) - Test profile serialization
- `test_alerts.py` (30) - Alert conditions (voltage, temp, capacity, etc.)
- `test_export.py` (19) - CSV and JSON export
- `test_px100_protocol.py` (31) - PX100 protocol commands/parsing

Run with: `pytest -v`
