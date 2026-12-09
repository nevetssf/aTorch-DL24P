"""Energy with a finer resolution than the DL24P sends.

Over USB HID the DL24P reports energy in whole mWh, but its capacity counter in µAh. The
device integrates the charge continuously, so energy = sum of voltage x charge step over its
capacity counter loses nothing between polls (unlike V x I x time). The result is kept within
1 mWh of the device's own counter, so it can never drift away from it.
"""

from typing import Optional


class EnergyIntegrator:
    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self._capacity_mah: Optional[float] = None
        self._voltage_v: Optional[float] = None
        self._energy_mwh = 0.0

    def update(self, voltage_v: float, capacity_mah: float, device_mwh: float) -> float:
        """Energy in mWh for a new reading of the device's counters."""
        if self._capacity_mah is None or capacity_mah < self._capacity_mah:
            # First reading, or the counters were reset: start from the device's value
            self._energy_mwh = float(device_mwh)
        else:
            step = capacity_mah - self._capacity_mah
            # Trapezoid: the charge flowed while the voltage moved between the two readings
            voltage = voltage_v if self._voltage_v is None else (voltage_v + self._voltage_v) / 2
            self._energy_mwh += voltage * step
        # The device counter is exact to its 1 mWh resolution (rounding or truncation)
        self._energy_mwh = min(max(self._energy_mwh, device_mwh - 1.0, 0.0), device_mwh + 1.0)
        self._capacity_mah = capacity_mah
        self._voltage_v = voltage_v
        return round(self._energy_mwh, 3)  # µWh: enough, keeps saved files short
