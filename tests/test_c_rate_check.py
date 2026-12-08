"""Tests for the test current vs. battery check."""

from load_test_bench.automation.c_rate_check import check_c_rate, estimated_cr_current


def test_within_limit():
    assert check_c_rate(1.0, 2500, 2.0) is None
    assert check_c_rate(0.2, 100, 2.0) is None  # exactly 2C


def test_above_limit():
    warning = check_c_rate(0.5, 100, 2.0)
    assert warning.limit_a == 0.2
    assert "5.0C" in warning.message


def test_discharge_limit():
    assert check_c_rate(1.0, 500, 1.0).limit_a == 0.5


def test_unknown_capacity_does_not_silently_pass():
    for capacity in (0, None):
        warning = check_c_rate(0.5, capacity, 1.0)
        assert warning is not None and "cannot be checked" in warning.message
    # A known max discharge current is enough
    assert check_c_rate(0.5, None, 1.0, max_discharge_a=2.0) is None


def test_max_discharge_overrides_c_rate():
    # Samsung 25R: 2500 mAh, 20 A continuous -> 3 A capacity test is fine
    assert check_c_rate(3.0, 2500, 1.0, max_discharge_a=20.0) is None
    warning = check_c_rate(25.0, 2500, 1.0, max_discharge_a=20.0)
    assert warning.limit_a == 20.0
    assert "maximum discharge current" in warning.message


def test_cr_current_estimate():
    assert abs(estimated_cr_current(1.0, 4.0) - 4.0) < 1e-9
    assert estimated_cr_current(1.0, None) is None
    assert estimated_cr_current(0, 4.0) is None


def test_fake_capacity_does_not_raise_limit():
    from load_test_bench.automation.plausibility import capacity_for_limits
    info = {"name": "18650", "nominal_capacity_mah": 9900, "technology": "Li-Ion", "rated_voltage": 3.7}
    # 5 A would be about 0.5C of the stated 9900 mAh, but more than 1C of the plausible ~3800 mAh
    assert check_c_rate(5.0, 9900, 1.0) is None
    assert check_c_rate(5.0, capacity_for_limits(info), 1.0) is not None


def test_suspected_fake_uses_reduced_capacity():
    from load_test_bench.automation.plausibility import capacity_for_limits
    info = {"name": "18650", "nominal_capacity_mah": 9900, "technology": "Li-Ion", "rated_voltage": 3.7}
    assert 1200 < capacity_for_limits(info) < 1350  # a third of the ~3800 mAh maximum
    real = {"name": "INR18650-30Q", "nominal_capacity_mah": 3000, "technology": "Li-Ion", "rated_voltage": 3.6}
    assert capacity_for_limits(real) == 3000


def test_non_finite_values_do_not_pass():
    inf, nan = float("inf"), float("nan")
    assert check_c_rate(5.0, inf, 1.0) is not None  # capacity inf -> treated as unknown
    assert check_c_rate(5.0, nan, 1.0) is not None
    assert check_c_rate(nan, 2500, 1.0) is not None
    assert check_c_rate(5.0, 2500, 1.0, max_discharge_a=inf) is not None
    assert estimated_cr_current(nan, 4.0) is None


def test_implausible_max_discharge_is_ignored():
    # 20 A left over from a 25R preset on a 110 mAh pouch cell: 182C, not believable
    warning = check_c_rate(5.0, 110, 2.0, max_discharge_a=20.0)
    assert warning is not None and warning.limit_a == 0.22
    assert "not plausible" in warning.message
    # A real high-drain cell keeps its rating
    assert check_c_rate(10.0, 2500, 1.0, max_discharge_a=20.0) is None
