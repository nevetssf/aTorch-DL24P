"""Grading tested cells and matching them into packs."""

import json
import os
from datetime import datetime

import pytest

from load_test_bench.automation import battery_history
from load_test_bench.automation.cell_matching import Cell, cells_from_records, flag_high_resistance, match


def cell(serial, capacity, resistance=None, nominal=2500):
    return Cell(serial, "18650", capacity, None if capacity is None else 100 * capacity / nominal, resistance)


def test_grades():
    assert cell("a", 2400).grade == "A" and cell("b", 2100).grade == "B"
    assert cell("c", 1900).grade == "C" and cell("d", None).grade == "?"


def test_latest_values_per_serial():
    def rec(day, capacity=None, soh=None, resistance=None):
        return battery_history.TestRecord("x", datetime(2026, 1, day), "battery_capacity", "B1", "n", 2500,
                          capacity, soh, resistance)
    cells = cells_from_records({"B1": [rec(1, 2400, 96), rec(2, resistance=0.05), rec(3, 2300, 92)]})
    assert (cells[0].capacity_mah, cells[0].resistance_mohm) == (2300, pytest.approx(50))


def test_high_resistance_is_flagged_and_left_out():
    cells = [cell("a", 2400, 40), cell("b", 2400, 42), cell("c", 2390, 41), cell("d", 2395, 90)]
    flag_high_resistance(cells)
    assert [c.high_resistance for c in cells] == [False, False, False, True]
    groups = match(cells, 2)
    assert len(groups) == 1 and "d" not in [c.serial for c in groups[0].cells]


def test_matching_minimizes_the_spread():
    cells = [cell("a", 2410, 40), cell("b", 2300, 45), cell("c", 2400, 41), cell("d", 2290, 44),
             cell("e", 1800, 50),  # Worn out: left out
             cell("f", None)]  # No capacity test: left out
    groups = match(cells, 2)
    assert [[c.serial for c in g.cells] for g in groups] == [["a", "c"], ["b", "d"]]
    assert groups[0].capacity_spread_pct == pytest.approx(0.415, abs=0.01) and groups[0].good_match
    assert groups[1].capacity_mah == 2290  # The weakest cell
    assert len(match(cells, 2, count=1)) == 1  # The single tightest pair
    assert match(cells, 5) == []


def test_a_left_out_cell_can_give_tighter_groups():
    # 5 cells for 2 packs of 2: the odd one out is the one that spreads them most
    cells = [cell("a", 2400), cell("b", 2398), cell("c", 2300), cell("d", 2200), cell("e", 2199)]
    groups = match(cells, 2)
    assert sorted(sorted(c.serial for c in g.cells) for g in groups) == [["a", "b"], ["d", "e"]]


os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
QtCore = pytest.importorskip("PySide6.QtCore")
QtCore.QStandardPaths.setTestModeEnabled(True)


def test_dialog(tmp_path):
    import time
    from PySide6.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([])
    for serial, capacity in (("B1", 2400), ("B2", 2390), ("B3", 2000)):
        data = {"test_panel_type": "battery_capacity", "test_config": {"voltage_cutoff": 3.0},
                "battery_info": {"serial_number": serial, "nominal_capacity_mah": 2500},
                "summary": {"start_time": "2026-01-10T10:00:00", "final_capacity_mah": capacity},
                "readings": [{"voltage_v": 3.01, "current_a": 0.5}]}
        (tmp_path / f"{serial}.json").write_text(json.dumps(data))
    from load_test_bench.gui.cell_matching_dialog import CellMatchingDialog
    dialog = CellMatchingDialog(tmp_path)
    deadline = time.monotonic() + 5
    while dialog.loading and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.01)
    assert dialog.cells_table.rowCount() == 3
    dialog.run_match()
    assert dialog.groups_table.rowCount() == 1 and dialog.groups_table.item(0, 0).text() == "B1, B2"
    from PySide6.QtCore import Qt
    dialog.cells_table.item(1, 0).setCheckState(Qt.Unchecked)  # B2 left out by the user
    dialog.run_match()
    assert dialog.groups_table.rowCount() == 1 and "B3" in dialog.groups_table.item(0, 0).text()


def test_resistance_can_pair_cells_that_are_not_next_to_each_other():
    cells = [cell("a", 2400, 40), cell("b", 2399, 80), cell("c", 2398, 40), cell("d", 2397, 80)]
    groups = match(cells, 2)
    assert sorted(sorted(c.serial for c in g.cells) for g in groups) == [["a", "c"], ["b", "d"]]
    assert all(g.resistance_spread_pct == 0 for g in groups)


def test_unknown_health_is_left_out():
    from load_test_bench.automation.cell_matching import left_out_reason
    unknown = Cell("u", "x", 1500, None)  # Capacity without a nominal capacity
    assert left_out_reason(unknown) == "no nominal capacity (health unknown)"
    assert match([unknown, cell("a", 2400), cell("b", 2400)], 2)[0].cells[0].serial in ("a", "b")


def test_degenerate_resistance_is_not_a_perfect_match():
    from load_test_bench.automation.cell_matching import _cost
    assert _cost([cell("a", 2400, 0), cell("b", 2400, 0)]) == float("inf")


def test_mixed_test_currents_are_reported():
    from load_test_bench.automation.cell_matching import mixed_currents
    a, b = cell("a", 2400), cell("b", 2300)
    a.test_current_a, b.test_current_a = 0.5, 2.0
    assert mixed_currents([a, b])
    b.test_current_a = 0.52
    assert not mixed_currents([a, b])


def test_dialog_keeps_choices_and_batch_flags(tmp_path):
    import time
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([])
    from load_test_bench.gui.cell_matching_dialog import CellMatchingDialog

    def wait(dialog):
        deadline = time.monotonic() + 5
        while dialog.loading and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(0.01)

    for serial, capacity in (("B1", 2400), ("B2", 2390), ("B3", 2380)):
        data = {"test_panel_type": "battery_capacity", "test_config": {"voltage_cutoff": 3.0, "value": 0.5},
                "battery_info": {"serial_number": serial, "nominal_capacity_mah": 2500},
                "summary": {"start_time": "2026-01-10T10:00:00", "final_capacity_mah": capacity},
                "readings": [{"voltage_v": 3.01, "current_a": 0.5}]}
        (tmp_path / f"{serial}.json").write_text(json.dumps(data))
    dialog = CellMatchingDialog(tmp_path)
    wait(dialog)
    assert dialog.cells_table.item(0, 3).text() == "0.50 A"
    dialog.cells_table.item(0, 0).setCheckState(Qt.Unchecked)
    dialog.run_match()
    dialog.refresh()
    assert dialog.groups_table.rowCount() == 0  # Old packs cleared
    wait(dialog)
    assert dialog.cells_table.item(0, 0).checkState() == Qt.Unchecked  # The user's choice kept
    # A cell flagged against the whole batch stays left out with only two cells checked
    dialog.cells[1].high_resistance = True
    dialog.cells_table.item(0, 0).setCheckState(Qt.Checked)
    dialog.cells_table.item(2, 0).setCheckState(Qt.Unchecked)
    dialog.run_match()
    assert dialog.groups_table.rowCount() == 0 and "high resistance" in dialog.result_label.text()
