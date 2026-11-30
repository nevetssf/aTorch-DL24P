"""Bluetooth LE communication with the DL24P (DL24_BLE module).

The DL24P exposes a BLE UART (service FFE0, characteristic FFE1) that speaks the
generic Atorch meter protocol, the same one the official "E-test" phone app uses:

- The device pushes a 36-byte report ``FF 55 01 02 ...`` once per second as
  notifications on FFE1 (possibly split into two BLE packets).
- Commands are written to FFE1: ``FF 55 11 02 <cmd> 00 <3-byte value BE> <checksum>``.

Limitations compared to USB HID (the firmware simply does not provide more):
- Low resolution: voltage 0.1 V, capacity 10 mAh, energy 10 Wh.
- No set value, cutoff, mode, load state or time limit in the report.
- No direct load on/off or set-current command. Load on/off is done by emulating
  a short press of the OK/Start button, which toggles the load. The load state is
  inferred from the measured current (current flowing = on; voltage present but
  no current = off; no voltage = unknown, last known state kept). A toggle is
  checked against the measurement after ``TOGGLE_SETTLE_TIME``.
- All load-state decisions run on the BLE event loop thread, so GUI requests and
  the automatic cutoff/time-limit switch-off cannot race each other.
- The device's own voltage cutoff cannot be set, so ``set_voltage_cutoff()`` is
  implemented in software: the load is switched off when the reported voltage is
  below the cutoff for ``CUTOFF_CONFIRM_READINGS`` consecutive reports. With the
  0.1 V report resolution it may trigger up to ~0.1 V early.
- Likewise ``set_discharge_time()`` is a software time limit, counted from the
  moment the load was switched on.
- Both only work while the app stays connected. If the link drops, the device
  reconnects automatically and reports the loss/recovery via the connection
  callback; until then the device's own cutoff is the only protection.
- The backlight command (0x21) used by the phone app is ignored by the DL24P.
"""

from __future__ import annotations

import asyncio
import threading
import time
from typing import Callable, Optional

from .atorch_protocol import AtorchProtocol, DeviceStatus, MeterCommand
from .device import DeviceError

try:
    from bleak import BleakClient, BleakScanner
    BLE_AVAILABLE = True
except ImportError:  # pragma: no cover - depends on environment
    BLE_AVAILABLE = False


