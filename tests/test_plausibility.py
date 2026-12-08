"""Tests for the capacity vs. size sanity check."""

from load_test_bench.automation.plausibility import (
    capacity_for_limits, capacity_warning, max_plausible_capacity_mah,
)


def cell(name, capacity, technology="Li-Ion", voltage=3.6, dims=None):
    return {"name": name, "nominal_capacity_mah": capacity, "technology": technology,
            "rated_voltage": voltage, "dimensions_mm": dims}


def test_fake_18650():
    info = cell("18650", 6000)
    assert 3700 < max_plausible_capacity_mah(info) < 4100
    assert "not possible" in capacity_warning(info)
    assert capacity_for_limits(info) < 4100


def test_real_cells_pass():
    assert capacity_warning(cell("INR18650-35E", 3500)) is None
    assert capacity_warning(cell("INR21700-50E", 5000)) is None
    assert capacity_warning(cell("32700 LiFePO4", 6000, "LiFePO4", 3.2)) is None
    assert capacity_warning(cell("Eneloop AA Pro", 2550, "NiMH", 1.2)) is None
    assert capacity_warning(cell("LP503450", 1000, "LiPo", 3.7, {"length": 50, "width": 34, "thickness": 5})) is None
    assert capacity_warning(cell("SLA", 7000, "Lead Acid", 12.0, {"length": 151, "width": 65, "thickness": 94})) is None


def test_fake_aa_and_unknown_size():
    assert capacity_warning(cell("NiMH AA", 4800, "NiMH", 1.2)) is not None
    assert capacity_warning(cell("Canon LP-E6", 9000, "Li-Ion", 7.2)) is None  # size unknown
    assert capacity_for_limits(cell("Canon LP-E6", 9000, "Li-Ion", 7.2)) == 9000


def test_packs_are_not_checked_by_cell_size():
    # 2S2P pack of 18650 cells: the size code is one cell, not the pack
    assert capacity_warning(cell("2S2P 18650 pack", 6000, "Li-Ion", 7.4)) is None
    assert capacity_warning(cell("4x AA NiMH", 2000, "NiMH", 4.8)) is None
    assert capacity_warning(cell("18650", 6000, "Li-Ion", 7.4)) is None  # 2S by voltage
    assert capacity_warning(cell("2P 18650", 6000, "Li-Ion", 3.7)) is None  # parallel


def test_square_prismatic_is_a_box():
    from load_test_bench.automation.plausibility import battery_volume_l
    prismatic = cell("LiFePO4 prismatic", 20000, "LiFePO4", 3.2, {"length": 70, "width": 40, "thickness": 40})
    assert abs(battery_volume_l(prismatic) - 0.112) < 1e-6
    cylinder = cell("INR18650-30Q", 3000, "Li-Ion", 3.6, {"length": 65, "width": 18, "thickness": 18})
    assert battery_volume_l(cylinder) < 0.0166


def test_only_known_cell_codes_are_sizes():
    # "12500" is not a cell size: no size, no fake-capacity warning
    assert capacity_warning(cell("Power 12500", 3000, "Li-Ion", 3.7)) is None
    assert capacity_warning(cell("UltraFire 18650", 9900, "Li-Ion", 3.7)) is not None


def test_cell_model_suffix_is_not_a_pack():
    # Samsung INR21700-50S: "50S" is the model, not 50 cells in series
    assert capacity_warning(cell("INR21700-50S", 9900, "Li-Ion", 3.6)) is not None
    assert capacity_warning(cell("2S 18650", 6000, "Li-Ion", 3.7)) is None  # real pack marker


def test_pouch_capacity_estimate_is_conservative():
    from load_test_bench.automation.plausibility import estimate_pouch_capacity_mah
    # Typical capacities of known sizes: the estimate stays below them (about 70-85 %)
    for (t, w, l), typical in (((5.0, 34, 50), 1000), ((4.0, 12, 30), 100), ((10.0, 34, 50), 2000),
                               ((5.0, 20, 30), 250), ((3.0, 9, 10), 20)):
        estimate = estimate_pouch_capacity_mah(l, w, t)
        assert 0.6 * typical < estimate < typical, (t, w, l, estimate)
    assert estimate_pouch_capacity_mah(0, 34, 50) is None
