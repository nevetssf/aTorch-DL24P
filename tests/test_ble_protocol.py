"""Tests for the Bluetooth (BLE/SPP) Atorch meter protocol of the DL24P."""

from load_test_bench.protocol.atorch_protocol import AtorchProtocol, MeterCommand
from load_test_bench.protocol.ble_device import BLEDevice

# Real report captured from DL24_BLE: 3.7 V, 0.499 A, 0.80 Ah, 28 degC, 1 h, backlight 60
REPORT = bytes.fromhex(
    "ff550102000025 0001f3 000050 00000000 000064 00000000 001c 0001 0000 3c 00000000 23".replace(" ", "")
)


def test_parse_dc_report():
    s = AtorchProtocol.parse_dc_report(REPORT)
    assert s is not None
    assert s.voltage_v == 3.7
    assert s.current_a == 0.499
    assert s.capacity_mah == 800
    assert s.energy_wh == 0
    assert s.mosfet_temp_c == 28
    assert s.hours == 1
    assert s.load_on is True
    assert abs(s.power_w - 3.7 * 0.499) < 1e-9


def test_parse_dc_report_rejects_other_packets():
    assert AtorchProtocol.parse_dc_report(REPORT[:20]) is None
    assert AtorchProtocol.parse_dc_report(b"\x00" + REPORT[1:]) is None
    # AC meter report (device type 1)
    assert AtorchProtocol.parse_dc_report(REPORT[:3] + b"\x01" + REPORT[4:]) is None


def test_meter_command_frames_match_official_app():
    # Frames captured from the E-test app with a BLE sniffer
    assert AtorchProtocol.build_command(MeterCommand.BUTTON_SETUP).hex() == "ff551102310000000000"
    assert AtorchProtocol.build_command(MeterCommand.BUTTON_OK).hex() == "ff551102320000000001"
    assert AtorchProtocol.build_command(MeterCommand.BUTTON_PLUS).hex() == "ff551102330000000002"
    assert AtorchProtocol.build_command(MeterCommand.BUTTON_MINUS).hex() == "ff551102340000000003"
    assert AtorchProtocol.build_command(MeterCommand.RESET_CAPACITY).hex() == "ff551102020000000051"


def test_ble_report_reassembly_from_split_packets():
    dev = BLEDevice()
    got = []
    dev.set_status_callback(got.append)
    dev._on_notify(None, bytearray(REPORT[:20]))
    assert got == []
    dev._on_notify(None, bytearray(REPORT[20:]))
    assert len(got) == 1 and got[0].capacity_mah == 800


def test_ble_unsupported_setters_return_false():
    dev = BLEDevice()
    assert dev.set_current(1.0) is False
    assert dev.set_mode(0, 1.0) is False


class _FakeClient:
    def __init__(self):
        self.writes = []

    async def write_gatt_char(self, uuid, data, response=False):
        self.writes.append(bytes(data))


class _FakeLoop:
    def create_task(self, coro):
        import asyncio
        asyncio.run(coro)


def _report(voltage_dv: int, current_ma: int) -> bytes:
    b = bytearray(REPORT)
    b[4:7] = voltage_dv.to_bytes(3, "big")
    b[7:10] = current_ma.to_bytes(3, "big")
    return bytes(b)


def test_ble_software_cutoff_turns_load_off():
    dev = BLEDevice()
    dev._client, dev._loop = _FakeClient(), _FakeLoop()
    got = []
    dev.set_status_callback(got.append)
    assert dev.set_voltage_cutoff(3.9) is True

    dev._on_notify(None, bytearray(_report(39, 500)))   # 3.9 V: at cutoff, keep going
    dev._on_notify(None, bytearray(_report(38, 500)))   # 1st reading below
    assert dev._client.writes == []
    dev._on_notify(None, bytearray(_report(38, 500)))   # 2nd reading below -> OK press
    assert dev._client.writes == [AtorchProtocol.build_command(MeterCommand.BUTTON_OK)]
    assert got[-1].load_on is False and got[-1].voltage_cutoff == 3.9

    # Further low readings while the toggle settles must not press OK again
    dev._on_notify(None, bytearray(_report(38, 500)))
    dev._on_notify(None, bytearray(_report(38, 0)))
    assert len(dev._client.writes) == 1


def test_ble_software_cutoff_disabled():
    dev = BLEDevice()
    dev._client, dev._loop = _FakeClient(), _FakeLoop()
    dev.set_voltage_cutoff(0)
    for _ in range(3):
        dev._on_notify(None, bytearray(_report(30, 500)))
    assert dev._client.writes == []


def test_ble_software_time_limit(monkeypatch):
    import load_test_bench.protocol.ble_device as bd
    now = [1000.0]
    monkeypatch.setattr(bd.time, "monotonic", lambda: now[0])
    dev = BLEDevice()
    dev._client, dev._loop = _FakeClient(), _FakeLoop()
    assert dev.set_discharge_time(0, 1) is True

    dev._on_notify(None, bytearray(_report(39, 500)))   # load on: timer starts
    now[0] += 59
    dev._on_notify(None, bytearray(_report(39, 500)))
    assert dev._client.writes == []
    now[0] += 2
    dev._on_notify(None, bytearray(_report(39, 500)))   # 61 s -> OK press
    assert dev._client.writes == [AtorchProtocol.build_command(MeterCommand.BUTTON_OK)]


def test_ble_load_resistance_is_v_over_i():
    dev = BLEDevice()
    got = []
    dev.set_status_callback(got.append)
    dev._on_notify(None, bytearray(_report(37, 500)))
    assert abs(got[-1].load_r_ohm - 3.7 / 0.5) < 1e-9
    dev._on_notify(None, bytearray(_report(37, 0)))
    assert got[-1].load_r_ohm is None


