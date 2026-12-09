"""Battery History: all saved tests of one battery (by serial number) with its capacity and resistance trend."""

import threading
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional

import numpy as np
import pyqtgraph as pg
from PySide6.QtCore import QMarginsF, QUrl, Qt, Signal
from PySide6.QtGui import QImage, QPageLayout, QPageSize, QPdfWriter, QTextDocument
from PySide6.QtWidgets import (
    QAbstractItemView, QComboBox, QDialog, QFileDialog, QHBoxLayout, QHeaderView, QLabel, QMessageBox,
    QPushButton, QTabWidget, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)

from ..automation.battery_report import Report, build_report, default_file_name, save_html

from ..automation.battery_history import (
    REPEATABILITY_OHM,
    END_OF_LIFE_SOH, TestRecord, discharge_curve, group_by_battery, load_records, summarize,
)

TEST_NAMES = {"battery_capacity": "Capacity", "battery_load": "Load"}
# Discharge curves shown at most (the latest ones), so the plot stays readable
MAX_CURVES = 12


class DateTimeAxis(pg.AxisItem):
    """Time axis (Unix seconds) that always shows the date, with the time for ticks less than a
    day apart (e.g. "02.12. 14:06"). pyqtgraph's DateAxisItem shows only times for a short range,
    so the tests of one day had no date."""

    STEPS = (60, 300, 600, 1800, 3600, 3 * 3600, 6 * 3600, 12 * 3600, 86400, 2 * 86400, 7 * 86400,
             14 * 86400, 30 * 86400, 45 * 86400, 60 * 86400, 91 * 86400, 182 * 86400, 365 * 86400)

    def tickValues(self, minVal, maxVal, size):
        span = maxVal - minVal
        if span <= 0:
            return []
        wanted = max(2, int(size / 80))  # Room for one label per ~80 px
        step = next((s for s in self.STEPS if span / s <= wanted), self.STEPS[-1])
        if step >= 86400:
            # Whole days in local time
            first = datetime.fromtimestamp(minVal).replace(hour=0, minute=0, second=0, microsecond=0)
            origin = first.timestamp()
        else:
            origin = minVal - (minVal % step)
        values = []
        value = origin
        while value <= maxVal:
            if value >= minVal:
                values.append(value)
            value += step
        return [(step, values)]

    def tickStrings(self, values, scale, spacing):
        fmt = "%d.%m.%Y" if spacing >= 86400 else "%d.%m. %H:%M"
        strings = []
        for value in values:
            try:
                strings.append(datetime.fromtimestamp(value).strftime(fmt))
            except (OverflowError, OSError, ValueError):
                strings.append("")
        return strings


