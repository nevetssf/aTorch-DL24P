"""Tests for predicting the voltage at the highest current of a sweep."""

from load_test_bench.automation.resistance_probe import predict_sweep_voltage


def test_5a_on_high_resistance_setup_is_stopped():
    # Measured 18650 setup: ~350 mOhm, OCV 3.93 V, 3.86 V at 0.2 A
    p = predict_sweep_voltage(3.93, 3.86, 0.2, 5.0, 3.2)
    assert not p.reaches_max
    assert abs(p.resistance_ohm - 0.35) < 1e-6
    assert abs(p.voltage_at_max_v - 2.18) < 0.01
    assert abs(p.max_current_a - 1.94) < 0.01


def test_1a_on_same_setup_is_fine():
    assert predict_sweep_voltage(3.93, 3.86, 0.2, 1.0, 3.2).reaches_max


def test_unusable_probe():
    assert predict_sweep_voltage(3.93, 3.93, 0.2, 1.0, 3.2) is None  # no drop
    assert predict_sweep_voltage(3.93, 3.90, 0.0, 1.0, 3.2) is None  # no current (DL24P below ~20 mA)


def test_small_drop_is_not_trusted():
    # 0.04 A first step: a few mV drop, too little to stop a test on
    assert predict_sweep_voltage(4.000, 3.996, 0.04, 5.0, 3.0) is None


def test_non_finite_probe():
    assert predict_sweep_voltage(float("nan"), 3.86, 0.2, 5.0, 3.2) is None