def test_ble_load_state_kept_when_source_removed():
    """Load ON, then no voltage and no current: state stays ON, turn_off still toggles."""
    import asyncio
    dev = BLEDevice()
    dev._client, dev._loop = _FakeClient(), _FakeLoop()
    got = []
    dev.set_status_callback(got.append)
    dev._on_notify(None, bytearray(_report(37, 500)))   # current flows -> ON
    dev._on_notify(None, bytearray(_report(0, 0)))      # source removed -> unknown, keep ON
    assert got[-1].load_on is True
    assert asyncio.run(dev._async_set_load(False)) is True
    assert dev._client.writes == [AtorchProtocol.build_command(MeterCommand.BUTTON_OK)]


def test_ble_load_off_detected_when_voltage_without_current():
    import asyncio
    dev = BLEDevice()
    dev._client, dev._loop = _FakeClient(), _FakeLoop()
    dev._on_notify(None, bytearray(_report(39, 0)))     # voltage, no current -> OFF
    assert asyncio.run(dev._async_set_load(False)) is True
    assert dev._client.writes == []                     # already off: no toggle
    assert asyncio.run(dev._async_set_load(True)) is True
    assert len(dev._client.writes) == 1


def test_ble_no_toggle_when_state_unknown():
    import asyncio
    dev = BLEDevice()
    dev._client, dev._loop = _FakeClient(), _FakeLoop()
    dev._on_notify(None, bytearray(_report(0, 0)))      # nothing connected, no history
    assert asyncio.run(dev._async_set_load(True)) is False
    assert dev._client.writes == []


def test_ble_toggle_not_confirmed_reports_error(monkeypatch):
    import asyncio
    import load_test_bench.protocol.ble_device as bd
    now = [1000.0]
    monkeypatch.setattr(bd.time, "monotonic", lambda: now[0])
    dev = BLEDevice()
    dev._client, dev._loop = _FakeClient(), _FakeLoop()
    errors = []
    dev.set_error_callback(errors.append)
    dev._on_notify(None, bytearray(_report(39, 0)))     # OFF
    asyncio.run(dev._async_set_load(True))              # OK pressed, e.g. while in a menu
    now[0] += 5
    dev._on_notify(None, bytearray(_report(39, 0)))     # still no current after settle time
    assert errors and "did not switch" in errors[0]


def test_ble_unexpected_disconnect_reports_and_reconnects():
    class _CollectLoop:
        def __init__(self):
            self.tasks = []

        def create_task(self, coro):
            self.tasks.append(coro)
            coro.close()
            return type("T", (), {"done": lambda self: False})()

    dev = BLEDevice()
    dev._loop = _CollectLoop()
    dev._address = "00:00:00:EB:35:6D"
    links, errors = [], []
    dev.set_connection_callback(links.append)
    dev.set_error_callback(errors.append)
    dev._on_disconnected(None)
    assert links == [False] and errors
    assert len(dev._loop.tasks) == 1                    # reconnect loop scheduled
    dev._address = None                                 # user disconnect: ignored
    dev._on_disconnected(None)
    assert links == [False]


def test_ble_time_limit_retries_when_switch_off_fails(monkeypatch):
    """A failed auto-off must not restart the time limit from zero."""
    import load_test_bench.protocol.ble_device as bd
    now = [1000.0]
    monkeypatch.setattr(bd.time, "monotonic", lambda: now[0])
    dev = BLEDevice()
    dev._client, dev._loop = _FakeClient(), _FakeLoop()
    dev.set_error_callback(lambda m: None)
    dev.set_discharge_time(0, 1)
    dev._on_notify(None, bytearray(_report(39, 500)))   # timer starts
    now[0] += 61
    dev._on_notify(None, bytearray(_report(39, 500)))   # limit -> OK press
    assert len(dev._client.writes) == 1
    now[0] += 4                                          # settle time over, still drawing current
    dev._on_notify(None, bytearray(_report(39, 500)))   # toggle failed -> retry at once
    assert len(dev._client.writes) == 2


def test_ble_connect_cleans_up_after_link_loss(monkeypatch):
    """connect() while a lost link is still reconnecting must tear the old loop down."""
    dev = BLEDevice()
    dev._loop = object()                                 # old loop still around, not connected
    called = []
    monkeypatch.setattr(dev, "disconnect", lambda: (called.append(1), setattr(dev, "_loop", None)))
    monkeypatch.setattr(bd_module(), "BLE_AVAILABLE", True)
    monkeypatch.setattr(dev, "_run_coro", lambda coro, timeout=None: coro.close())
    dev.connect("00:00:00:EB:35:6D")
    assert called == [1]
    dev._stop_loop()


def bd_module():
    import load_test_bench.protocol.ble_device as bd
    return bd


def test_ble_failed_notify_setup_disconnects_client(monkeypatch):
    import asyncio
    bd = bd_module()
    events = []

    class FakeClient:
        def __init__(self, *a, **k):
            pass

        async def connect(self):
            events.append("connect")

        async def start_notify(self, *a):
            raise RuntimeError("GATT busy")

        async def disconnect(self):
            events.append("disconnect")

    class FakeScanner:
        @staticmethod
        async def find_device_by_address(address, timeout=None):
            return object()

    monkeypatch.setattr(bd, "BleakClient", FakeClient)
    monkeypatch.setattr(bd, "BleakScanner", FakeScanner)
    dev = BLEDevice()
    try:
        asyncio.run(dev._async_connect("00:00:00:EB:35:6D"))
    except RuntimeError:
        pass
    assert events == ["connect", "disconnect"]
    assert dev._client is None