class BatteryHistoryDialog(QDialog):
    """Non-modal; double-clicking a test loads it like the History tab."""

    test_selected = Signal(str, str)  # file path, test_panel_type
    _loaded = Signal(int, object, object)  # generation, records, serial to show
    _report_built = Signal(str, object)  # path, Report or the exception
    _curves_loaded = Signal(int, object)  # generation, [(record, curve)]
    report_saved = Signal(str)
    report_failed = Signal(str)

    def __init__(self, test_data_dir: Path, serial: Optional[str] = None, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Battery History")
        self.resize(820, 640)
        self._dir = Path(test_data_dir)
        self._groups: Dict[str, List[TestRecord]] = {}
        self._generation = 0
        self.loading = False
        self.reporting = False
        self.last_report_path = None
        self._loaded.connect(self._on_loaded)
        self._report_built.connect(self._on_report_built)
        self._curve_generation = 0
        self.loading_curves = False
        self._curve_cache: Dict[str, tuple] = {}  # Path -> (mtime, size, curve)
        self._curves_loaded.connect(self._on_curves_loaded)

        layout = QVBoxLayout(self)
        top = QHBoxLayout()
        top.addWidget(QLabel("Battery (Serial Number)"))
        self.battery_combo = QComboBox()
        self.battery_combo.setMinimumWidth(320)
        self.battery_combo.currentIndexChanged.connect(self._show_battery)
        top.addWidget(self.battery_combo, 1)
        self.refresh_btn = QPushButton("Refresh")
        self.refresh_btn.clicked.connect(lambda: self.refresh(self.current_serial()))
        top.addWidget(self.refresh_btn)
        self.report_btn = QPushButton("Report...")
        self.report_btn.setToolTip("Save a one-page report of this battery (PDF or HTML)")
        self.report_btn.clicked.connect(lambda: self.save_report())  # clicked would pass `checked` as path
        self.report_btn.setEnabled(False)
        top.addWidget(self.report_btn)
        layout.addLayout(top)

        self.summary_label = QLabel()
        self.summary_label.setWordWrap(True)
        layout.addWidget(self.summary_label)

        self.table = QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(["Date", "Test", "Name", "Result"])
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.horizontalHeader().setSectionResizeMode(3, QHeaderView.Stretch)
        self.table.setToolTip("Double-click a test to load it")
        self.table.cellDoubleClicked.connect(self._on_double_click)
        layout.addWidget(self.table, 1)

        self.plot_tabs = QTabWidget()
        trends = QWidget()
        plots = QHBoxLayout(trends)
        plots.setContentsMargins(0, 0, 0, 0)
        self.soh_plot = self._make_plot("State of health", "%")
        self.resistance_plot = self._make_plot("Resistance (incl. leads)", "mΩ")
        plots.addWidget(self.soh_plot)
        plots.addWidget(self.resistance_plot)
        self.plot_tabs.addTab(trends, "Trends")
        self.curves_plot = pg.PlotWidget()
        self.curves_plot.setTitle("Discharge curves")
        self.curves_plot.setLabel("bottom", "Capacity (mAh)")  # No SI prefix: "kmAh" reads badly
        self.curves_plot.setLabel("left", "Voltage (V)")
        self.curves_plot.showGrid(x=True, y=True, alpha=0.3)
        self.curves_plot.setMinimumHeight(180)
        self.curves_plot.setToolTip(
            "Capacity tests of this battery, older ones darker. A curve ending at less capacity = lost "
            "capacity; a lower voltage at the same capacity = higher resistance. Curves of different "
            "currents (in the legend) are not directly comparable; dashed = ended before the cutoff.")
        self.plot_tabs.addTab(self.curves_plot, "Discharge curves")
        layout.addWidget(self.plot_tabs, 1)

        note = QLabel(
            "Tests are assigned to a battery by the Serial Number in Battery Info. State of health = "
            "capacity measured to the cutoff / nominal capacity (assumes a full charge at the start). "
            "The resistance comes from current sweeps with a reliable fit and includes leads and contacts; "
            "the bars show the 95 % interval of each fit (hover a point for details). Reconnecting the "
            f"battery alone changes it by about ±{REPEATABILITY_OHM * 1000:.0f} mΩ, so smaller differences "
            "are not a change of the battery; a larger current range gives a tighter fit.")
        note.setWordWrap(True)
        note.setStyleSheet("color: gray;")
        layout.addWidget(note)

        self.refresh(serial)

    @staticmethod
    def _make_plot(title: str, unit: str) -> pg.PlotWidget:
        plot = pg.PlotWidget(axisItems={"bottom": DateTimeAxis("bottom")})
        plot.setTitle(title)
        plot.setLabel("left", unit)
        plot.showGrid(x=True, y=True, alpha=0.3)
        plot.setMinimumHeight(180)
        return plot

    def current_serial(self) -> Optional[str]:
        return self.battery_combo.currentData()

    def refresh(self, serial: Optional[str] = None) -> None:
        """Read the saved tests in a worker thread (they can be large), then show the given battery."""
        self._generation += 1
        generation = self._generation
        self.loading = True
        self.refresh_btn.setEnabled(False)
        self.report_btn.setEnabled(False)
        self.summary_label.setStyleSheet("")
        self.summary_label.setText("Reading saved tests...")

        def work():
            try:
                records = load_records(self._dir) if self._dir.exists() else []
            except Exception as e:  # Never leave the dialog loading forever
                print(f"Battery History: {e}")
                records = []
            try:
                self._loaded.emit(generation, records, serial)
            except RuntimeError:
                pass  # The dialog was deleted meanwhile

        threading.Thread(target=work, daemon=True, name="battery-history").start()

    def _on_loaded(self, generation: int, records, serial) -> None:
        if generation != self._generation:
            return  # A newer refresh is running
        self.loading = False
        self.refresh_btn.setEnabled(True)
        self._groups = group_by_battery(records)
        self.battery_combo.blockSignals(True)
        self.battery_combo.clear()
        for key, records in self._groups.items():
            names = summarize(key, records).names
            self.battery_combo.addItem(f"{key} - {', '.join(names) or '?'} ({len(records)} tests)", key)
        index = self.battery_combo.findData(serial) if serial else -1
        self.battery_combo.setCurrentIndex(index if index >= 0 else (0 if self._groups else -1))
        self.battery_combo.blockSignals(False)
        self._show_battery()

    def _show_battery(self, *_) -> None:
        serial = self.current_serial()
        self._update_report_button()
        records = self._groups.get(serial, []) if serial else []
        self.table.setRowCount(len(records))
        for row, record in enumerate(records):
            items = [record.date.strftime("%Y-%m-%d %H:%M"), TEST_NAMES.get(record.test_type, record.test_type),
                     record.name, record.result]
            for col, text in enumerate(items):
                item = QTableWidgetItem(text)
                item.setData(Qt.UserRole, record.path)
                item.setToolTip(Path(record.path).name)
                self.table.setItem(row, col, item)
        self.table.resizeColumnsToContents()
        self.table.horizontalHeader().setSectionResizeMode(3, QHeaderView.Stretch)

        if not serial:
            self.summary_label.setText("No saved test has a Serial Number. Enter one in Battery Info "
                                       "(e.g. a label on the battery) to follow a battery over time.")
            self.summary_label.setStyleSheet("")
        else:
            summary = summarize(serial, records)
            self.summary_label.setText(summary.text())
            self.summary_label.setStyleSheet("color: red; font-weight: bold;" if summary.worn_out else "")

        soh_points = [(r.date.timestamp(), r.soh_pct) for r in records if r.soh_pct is not None]
        top = max([110.0] + [1.05 * y for _, y in soh_points])  # A cell above its nominal capacity stays visible
        self._plot(self.soh_plot, soh_points, limit=END_OF_LIFE_SOH, y_range=(0, top))
        measured = [r for r in records if r.resistance_mohm is not None]
        self._plot(self.resistance_plot, [(r.date.timestamp(), r.resistance_mohm) for r in measured],
                   errors=[r.resistance_ci_mohm or 0.0 for r in measured],
                   tips=[r.resistance_tip() for r in measured])
        self._load_curves(records)

    def _load_curves(self, records: List[TestRecord]) -> None:
        """Read the discharge curves of the battery's capacity tests in a worker thread (whole files)."""
        self._curve_generation += 1
        generation = self._curve_generation
        tests = [r for r in records if r.test_type == "battery_capacity" and not r.profile][-MAX_CURVES:]
        self.curves_plot.clear()
        if not tests:
            self.loading_curves = False
            self._show_no_curves("No capacity test")
            return
        self.loading_curves = True
        cache = self._curve_cache

        def work():
            result = []
            for record in tests:
                try:
                    stat = Path(record.path).stat()
                    key = (stat.st_mtime, stat.st_size)
                    cached = cache.get(record.path)
                    if cached is not None and cached[0] == key:
                        curve = cached[1]
                    else:
                        curve = discharge_curve(record.path)
                        cache[record.path] = (key, curve)
                except Exception as e:  # A broken file must not stop the others
                    print(f"Battery History curve: {e}")
                    curve = []
                if len(curve) >= 2:
                    result.append((record, curve))
            try:
                self._curves_loaded.emit(generation, result)
            except RuntimeError:
                pass  # Dialog deleted meanwhile

        threading.Thread(target=work, daemon=True, name="battery-curves").start()

    def _on_curves_loaded(self, generation: int, curves) -> None:
        if generation != self._curve_generation:
            return  # Another battery is shown now
        self.loading_curves = False
        plot = self.curves_plot
        plot.clear()
        if not curves:
            self._show_no_curves("No readings")
            return
        item = plot.getPlotItem()
        item.showAxis("bottom")
        item.showAxis("left")
        if item.legend is None:
            plot.addLegend(offset=(10, -10))  # Bottom left: empty below the curves
        item.legend.clear()
        colormap = pg.colormap.get("viridis")
        for i, (record, curve) in enumerate(curves):
            # Oldest dark, newest bright: the ageing reads from dark to bright
            color = colormap.map(0.15 + 0.85 * i / max(1, len(curves) - 1), mode="qcolor")
            complete = record.capacity_mah is not None
            label = record.date.strftime("%Y-%m-%d")
            if record.test_current_a:
                label += f", {record.test_current_a:g} A"
            if not complete:
                label += " (no cutoff)"
            xs, ys = zip(*curve)
            plot.plot(list(xs), list(ys), name=label,
                      pen=pg.mkPen(color, width=2, style=Qt.SolidLine if complete else Qt.DashLine))
        plot.enableAutoRange()

    def _show_no_curves(self, text: str) -> None:
        item = self.curves_plot.getPlotItem()
        if item.legend is not None:
            item.legend.clear()
        label = pg.TextItem(text, anchor=(0.5, 0.5), color="gray")
        self.curves_plot.addItem(label)
        label.setPos(0.5, 0.5)
        self.curves_plot.setXRange(0, 1)
        self.curves_plot.setYRange(0, 1)

    @staticmethod
    def _plot(plot: pg.PlotWidget, points, limit: Optional[float] = None,
              y_range: Optional[tuple] = None, errors=None, tips=None) -> None:
        """Line chart over time; errors: ± per point (error bars); tips: tooltip text per point."""
        plot.clear()
        item = plot.getPlotItem()
        if not points:
            item.hideAxis("bottom")
            item.hideAxis("left")
            text = pg.TextItem("No data", anchor=(0.5, 0.5), color="gray")
            plot.addItem(text)
            text.setPos(0.5, 0.5)
            plot.setXRange(0, 1)
            plot.setYRange(0, 1)
            return
        item.showAxis("bottom")
        item.showAxis("left")
        if limit is not None:
            plot.addItem(pg.InfiniteLine(pos=limit, angle=0, pen=pg.mkPen("r", style=Qt.DashLine)))
        xs, ys = zip(*points)
        if errors and any(errors):
            plot.addItem(pg.ErrorBarItem(x=np.array(xs, dtype=float), y=np.array(ys, dtype=float),
                                         height=2 * np.array(errors, dtype=float), beam=0,
                                         pen=pg.mkPen("#9e9e9e", width=1.5)))
        plot.plot(list(xs), list(ys), pen=pg.mkPen(width=2))
        scatter = pg.ScatterPlotItem(list(xs), list(ys), size=8, brush=pg.mkBrush("#5c6bc0"),
                                     pen=pg.mkPen("w"), hoverable=True, data=list(tips or [""] * len(xs)),
                                     tip=(lambda x, y, data: data) if tips else None)
        plot.addItem(scatter)
        plot.enableAutoRange()
        if errors and any(errors):
            low = min(y - e for y, e in zip(ys, errors))
            high = max(y + e for y, e in zip(ys, errors))
            margin = 0.1 * (high - low) or 1.0
            plot.setYRange(low - margin, high + margin, padding=0)
        # Some room around the points, so tests close in time (or a single one) are not at the edges
        span = max(xs) - min(xs)
        pad = max(0.1 * span, 1800.0)
        plot.setXRange(min(xs) - pad, max(xs) + pad, padding=0)
        if y_range is not None:
            plot.setYRange(*y_range)

    def choose_report_path(self, serial: str) -> Optional[str]:
        """Save dialog; the suffix follows the chosen format and an existing file is only replaced on a yes."""
        start = str(Path.home() / (default_file_name(serial) + ".pdf"))
        path, selected = QFileDialog.getSaveFileName(self, "Battery Report", start, "PDF (*.pdf);;HTML (*.html)")
        if not path:
            return None
        if not path.lower().endswith((".pdf", ".html", ".htm")):
            path += ".html" if selected.startswith("HTML") else ".pdf"
            # The dialog checked the name without the suffix: ask about the real file
            if Path(path).exists() and QMessageBox.question(
                    self, "Battery Report", f"{Path(path).name} already exists. Replace it?",
                    QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
                return None
        return path

    def save_report(self, path: Optional[str] = None) -> bool:
        """Report of the shown battery as PDF or HTML (by the suffix; none = PDF).

        The report is built in a worker thread (it reads whole test files and draws charts);
        the file is written when it is ready (report_saved / report_failed). False if not started.
        """
        serial = self.current_serial()
        records = list(self._groups.get(serial, [])) if serial else []
        if not records or self.reporting:
            return False
        if path is None:
            path = self.choose_report_path(serial)
            if path is None:
                return False
        if not path.lower().endswith((".pdf", ".html", ".htm")):
            path += ".pdf"
        self.reporting = True
        self.report_btn.setEnabled(False)
        self.report_btn.setText("Report...")

        def work():
            try:
                result = build_report(serial, records)
            except Exception as e:  # Shown to the user, never lost in the thread
                result = e
            try:
                self._report_built.emit(path, result)
            except RuntimeError:
                pass  # The dialog was deleted meanwhile

        threading.Thread(target=work, daemon=True, name="battery-report").start()
        return True

    def _on_report_built(self, path: str, result) -> None:
        self.reporting = False
        self._update_report_button()
        try:
            if isinstance(result, Exception):
                raise result
            if path.lower().endswith((".html", ".htm")):
                save_html(result, Path(path))
            else:
                save_pdf(result, path)
        except Exception as e:
            QMessageBox.warning(self, "Battery Report", f"The report could not be saved:\n{e}")
            self.report_failed.emit(str(e))
            return
        self.last_report_path = path
        self.report_saved.emit(path)

    def _update_report_button(self) -> None:
        self.report_btn.setEnabled(not self.loading and not self.reporting
                                   and bool(self._groups.get(self.current_serial())))

    def _on_double_click(self, row: int, _column: int) -> None:
        item = self.table.item(row, 0)
        serial = self.current_serial()
        if item is None or not serial:
            return
        path = item.data(Qt.UserRole)
        record = next((r for r in self._groups.get(serial, []) if r.path == path), None)
        if record is not None:
            self.test_selected.emit(record.path, record.test_type)


def save_pdf(report: Report, path: str) -> None:
    """The report as an A4 PDF (QTextDocument renders the HTML, images as resources)."""
    document = QTextDocument()
    for name, data in report.images.items():
        document.addResource(QTextDocument.ImageResource, QUrl(name), QImage.fromData(data))
    document.setHtml(report.html)
    writer = QPdfWriter(path)
    writer.setPageLayout(QPageLayout(QPageSize(QPageSize.A4), QPageLayout.Portrait, QMarginsF(12, 12, 12, 12),
                                     QPageLayout.Millimeter))
    writer.setResolution(110)
    writer.setTitle(report.title)
    open(path, "ab").close()  # QPdfWriter does not report a file it cannot write: fail here instead
    document.setPageSize(writer.pageLayout().paintRectPixels(writer.resolution()).size().toSizeF())
    document.print_(writer)
    del writer  # Finishes the file
    if not Path(path).exists() or Path(path).stat().st_size == 0:
        raise OSError(f"The PDF could not be written: {path}")
