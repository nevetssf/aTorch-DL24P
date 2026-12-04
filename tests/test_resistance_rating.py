"""Tests for battery internal resistance rating."""

from load_test_bench.automation.resistance_rating import (
    BAD, OK, UNKNOWN, WARNING, rate_resistance, step_resistances,
)


def test_single_li_ion_levels():
    assert rate_resistance(0.080, 0.999, "Li-Ion", 3.7, 4.0).level == OK
    assert rate_resistance(0.200, 0.999, "Li-Ion", 3.7, 4.0).level == WARNING
    assert rate_resistance(0.342, 0.995, "Li-Ion", 3.7, 3.94).level == BAD


def test_series_pack_rated_per_cell():
    # 2S pack: 0.4 ohm total = 200 mOhm per cell
    rating = rate_resistance(0.400, 0.999, "Li-Ion", 7.2, 8.0)
    assert rating.level == WARNING
    assert "2S" in rating.details


def test_voltage_mismatch_with_rated_voltage():
    # Single cell (3.94 V) tested with rated voltage of a 2S pack left in the form
    rating = rate_resistance(0.342, 0.995, "Li-Ion", 7.2, 3.94)
    assert rating.level == WARNING
    assert rating.label == "Check info"


def test_poor_or_missing_fit_is_inconclusive():
    # Unreliable fit: no health verdict, whatever the resistance
    for r in (0.05, 0.2, 0.5):
        rating = rate_resistance(r, 0.10, "Li-Ion", 3.7, 4.0)
        assert rating.level == UNKNOWN and rating.label == "Inconclusive"
    assert rate_resistance(0.05, None, "Li-Ion", 3.7, 4.0).label == "Inconclusive"


def test_unknown_inputs():
    assert rate_resistance(None, None, "Li-Ion", 3.7).level == UNKNOWN
    assert rate_resistance(-0.01, 0.9, "Li-Ion", 3.7).level == UNKNOWN
    assert rate_resistance(0.05, 0.99, "Unknown", 12.0).level == UNKNOWN


def test_small_cell_limits_scaled_by_capacity():
    # 100 mAh pouch: limits x10 -> OK < 1500 mOhm
    rating = rate_resistance(0.600, 0.999, "LiPo", 3.7, 4.0, nominal_capacity_mah=100)
    assert rating.level == OK
    assert "raised for 100 mAh" in rating.details
    # Large cells are not scaled
    assert rate_resistance(0.342, 0.995, "Li-Ion", 3.7, 3.94, nominal_capacity_mah=2500).level == BAD


def test_capacity_advice_for_aged_cells():
    bad = rate_resistance(0.357, 0.993, "Li-Ion", 3.7, 3.93, nominal_capacity_mah=2200)
    assert "0.44 A" in bad.details and "Battery Capacity" in bad.details
    assert "Battery Capacity" in rate_resistance(0.2, 0.999, "Li-Ion", 3.7, 4.0).details
    assert "Battery Capacity" not in rate_resistance(0.08, 0.999, "Li-Ion", 3.7, 4.0).details


def test_regulated_cell_and_charged_nimh():
    assert rate_resistance(0.3, 0.99, "Li-Ion", 1.5, 1.5).level == UNKNOWN
    assert rate_resistance(0.05, 0.999, "NiMH", 1.2, 1.52, nominal_capacity_mah=2000).level == OK


def test_lead_acid_has_no_rating():
    # Too low to judge with the 2-wire setup: always n/a
    for r in (0.03, 0.12, 0.4):
        assert rate_resistance(r, 0.999, "Lead Acid", 12.0, 12.8, nominal_capacity_mah=7000).level == UNKNOWN

def test_non_finite_inputs():
    nan = float("nan")
    assert rate_resistance(nan, 0.99, "Li-Ion", 3.7).level == UNKNOWN
    assert rate_resistance(0.05, nan, "Li-Ion", 3.7, 4.0).label == "Inconclusive"
    assert rate_resistance(0.05, 1.5, "Li-Ion", 3.7, 4.0).label == "Inconclusive"  # R² > 1 is invalid


