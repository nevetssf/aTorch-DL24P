"""Tests for guessing the battery shape shown in Battery Info."""

from load_test_bench.gui.battery_icon import AA, CYLINDER, PACK, POUCH, battery_shape


def test_shape_from_category():
    assert battery_shape({}, "Camera") == PACK
    assert battery_shape({}, "LiPo pouch") == POUCH
    assert battery_shape({"technology": "Lead Acid"}, "Lead acid") == "sla"
    assert battery_shape({"name": "NiMH 9V 8.4V (Generic)", "technology": "NiMH"}, "AA/AAA/9V") == "9v"


def test_shape_from_info():
    assert battery_shape({"name": "INR18650-30Q", "technology": "Li-Ion"}) == CYLINDER
    assert battery_shape({"name": "x", "technology": "LiPo"}) == POUCH
    assert battery_shape({"name": "Eneloop", "technology": "NiMH"}) == AA
    # Equal width and thickness alone is not a cylinder (square prismatic cells exist)
    assert battery_shape({"name": "x", "technology": "Li-Ion",
                          "dimensions_mm": {"length": 70, "width": 40, "thickness": 40}}) == PACK
    assert battery_shape({"name": "DMW-BLF19", "technology": "Li-Ion"}) == PACK


def test_coin_shape():
    from load_test_bench.gui.battery_icon import COIN
    assert battery_shape({}, "Coin") == COIN
    assert battery_shape({"name": "LIR2032", "technology": "Li-Ion"}) == COIN
