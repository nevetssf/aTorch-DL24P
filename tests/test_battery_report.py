"""One-page battery report (HTML / PDF) from the Battery History."""

import json
import os
import time
from datetime import datetime
from pathlib import Path

import pytest

from load_test_bench.automation.battery_history import group_by_battery, load_records
from load_test_bench.automation.battery_report import build_report, default_file_name


@pytest.fixture
def data_dir(tmp_path):
    info = {"serial_number": "B001", "name": "Samsung 25R", "manufacturer": "Samsung", "technology": "Li-Ion",
            "rated_voltage": 3.6, "nominal_capacity_mah": 2500}
    readings = [{"voltage_v": 4.1 - 0.0004 * c, "current_a": 0.5, "capacity_mah": c} for c in range(0, 2400, 100)]
    readings[-1]["voltage_v"] = 3.02
    for month, capacity in ((1, 2400), (6, 2300)):
        (tmp_path / f"c{month}.json").write_text(json.dumps({
            "test_panel_type": "battery_capacity", "test_config": {"voltage_cutoff": 3.0, "value": 0.5},
            "battery_info": info, "summary": {"start_time": f"2026-{month:02d}-10T10:00:00",
                                               "final_capacity_mah": capacity},
            "readings": readings}))
    return tmp_path


def records(data_dir):
    return group_by_battery(load_records(data_dir))["B001"]


def test_report_content(data_dir):
    report = build_report("B001", records(data_dir), generated=datetime(2026, 12, 8, 10, 0))
    assert "Battery report: Samsung 25R (B001)" in report.html and "Samsung" in report.html
    assert "State of health 92 %" in report.html
    assert set(report.images) == {"soh.png", "discharge.png"}  # No resistance test: no resistance chart
    assert all(data[:8] == b"\x89PNG\r\n\x1a\n" for data in report.images.values())
    standalone = report.standalone_html()
    assert 'src="soh.png"' not in standalone and "data:image/png;base64," in standalone
    assert default_file_name("B/001", datetime(2026, 12, 8)) == "BatteryReport_B-001_20261208"


def test_names_are_escaped(data_dir):
    path = next(data_dir.glob("c1.json"))
    data = json.loads(path.read_text())
    data["battery_info"]["name"] = "<b>x</b>"
    path.write_text(json.dumps(data))
    report = build_report("B001", records(data_dir))
    assert "<b>x</b>" not in report.html and "&lt;b&gt;x&lt;/b&gt;" in report.html


def wait_until(app, condition, timeout=10):
    deadline = time.monotonic() + timeout
    while not condition() and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.01)
    assert condition()


@pytest.fixture
def dialog(data_dir):
    pytest.importorskip("PySide6.QtCore")  # Only the dialog tests need Qt
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtCore import QStandardPaths
    from PySide6.QtWidgets import QApplication
    QStandardPaths.setTestModeEnabled(True)
    app = QApplication.instance() or QApplication([])
    from load_test_bench.gui.battery_history_dialog import BatteryHistoryDialog
    dlg = BatteryHistoryDialog(data_dir, "B001")
    wait_until(app, lambda: not dlg.loading)
    dlg.app = app
    return dlg


def test_dialog_saves_pdf_and_html(dialog, tmp_path):
    assert dialog.report_btn.isEnabled()
    assert dialog.save_report(str(tmp_path / "out"))  # No suffix: PDF
    wait_until(dialog.app, lambda: not dialog.reporting)
    assert dialog.last_report_path.endswith(".pdf")
    assert Path(dialog.last_report_path).read_bytes()[:4] == b"%PDF"
    assert dialog.save_report(str(tmp_path / "out.html"))
    wait_until(dialog.app, lambda: not dialog.reporting)
    assert "data:image/png;base64," in Path(dialog.last_report_path).read_text()


def test_report_button_asks_for_a_file_with_the_chosen_format(dialog, tmp_path, monkeypatch):
    from PySide6.QtWidgets import QFileDialog, QMessageBox
    monkeypatch.setattr(QFileDialog, "getSaveFileName",
                        staticmethod(lambda *a, **k: (str(tmp_path / "rep"), "HTML (*.html)")))
    dialog.report_btn.click()  # clicked passes `checked`: must still open the dialog
    wait_until(dialog.app, lambda: not dialog.reporting)
    assert dialog.last_report_path == str(tmp_path / "rep.html")
    # The file with the added suffix exists now: replaced only on a yes
    asked = []
    monkeypatch.setattr(QMessageBox, "question", staticmethod(lambda *a, **k: asked.append(a[2]) or QMessageBox.No))
    dialog.last_report_path = None
    dialog.report_btn.click()
    assert asked and "already exists" in asked[0] and not dialog.reporting


def test_unwritable_pdf_is_reported(dialog, tmp_path, monkeypatch):
    from PySide6.QtWidgets import QMessageBox
    shown = []
    monkeypatch.setattr(QMessageBox, "warning", staticmethod(lambda *a, **k: shown.append(a[2])))
    assert dialog.save_report(str(tmp_path / "missing" / "out.pdf"))
    wait_until(dialog.app, lambda: not dialog.reporting)
    assert shown and "could not be saved" in shown[0] and dialog.last_report_path is None


def test_malformed_latest_file_still_gives_a_report(data_dir):
    path = data_dir / "c6.json"
    data = json.loads(path.read_text())
    data["battery_info"] = dict(data["battery_info"])
    path.write_text(json.dumps(data))
    data["readings"][0]["current_a"] = "0.5"
    path.write_text(json.dumps(data))
    report = build_report("B001", records(data_dir))
    assert "Battery report" in report.html