def test_too_few_current_levels_is_inconclusive():
    from load_test_bench.automation.resistance_rating import current_levels
    # Two levels (plus a single ramp sample): R² would be 1, but that proves nothing
    assert current_levels([0.2, 0.2, 0.2, 0.35, 0.5, 0.5, 0.5]) == 2
    assert rate_resistance(0.05, 1.0, "Li-Ion", 3.7, 4.0, levels=2).label == "Inconclusive"
    assert rate_resistance(0.05, 0.999, "Li-Ion", 3.7, 4.0, levels=5).level == OK


def test_protected_cell_allowance():
    # 180 mOhm: Warning without protection, OK with the 50 mOhm board allowance
    assert rate_resistance(0.18, 0.999, "Li-Ion", 3.7, 4.0).level == WARNING
    rating = rate_resistance(0.18, 0.999, "Li-Ion", 3.7, 4.0, protected=True)
    assert rating.level == OK and "protection board" in rating.details


# Worn 90 mAh pouch cell (test of 2026-12-01 19:14): rest, then 0.03 / 0.045 / 0.06 A steps
# with the voltage still falling within each step
WORN_POUCH = (
    [(0.0, 3.816), (0.0, 3.815), (0.0, 3.814)]
    + [(0.033, 3.701), (0.029, 3.699), (0.029, 3.693), (0.029, 3.686), (0.029, 3.683)]
    + [(0.034, 3.674), (0.044, 3.628), (0.044, 3.616), (0.044, 3.605), (0.044, 3.594)]
    + [(0.05, 3.585), (0.059, 3.536), (0.059, 3.524), (0.059, 3.513), (0.059, 3.500)]
)


def test_step_resistances_against_open_circuit_voltage():
    steps = step_resistances(WORN_POUCH)
    assert [round(c, 2) for c, _ in steps] == [0.03, 0.04, 0.06]
    assert all(4.0 < r < 5.5 for _, r in steps)
    # No rest reading before the load: no open-circuit voltage, no steps
    assert step_resistances(WORN_POUCH[3:]) == []
    # Rest readings after the load are not the open-circuit voltage
    assert step_resistances(WORN_POUCH[3:] + [(0.0, 3.9)]) == []
    assert step_resistances([(None, 3.8), (float("nan"), 3.8)]) == []


def test_unclean_fit_with_every_step_above_limit_is_possibly_bad():
    steps = step_resistances(WORN_POUCH)
    rating = rate_resistance(5.84, 0.971, "LiPo", 3.7, 3.816, nominal_capacity_mah=90,
                             levels=3, protected=True, steps=steps)
    assert rating.level == BAD and rating.label == "Possibly bad"
    assert "R² 0.971" in rating.details and "every step" in rating.details
    # Too few levels, but both steps far above the limit: still possibly bad
    rating = rate_resistance(4.47, 0.88, "LiPo", 3.7, 4.05, nominal_capacity_mah=90,
                             levels=2, protected=True, steps=steps[:2])
    assert rating.label == "Possibly bad" and "current level" in rating.details


def test_unclean_fit_with_a_step_below_limit_stays_inconclusive():
    # One step below the limit: the steps disagree, no verdict
    steps = [(0.03, 3.0), (0.045, 4.0), (0.06, 4.5)]
    rating = rate_resistance(5.0, 0.95, "LiPo", 3.7, 3.8, nominal_capacity_mah=90,
                             levels=3, protected=True, steps=steps)
    assert rating.label == "Inconclusive"
    # A single step is not enough
    assert rate_resistance(5.0, 0.95, "LiPo", 3.7, 3.8, nominal_capacity_mah=90, levels=3,
                           steps=[(0.06, 9.0)]).label == "Inconclusive"
    # Good fit: steps do not change the rating
    assert rate_resistance(0.08, 0.999, "Li-Ion", 3.7, 4.0, levels=4,
                           steps=[(0.5, 9.0), (1.0, 9.0)]).level == OK
