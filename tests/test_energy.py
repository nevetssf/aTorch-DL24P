"""Energy finer than the whole mWh the DL24P sends over USB HID."""

import struct

import pytest

from load_test_bench.protocol.energy import EnergyIntegrator


def test_energy_follows_the_capacity_counter():
    energy = EnergyIntegrator()
    assert energy.update(4.0, 0.0, 0) == 0.0
    # 0.1 mAh at 4.0 V = 0.4 mWh, while the device still says 0 mWh
    assert energy.update(4.0, 0.1, 0) == pytest.approx(0.4)
    # Trapezoid over a falling voltage: 0.2 mAh at (4.0 + 3.8) / 2 V
    assert energy.update(3.8, 0.3, 1) == pytest.approx(0.4 + 0.2 * 3.9)


def test_energy_stays_within_one_mwh_of_the_device():
    energy = EnergyIntegrator()
    energy.update(4.0, 0.0, 0)
    assert energy.update(4.0, 10.0, 30) == 31.0  # 40 mWh computed: the device counter wins
    assert energy.update(4.0, 10.0, 30) == 31.0  # No charge, no energy


def test_counter_reset_starts_again():
    energy = EnergyIntegrator()
    energy.update(4.0, 5.0, 20)  # Connected mid-test: starts from the device's value
    assert energy.update(4.0, 5.1, 20) == pytest.approx(20.4)
    assert energy.update(4.1, 0.0, 0) == 0.0  # Counters cleared
    assert energy.update(4.1, 0.1, 0) == pytest.approx(0.41)


def test_usb_hid_counters_report_the_finer_energy():
    from load_test_bench.protocol.device import USBHIDDevice
    device = USBHIDDevice()

    def payload(mv, ma, mwh, uah):
        data = bytearray(58)
        struct.pack_into("<H", data, 4, mv)
        struct.pack_into("<H", data, 8, ma)
        struct.pack_into("<I", data, 20, mwh)
        struct.pack_into("<I", data, 24, uah)
        data[48] = 1
        return bytes(data)

    assert device._parse_counters(payload(3700, 500, 0, 0))["energy_wh"] == 0.0
    assert device._parse_counters(payload(3700, 500, 0, 100))["energy_wh"] == pytest.approx(0.00037)
