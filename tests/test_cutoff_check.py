"""Tests for the voltage cutoff sanity check."""

from load_test_bench.automation.cutoff_check import check_cutoff


def test_single_cell_ok():
    assert check_cutoff(3.2, "Li-Ion", 3.7, 3.9) is None
    assert check_cutoff(2.5, "Li-Ion", 3.6) is None


def test_per_cell_cutoff_on_2s_pack_from_rated_voltage():
    warning = check_cutoff(3.2, "Li-Ion", 7.4)
    assert warning.cells == 2
    assert warning.suggested_v == 6.4


def test_2s_pack_detected_from_measured_voltage():
    # Battery Info left at 1S, but 7.8 V can only be (at least) 2S Li-Ion
    warning = check_cutoff(3.2, "Li-Ion", 3.7, 7.8)
    assert warning.cells == 2
    assert warning.suggested_v == 6.4
    assert "measured" in warning.message


def test_cutoff_below_cell_minimum_uses_recommended():
    warning = check_cutoff(2.0, "Li-Ion", 3.7, 3.9)
    assert warning.cells == 1
    assert warning.suggested_v == 3.0


def test_3s_lipo_and_correct_cutoff():
    assert check_cutoff(3.3, "LiPo", 11.1).suggested_v == 9.9
    assert check_cutoff(9.6, "LiPo", 11.1, 12.3) is None


def test_nimh_pack():
    assert check_cutoff(1.0, "NiMH", 4.8).suggested_v == 4.0
    assert check_cutoff(4.0, "NiMH", 4.8, 5.4) is None


def test_unknown_technology():
    assert check_cutoff(0.1, "Unknown", 12.0) is None


def test_regulated_1v5_li_ion_is_not_checked():
    # Imuto AA 1.5V: Li-Ion with built-in converter, cutoff about 1.0 V is fine
    assert check_cutoff(1.0, "Li-Ion", 1.5, 1.5) is None


def test_freshly_charged_nimh_counts_as_one_cell():
    assert check_cutoff(1.0, "NiMH", 1.2, 1.52) is None


def test_charged_lead_acid_counts_six_cells():
    assert check_cutoff(10.8, "Lead Acid", 12.0, 13.4) is None


def test_series_cells():
    from load_test_bench.automation.cutoff_check import series_cells
    assert series_cells("LiPo", 11.1) == 3
    assert series_cells("Li-Ion", 3.7) == 1
    assert series_cells("Li-Ion", 3.7, 7.9) == 2  # info left at 1S, measured 2S
    assert series_cells("Li-Ion", 1.5) == 0  # regulated 1.5 V cell


def test_mistyped_rated_voltage_does_not_disable_checks():
    # Li-Ion with Rated Voltage 1.2 V left from an Eneloop preset, but 8.2 V measured (2S)
    warning = check_cutoff(3.0, "Li-Ion", 1.2, 8.2)
    assert warning is not None and warning.cells == 2
    from load_test_bench.automation.cutoff_check import series_cells
    assert series_cells("Li-Ion", 1.2, 8.2) == 2
    # A real 1.5 V regulated cell still counts as regulated
    assert check_cutoff(1.0, "Li-Ion", 1.5, 1.5) is None


def test_invalid_metadata_does_not_crash_or_pass():
    nan = float("nan")
    # NaN rated voltage: treated as unknown (1 cell), the low cutoff is still flagged
    assert check_cutoff(1.0, "Li-Ion", nan) is not None
    assert check_cutoff(3.0, "Li-Ion", 3.7, nan) is None
    assert check_cutoff(nan, "Li-Ion", 3.7) is not None  # invalid cutoff is not safe