class BLEDevice:
    """BLE handler for the DL24P with the same public API as ``USBHIDDevice``."""

    CHAR_UUID = "0000ffe1-0000-1000-8000-00805f9b34fb"
    NAME_PREFIX = "DL24"
    SCAN_TIMEOUT = 5.0
    CONNECT_TIMEOUT = 20.0
    # After toggling the load, ignore the inferred state for this long so a
    # second on/off request does not toggle it back before the current settles.
    TOGGLE_SETTLE_TIME = 3.0
    # Current above this means the load is drawing current (inferred "on")
    LOAD_ON_THRESHOLD_A = 0.005
    # Consecutive reports below the software cutoff before switching the load off
    CUTOFF_CONFIRM_READINGS = 2
    # With no current flowing, a voltage above this means the load is off
    SOURCE_PRESENT_V = 0.5
    RECONNECT_INTERVAL = 5.0
    # Timeout for commands called from the GUI thread (like USBHIDDevice.GUI_LOCK_TIMEOUT)
    GUI_TIMEOUT = 1.0

    def __init__(self):
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None
        self._client: Optional["BleakClient"] = None
        self._address: Optional[str] = None
        self._last_status: Optional[DeviceStatus] = None
        self._rx_buffer = bytearray()
        self._status_callback: Optional[Callable[[DeviceStatus], None]] = None
        self._error_callback: Optional[Callable[[str], None]] = None
        self._debug_callback: Optional[Callable[[str, str, bytes], None]] = None
        self._connection_callback: Optional[Callable[[bool], None]] = None
        self._warned_unsupported: set[str] = set()
        self._reconnect_task: Optional[asyncio.Task] = None
        self._connecting_client: Optional["BleakClient"] = None
        self._reset_session_state()

    def _reset_session_state(self) -> None:
        """Forget load state and software limits (new connection)."""
        self._believed_on: Optional[bool] = None   # best knowledge of the load state
        self._pending_on: Optional[bool] = None    # requested by a toggle, not yet confirmed
        self._pending_since = 0.0
        self._cutoff_v: Optional[float] = None
        self._below_cutoff_count = 0
        self._time_limit_s: Optional[int] = None
        self._load_on_since: Optional[float] = None

    # ------------------------------------------------------------------ basics

    @classmethod
    def is_available(cls) -> bool:
        return BLE_AVAILABLE

    @property
    def is_connected(self) -> bool:
        return self._client is not None and self._client.is_connected

    @property
    def port(self) -> Optional[str]:
        return self._address

    @property
    def last_status(self) -> Optional[DeviceStatus]:
        return self._last_status

    def set_status_callback(self, callback: Callable[[DeviceStatus], None]) -> None:
        self._status_callback = callback

    def set_error_callback(self, callback: Callable[[str], None]) -> None:
        self._error_callback = callback

    def set_debug_callback(self, callback: Callable[[str, str, bytes], None]) -> None:
        self._debug_callback = callback

    def set_connection_callback(self, callback: Callable[[bool], None]) -> None:
        """Called with False when the link drops unexpectedly and True when it is back."""
        self._connection_callback = callback

    def _notify_connection(self, connected: bool) -> None:
        if self._connection_callback:
            try:
                self._connection_callback(connected)
            except Exception:
                pass

    def _debug(self, event_type: str, message: str, data: bytes = b"") -> None:
        if self._debug_callback:
            try:
                self._debug_callback(event_type, message, data)
            except Exception:
                pass

    def _handle_error(self, message: str) -> None:
        if self._error_callback:
            try:
                self._error_callback(message)
            except Exception:
                pass

    # --------------------------------------------------------------- discovery

    @classmethod
    def list_devices(cls, timeout: Optional[float] = None) -> list[dict]:
        """Scan for DL24 BLE devices. Blocks for ``timeout`` seconds."""
        if not BLE_AVAILABLE:
            return []

        async def scan():
            found = await BleakScanner.discover(timeout=timeout or cls.SCAN_TIMEOUT)
            return [
                {"address": d.address, "name": d.name or ""}
                for d in found
                if (d.name or "").upper().startswith(cls.NAME_PREFIX)
            ]

        try:
            return asyncio.run(scan())
        except Exception:
            return []

    # -------------------------------------------------------------- connection

    def _run_coro(self, coro, timeout: Optional[float] = None):
        """Run a coroutine on the BLE event loop thread and wait for the result."""
        if self._loop is None:
            raise DeviceError("BLE event loop not running")
        future = asyncio.run_coroutine_threadsafe(coro, self._loop)
        try:
            return future.result(timeout)
        except TimeoutError:
            future.cancel()
            raise

    def connect(self, address: Optional[str] = None) -> bool:
        if not BLE_AVAILABLE:
            raise DeviceError("Bluetooth LE support not available. Install bleak: pip install bleak")

        if self._loop is not None:
            # Also covers a lost link that is still reconnecting in the background
            self.disconnect()
        self._reset_session_state()

        if not address:
            devices = self.list_devices()
            if not devices:
                raise DeviceError("No DL24 BLE device found. Is the phone app disconnected?")
            address = devices[0]["address"]

        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._loop.run_forever, daemon=True)
        self._thread.start()

        try:
            self._debug("INFO", f"Connecting to BLE device {address}")
            self._run_coro(self._async_connect(address), timeout=self.CONNECT_TIMEOUT + 15)
        except Exception as e:
            reason = str(e) or type(e).__name__
            if isinstance(e, TimeoutError):
                reason = "timed out (device busy, connected elsewhere, or out of range)"
            self._debug("ERROR", f"BLE connect failed: {reason}")
            # Do not leave a half-open link in the OS Bluetooth stack
            try:
                self._run_coro(self._abort_connecting_client(), timeout=5)
            except Exception:
                pass
            self._stop_loop()
            raise DeviceError(f"Failed to connect to {address}: {reason}")

        self._address = address
        self._debug("INFO", "BLE connected, waiting for reports (1 Hz)")
        return True

    async def _async_connect(self, address: str) -> None:
        device = await BleakScanner.find_device_by_address(address, timeout=self.CONNECT_TIMEOUT)
        # Not advertising: either in use by another central (phone app) or still
        # connected in the OS Bluetooth stack (e.g. after a crash). Try the address
        # directly, which succeeds in the latter case.
        client = BleakClient(device or address, disconnected_callback=self._on_disconnected,
                             timeout=self.CONNECT_TIMEOUT)
        self._connecting_client = client
        try:
            await client.connect()
        except Exception as e:
            self._connecting_client = None
            if device is None:
                raise DeviceError(
                    f"Device {address} not found. Only one BLE connection is possible; "
                    "disconnect the phone app first."
                ) from e
            raise
        try:
            await client.start_notify(self.CHAR_UUID, self._on_notify)
        except Exception:
            await self._abort_connecting_client()
            raise
        self._connecting_client = None
        self._client = client

    async def _abort_connecting_client(self) -> None:
        """Disconnect a client whose connection setup did not complete."""
        client, self._connecting_client = self._connecting_client, None
        if client is not None:
            try:
                await client.disconnect()
            except Exception:
                pass

    def _on_disconnected(self, _client) -> None:
        """Unexpected link loss (bleak callback, runs on the event loop thread)."""
        if self._address is None:
            return  # disconnect() was called
        self._debug("ERROR", "BLE device disconnected, trying to reconnect")
        self._handle_error("Bluetooth connection lost - reconnecting; the load may still be ON")
        self._notify_connection(False)
        if self._reconnect_task is None or self._reconnect_task.done():
            self._reconnect_task = self._loop.create_task(self._reconnect_loop())

    async def _reconnect_loop(self) -> None:
        while self._address is not None:
            await asyncio.sleep(self.RECONNECT_INTERVAL)
            if self._address is None:
                return
            try:
                await self._async_connect(self._address)
            except Exception as e:
                self._debug("WARN", f"Reconnect failed: {str(e) or type(e).__name__}")
                continue
            self._rx_buffer.clear()
            self._debug("INFO", "BLE reconnected")
            self._notify_connection(True)
            return

    def disconnect(self) -> None:
        address, self._address = self._address, None  # suppress lost-connection handling
        if self._reconnect_task is not None and self._loop is not None:
            self._loop.call_soon_threadsafe(self._reconnect_task.cancel)
            self._reconnect_task = None
        if self._client is not None and self._loop is not None:
            try:
                self._run_coro(self._client.disconnect(), timeout=5)
            except Exception:
                pass
        self._client = None
        self._stop_loop()
        self._last_status = None
        self._rx_buffer.clear()
        if address:
            self._debug("INFO", f"Disconnected from {address}")

    @staticmethod
    async def _cancel_pending_tasks() -> None:
        tasks = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def _stop_loop(self) -> None:
        if self._loop is not None:
            # Let bleak's background tasks finish cleanly before the loop is closed
            try:
                self._run_coro(self._cancel_pending_tasks(), timeout=2)
            except Exception:
                pass
            self._loop.call_soon_threadsafe(self._loop.stop)
            if self._thread:
                self._thread.join(timeout=2)
            self._loop.close()
        self._loop = None
        self._thread = None

    # ---------------------------------------------------------------- receive

    def _on_notify(self, _char, data: bytearray) -> None:
        """Reassemble 36-byte reports that may arrive split over BLE packets."""
        self._debug("RECV", f"BLE notify ({len(data)} bytes)", bytes(data))
        if data[:2] == AtorchProtocol.HEADER:
            self._rx_buffer = bytearray(data)
        elif self._rx_buffer:
            self._rx_buffer += data
        else:
            return

        if len(self._rx_buffer) < AtorchProtocol.STATUS_LENGTH:
            return

        frame = bytes(self._rx_buffer[:AtorchProtocol.STATUS_LENGTH])
        self._rx_buffer.clear()
        status = AtorchProtocol.parse_dc_report(frame)
        if status is None:
            self._debug("WARN", "Unrecognised report", frame)
            return

        status.load_on = self._update_load_state(status)
        # Not reported over Bluetooth; derive it from V/I (0.1 V voltage resolution)
        if status.current_a > self.LOAD_ON_THRESHOLD_A:
            status.load_r_ohm = status.voltage_v / status.current_a
        status.voltage_cutoff = self._cutoff_v
        if self._time_limit_s is not None:
            status.time_limit_hours = self._time_limit_s // 3600
            status.time_limit_minutes = (self._time_limit_s % 3600) // 60
        self._check_cutoff(status)
        self._check_time_limit(status)
        self._last_status = status
        self._debug("PARSE", f"Status: {status.voltage_v:.1f}V {status.current_a:.3f}A "
                             f"{status.capacity_mah:.0f}mAh T={status.mosfet_temp_c}C "
                             f"Load={'ON' if status.load_on else 'OFF'} (inferred)")
        if self._status_callback:
            try:
                self._status_callback(status)
            except Exception:
                pass

    def _check_cutoff(self, status: DeviceStatus) -> None:
        """Software voltage cutoff. Runs on the BLE event loop thread."""
        if self._cutoff_v is None or not status.load_on or self._pending_on is not None:
            self._below_cutoff_count = 0
            return
        if status.voltage_v >= self._cutoff_v:
            self._below_cutoff_count = 0
            return
        self._below_cutoff_count += 1
        if self._below_cutoff_count < self.CUTOFF_CONFIRM_READINGS:
            return
        self._below_cutoff_count = 0
        self._auto_off(status, f"Software cutoff: {status.voltage_v:.1f}V < {self._cutoff_v:.2f}V")

    def _check_time_limit(self, status: DeviceStatus) -> None:
        """Software time limit. Runs on the BLE event loop thread."""
        if self._pending_on is not None:
            return  # wait until a toggle is confirmed (keeps the start time if it failed)
        if not status.load_on:
            self._load_on_since = None
            return
        now = time.monotonic()
        if self._load_on_since is None:
            self._load_on_since = now
            return
        if self._time_limit_s is None:
            return
        if now - self._load_on_since >= self._time_limit_s:
            self._auto_off(status, f"Software time limit reached ({self._time_limit_s} s)")

    def _auto_off(self, status: DeviceStatus, reason: str) -> None:
        """Switch the load off from the BLE event loop thread (non-blocking)."""
        self._debug("INFO", f"{reason}, turning load off")
        self._mark_toggle(False)
        # Already on the event loop thread: schedule the write, do not block on it
        self._loop.create_task(self._send_ok("auto off"))
        status.load_on = False

    def _measured_load_state(self, status: DeviceStatus) -> Optional[bool]:
        """Load state from the measurement, or None if it cannot be told."""
        if status.current_a > self.LOAD_ON_THRESHOLD_A:
            return True
        if status.voltage_v >= self.SOURCE_PRESENT_V:
            return False  # source present but no current: the load is off
        return None  # no source connected: cannot tell

    def _update_load_state(self, status: DeviceStatus) -> bool:
        """Update the believed load state from a report (event loop thread)."""
        measured = self._measured_load_state(status)
        if self._pending_on is not None:
            if time.monotonic() - self._pending_since < self.TOGGLE_SETTLE_TIME:
                return self._pending_on
            if measured is not None and measured != self._pending_on:
                self._debug("ERROR", "Load did not switch as requested (device in a menu?)")
                self._handle_error("Load did not switch as requested - is the device in a menu?")
            self._believed_on = measured if measured is not None else self._pending_on
            self._pending_on = None
        elif measured is not None:
            self._believed_on = measured
        return bool(self._believed_on)

    def _current_load_state(self) -> Optional[bool]:
        return self._pending_on if self._pending_on is not None else self._believed_on

    def _mark_toggle(self, on: bool) -> None:
        self._pending_on = on
        self._pending_since = time.monotonic()
        self._below_cutoff_count = 0

    async def _send_ok(self, note: str = "") -> None:
        frame = AtorchProtocol.build_command(MeterCommand.BUTTON_OK)
        self._debug("SEND", f"BLE cmd 0x{MeterCommand.BUTTON_OK:02x}{f' ({note})' if note else ''}",
                    frame)
        await self._client.write_gatt_char(self.CHAR_UUID, frame, response=False)

    async def _async_set_load(self, on: bool) -> bool:
        """Decide and toggle on the event loop thread (serialised with reports)."""
        state = self._current_load_state()
        if state == on:
            return True
        if state is None:
            self._debug("WARN", "Load state unknown (no voltage at the input); not toggling")
            return False
        self._mark_toggle(on)
        await self._send_ok("load " + ("on" if on else "off"))
        return True

    # ---------------------------------------------------------------- commands

    def _write(self, command: int, value: int = 0) -> bool:
        if not self.is_connected:
            return False
        frame = AtorchProtocol.build_command(command, value)
        self._debug("SEND", f"BLE cmd 0x{command:02x}", frame)
        try:
            self._run_coro(self._client.write_gatt_char(self.CHAR_UUID, frame, response=False),
                           timeout=self.GUI_TIMEOUT)
            return True
        except Exception as e:
            self._debug("ERROR", f"BLE write failed: {e}")
            return False

    def send_command(self, command: bytes) -> bool:
        """Send a raw, already framed command."""
        if not self.is_connected:
            return False
        try:
            self._run_coro(self._client.write_gatt_char(self.CHAR_UUID, command, response=False),
                           timeout=self.GUI_TIMEOUT)
            return True
        except Exception:
            return False

    def _set_load(self, on: bool) -> bool:
        if not self.is_connected:
            return False
        try:
            return self._run_coro(self._async_set_load(on), timeout=self.GUI_TIMEOUT)
        except Exception as e:
            self._debug("ERROR", f"BLE load {'on' if on else 'off'} failed: {e}")
            return False

    def turn_on(self) -> bool:
        """Turn the load on (emulates the OK/Start button, which toggles)."""
        return self._set_load(True)

    def turn_off(self) -> bool:
        """Turn the load off (emulates the OK/Start button, which toggles)."""
        return self._set_load(False)

    def press_button(self, button: str) -> bool:
        """Emulate a short press of a front-panel button: setup, ok, plus, minus."""
        cmd = {
            "setup": MeterCommand.BUTTON_SETUP,
            "ok": MeterCommand.BUTTON_OK,
            "plus": MeterCommand.BUTTON_PLUS,
            "minus": MeterCommand.BUTTON_MINUS,
        }[button]
        return self._write(cmd)

    def reset_counters(self) -> bool:
        """Clear energy, capacity and time counters."""
        ok = self._write(MeterCommand.RESET_ENERGY)
        ok = self._write(MeterCommand.RESET_CAPACITY) and ok
        ok = self._write(MeterCommand.RESET_TIME) and ok
        return ok

    def set_standby_timeout(self, seconds: int) -> bool:
        # The phone app sends MeterCommand.SET_BACKLIGHT, but the DL24P ignores it
        # (verified: the backlight byte in the report does not change).
        return self._unsupported("set_standby_timeout")

    def _unsupported(self, name: str) -> bool:
        if name not in self._warned_unsupported:
            self._warned_unsupported.add(name)
            self._debug("WARN", f"{name} is not supported over Bluetooth; set it on the device")
        return False

    def set_current(self, current_a: float) -> bool:
        return self._unsupported("set_current")

    def set_power(self, power_w: float) -> bool:
        return self._unsupported("set_power")

    def set_voltage(self, voltage_v: float) -> bool:
        return self._unsupported("set_voltage")

    def set_resistance(self, resistance_ohm: float) -> bool:
        return self._unsupported("set_resistance")

    def set_mode(self, mode: int, value: float = None) -> bool:
        return self._unsupported("set_mode")

    def set_voltage_cutoff(self, voltage: float) -> bool:
        """Set the software voltage cutoff (0 disables it)."""
        self._cutoff_v = float(voltage) if voltage and voltage > 0 else None
        self._below_cutoff_count = 0
        self._debug("INFO", f"Software voltage cutoff set to "
                            f"{'off' if self._cutoff_v is None else f'{self._cutoff_v:.2f} V'}")
        return True

    def set_discharge_time(self, hours: int = 0, minutes: int = 0) -> bool:
        """Set the software time limit, counted from load-on (0h 0m disables it)."""
        seconds = int(hours) * 3600 + int(minutes) * 60
        self._time_limit_s = seconds if seconds > 0 else None
        self._debug("INFO", f"Software time limit set to "
                            f"{'off' if self._time_limit_s is None else f'{hours}h {minutes}m'}")
        return True

    def set_timer(self, seconds: int) -> bool:
        return self._unsupported("set_timer")

    def set_brightness(self, level: int) -> bool:
        return self._unsupported("set_brightness")

    def set_standby_brightness(self, level: int) -> bool:
        return self._unsupported("set_standby_brightness")

    def restore_defaults(self) -> bool:
        return self._unsupported("restore_defaults")

    def reset_communication_state(self) -> bool:
        return self.is_connected
