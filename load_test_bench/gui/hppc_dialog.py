"""Resistance by state of charge from a capacity test's resistance check."""

import pyqtgraph as pg
from PySide6.QtWidgets import QDialog, QHeaderView, QLabel, QTableWidget, QTableWidgetItem, QVBoxLayout


class HppcDialog(QDialog):
    def __init__(self, points, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Resistance vs State of Charge")
        self.resize(560, 520)
        layout = QVBoxLayout(self)

        self.plot = pg.PlotWidget()
        self.plot.setLabel("bottom", "State of charge", "%")
        self.plot.setLabel("left", "Resistance", "mΩ")
        self.plot.showGrid(x=True, y=True, alpha=0.3)
        self.plot.invertX(True)  # Discharge runs from 100 % to 0 %
        points = sorted(points, key=lambda p: -p.soc_pct)
        if points:
            self.plot.plot([p.soc_pct for p in points], [p.resistance_ohm * 1000 for p in points],
                           pen=pg.mkPen(width=2), symbol="o", symbolSize=8)
        layout.addWidget(self.plot, 1)

        self.table = QTableWidget(len(points), 4)
        self.table.setHorizontalHeaderLabels(["SoC", "Resistance", "Voltage", "Pulse"])
        self.table.verticalHeader().setVisible(False)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        for row, p in enumerate(points):
            for col, text in enumerate((f"{p.soc_pct:.0f} %", f"{p.resistance_ohm * 1000:.0f} mΩ",
                                        f"{p.base_v:.3f} V", f"{p.base_a:.2f} → {p.pulse_a:.2f} A")):
                self.table.setItem(row, col, QTableWidgetItem(text))
        layout.addWidget(self.table)

        note = QLabel("State of charge assumes a full charge at the start. The resistance includes leads and "
                      "contacts (2-wire). A steep rise at a low state of charge is typical of an aged cell.")
        note.setWordWrap(True)
        note.setStyleSheet("color: gray;")
        layout.addWidget(note)
