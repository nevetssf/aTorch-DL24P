"""Cell Matching: grade the tested cells and group them into packs with the least spread."""

import threading
from pathlib import Path

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QAbstractItemView, QDialog, QHBoxLayout, QHeaderView, QLabel, QPushButton, QSpinBox, QTableWidget,
    QTableWidgetItem, QVBoxLayout,
)

from ..automation.battery_history import group_by_battery, load_records
from ..automation.cell_matching import (
    GRADE_A_SOH, GRADE_B_SOH, MAX_CAPACITY_SPREAD_PCT, MAX_RESISTANCE_SPREAD_PCT, cells_from_records,
    left_out_reason, match, mixed_currents,
)

GRADE_COLORS = {"A": "#2e7d32", "B": "#f9a825", "C": "#c62828"}


def _fmt(value, unit, digits=0):
    return "--" if value is None else f"{value:.{digits}f} {unit}"


class CellMatchingDialog(QDialog):
    _loaded = Signal(int, object)

    def __init__(self, test_data_dir: Path, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Cell Matching")
        self.resize(760, 640)
        self._dir = Path(test_data_dir)
        self._generation = 0
        self.loading = False
        self.cells = []
        self._checked = {}  # Serial -> check state chosen by the user
        self._loaded.connect(self._on_loaded)

        layout = QVBoxLayout(self)
        intro = QLabel(
            f"Cells by Serial Number with their latest capacity test to the cutoff and latest reliable "
            f"resistance (at 25 °C when the probe was on the battery). Grade A: state of health ≥ "
            f"{GRADE_A_SOH:.0f} %, B: ≥ {GRADE_B_SOH:.0f} %, C: worn out. Uncheck cells to leave them out.")
        intro.setWordWrap(True)
        layout.addWidget(intro)

        self.cells_table = QTableWidget(0, 7)
        self.cells_table.setHorizontalHeaderLabels(["Serial", "Name", "Capacity", "At", "SoH", "Resistance",
                                                    "Grade"])
        self.cells_table.horizontalHeaderItem(3).setToolTip(
            "Current of the capacity test: capacities are only comparable at about the same current")
        self.cells_table.verticalHeader().setVisible(False)
        self.cells_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.cells_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.Stretch)
        layout.addWidget(self.cells_table, 1)

        controls = QHBoxLayout()
        controls.addWidget(QLabel("Cells per pack (in series)"))
        self.size_spin = QSpinBox()
        self.size_spin.setRange(2, 12)
        self.size_spin.setValue(2)
        controls.addWidget(self.size_spin)
        controls.addWidget(QLabel("Packs (0 = as many as possible)"))
        self.count_spin = QSpinBox()
        self.count_spin.setRange(0, 50)
        controls.addWidget(self.count_spin)
        self.match_btn = QPushButton("Match")
        self.match_btn.clicked.connect(self.run_match)
        controls.addWidget(self.match_btn)
        controls.addStretch()
        self.refresh_btn = QPushButton("Refresh")
        self.refresh_btn.clicked.connect(self.refresh)
        controls.addWidget(self.refresh_btn)
        layout.addLayout(controls)

        self.groups_table = QTableWidget(0, 4)
        self.groups_table.setHorizontalHeaderLabels(["Cells", "Pack capacity", "Capacity spread",
                                                     "Resistance spread"])
        self.groups_table.verticalHeader().setVisible(False)
        self.groups_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.groups_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        layout.addWidget(self.groups_table, 1)

        self.result_label = QLabel()
        self.result_label.setWordWrap(True)
        layout.addWidget(self.result_label)

        self.refresh()

    def refresh(self) -> None:
        self._generation += 1
        generation = self._generation
        self.loading = True
        self._checked = {cell.serial: state for cell, state in zip(self.cells, self._check_states())}
        self.groups_table.setRowCount(0)  # Old packs do not belong to the reloaded cells
        self.refresh_btn.setEnabled(False)
        self.match_btn.setEnabled(False)
        self.result_label.setText("Reading saved tests...")

        def work():
            try:
                records = load_records(self._dir) if self._dir.exists() else []
            except Exception as e:
                print(f"Cell Matching: {e}")
                records = []
            try:
                self._loaded.emit(generation, records)
            except RuntimeError:
                pass  # Dialog deleted meanwhile

        threading.Thread(target=work, daemon=True, name="cell-matching").start()

    def _on_loaded(self, generation: int, records) -> None:
        if generation != self._generation:
            return
        self.loading = False
        self.refresh_btn.setEnabled(True)
        self.match_btn.setEnabled(True)
        self.cells = cells_from_records(group_by_battery(records))
        self.cells_table.setRowCount(len(self.cells))
        for row, cell in enumerate(self.cells):
            serial = QTableWidgetItem(cell.serial)
            serial.setFlags(serial.flags() | Qt.ItemIsUserCheckable)
            default = Qt.Checked if cell.capacity_mah is not None else Qt.Unchecked
            serial.setCheckState(self._checked.get(cell.serial, default))  # The user's choice survives a refresh
            texts = [cell.name, _fmt(cell.capacity_mah, "mAh"), _fmt(cell.test_current_a, "A", 2),
                     _fmt(cell.soh_pct, "%"),
                     _fmt(cell.resistance_mohm, "mΩ") + (" (high)" if cell.high_resistance else ""), cell.grade]
            self.cells_table.setItem(row, 0, serial)
            for col, text in enumerate(texts, start=1):
                item = QTableWidgetItem(text)
                if col == 6 and cell.grade in GRADE_COLORS:
                    item.setForeground(QColor(GRADE_COLORS[cell.grade]))
                if col == 5 and cell.high_resistance:
                    item.setForeground(QColor(GRADE_COLORS["C"]))
                self.cells_table.setItem(row, col, item)
        self.cells_table.resizeColumnsToContents()
        self.cells_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.Stretch)
        without = sum(1 for c in self.cells if c.capacity_mah is None)
        self.result_label.setText(
            f"{len(self.cells)} cells" + (f", {without} without a capacity test to the cutoff (not matched)"
                                          if without else "") + ".")

    def _check_states(self):
        states = []
        for row in range(self.cells_table.rowCount()):
            item = self.cells_table.item(row, 0)
            states.append(item.checkState() if item is not None else Qt.Unchecked)
        return states

    def selected_cells(self):
        selected = []
        for row, cell in enumerate(self.cells):
            item = self.cells_table.item(row, 0)
            if item is not None and item.checkState() == Qt.Checked:
                selected.append(cell)
        return selected

    def run_match(self) -> None:
        cells = self.selected_cells()  # High resistance stays flagged against the whole batch
        size = self.size_spin.value()
        groups = match(cells, size, self.count_spin.value() or None)
        self.groups_table.setRowCount(len(groups))
        for row, group in enumerate(groups):
            cap, res = group.capacity_spread_pct, group.resistance_spread_pct
            texts = [", ".join(c.serial for c in group.cells), f"{group.capacity_mah:.0f} mAh",
                     _fmt(cap, "%", 1), _fmt(res, "%", 1)]
            for col, text in enumerate(texts):
                item = QTableWidgetItem(text)
                if (col == 2 and cap is not None and cap > MAX_CAPACITY_SPREAD_PCT) or \
                        (col == 3 and res is not None and res > MAX_RESISTANCE_SPREAD_PCT):
                    item.setForeground(QColor(GRADE_COLORS["C"]))
                self.groups_table.setItem(row, col, item)
        left_out = [f"{c.serial} ({left_out_reason(c)})" for c in cells if left_out_reason(c)]
        if not groups:
            text = f"Not enough usable cells for a pack of {size}."
        else:
            poor = sum(1 for g in groups if not g.good_match)
            text = (f"{len(groups)} pack(s) of {size}. A series pack has the capacity of its weakest cell. "
                    f"Good matches stay within {MAX_CAPACITY_SPREAD_PCT:g} % capacity and "
                    f"{MAX_RESISTANCE_SPREAD_PCT:g} % resistance" + (f"; {poor} pack(s) above that." if poor else "."))
        if left_out:
            text += f" Left out: {', '.join(left_out)}."
        if mixed_currents([c for g in groups for c in g.cells] or cells):
            text += (" The capacities were measured at different currents and are not fully comparable: "
                     "test the cells at the same current.")
        self.result_label.setText(text)
