"""Capacity at each current of a capacity test with rate steps."""

from PySide6.QtWidgets import QDialog, QHeaderView, QLabel, QTableWidget, QTableWidgetItem, QVBoxLayout


class RateDialog(QDialog):
    def __init__(self, steps, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Capacity by Current")
        self.resize(520, 260)
        layout = QVBoxLayout(self)
        self.table = QTableWidget(len(steps), 4)
        self.table.setHorizontalHeaderLabels(["Current", "Capacity at this current", "This step", "Of total"])
        self.table.verticalHeader().setVisible(False)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        for row, s in enumerate(steps):
            pct = f"{s.percent_of_total:.0f} %" if s.percent_of_total is not None else "--"
            for col, text in enumerate((f"{s.current_a:g} A", f"{s.cumulative_mah:.0f} mAh",
                                        f"{s.step_mah:.0f} mAh", pct)):
                self.table.setItem(row, col, QTableWidgetItem(text))
        layout.addWidget(self.table)
        note = QLabel("Each step continues where the previous one reached the cutoff, so the capacity at a "
                      "current is the total up to the end of its step. A large difference between the "
                      "highest and the lowest current means a high internal resistance.")
        note.setWordWrap(True)
        note.setStyleSheet("color: gray;")
        layout.addWidget(note)
