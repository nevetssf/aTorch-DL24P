"""One-page report of a battery (by serial number): info, verdict, trends and the latest discharge curve.

The report is HTML with its charts as PNG images. For an HTML file the images are
embedded as data URIs; for a PDF the GUI renders the same HTML with QTextDocument,
which gets the images as resources (see image names in Report.images).
"""

import base64
import html
import io
import json
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional

from .battery_history import END_OF_LIFE_SOH, TestRecord, _dict, _number, summarize

TEST_NAMES = {"battery_capacity": "Capacity", "battery_load": "Load"}


@dataclass
class Report:
    title: str
    html: str  # Images referenced by name: <img src="soh.png">
    images: Dict[str, bytes] = field(default_factory=dict)

    def standalone_html(self) -> str:
        """HTML with the images embedded (for an .html file)."""
        text = self.html
        for name, data in self.images.items():
            uri = "data:image/png;base64," + base64.b64encode(data).decode("ascii")
            text = text.replace(f'src="{name}"', f'src="{uri}"')
        return text


def _chart(series, xlabel: str, ylabel: str, dates: bool = False, limit: Optional[float] = None,
           invert_x: bool = False, y_min: Optional[float] = None, y_max: Optional[float] = None) -> bytes:
    """PNG of a small line chart; series = [(label, xs, ys)]."""
    import matplotlib
    matplotlib.use("Agg")  # No GUI backend: safe in any thread
    from matplotlib.figure import Figure
    figure = Figure(figsize=(3.4, 2.2), dpi=110)
    axes = figure.add_subplot(1, 1, 1)
    for label, xs, ys in series:
        axes.plot(xs, ys, marker="o" if len(xs) < 30 else None, markersize=4, linewidth=1.5, label=label)
    if limit is not None:
        axes.axhline(limit, color="#c62828", linestyle="--", linewidth=1)
    axes.set_xlabel(xlabel, fontsize=8)
    axes.set_ylabel(ylabel, fontsize=8)
    axes.tick_params(labelsize=7)
    axes.grid(True, alpha=0.3)
    if invert_x:
        axes.invert_xaxis()
    if y_min is not None or y_max is not None:
        axes.set_ylim(bottom=y_min, top=y_max)
    if dates:
        from datetime import timedelta
        xs = [x for _, values, _ in series for x in values]
        if xs and max(xs) - min(xs) < timedelta(days=2):
            # One test (or one day): a few days around it instead of years of empty axis
            axes.set_xlim(min(xs) - timedelta(days=3), max(xs) + timedelta(days=3))
        import matplotlib.dates as mdates
        axes.xaxis.set_major_formatter(mdates.ConciseDateFormatter(axes.xaxis.get_major_locator()))
    figure.tight_layout()
    buffer = io.BytesIO()
    figure.savefig(buffer, format="png")
    return buffer.getvalue()


def _read(path: str) -> dict:
    try:
        with open(path) as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _discharge_curve(record: TestRecord):
    """(capacity mAh, voltage V) of a capacity test's loaded readings."""
    readings = _read(record.path).get("readings")
    if not isinstance(readings, list):
        return []
    points = [(_number(r.get("capacity_mah")), _number(r.get("voltage_v"))) for r in readings
              if isinstance(r, dict) and (_number(r.get("current_a")) or 0) > 0.01]
    return [(c, v) for c, v in points if c is not None and v is not None]


def _row(cells: List[str], header: bool = False) -> str:
    tag = "th" if header else "td"
    return "<tr>" + "".join(f"<{tag}>{html.escape(str(c))}</{tag}>" for c in cells) + "</tr>"


def build_report(serial: str, records: List[TestRecord], generated: Optional[datetime] = None) -> Report:
    """Report of one battery from its records (oldest first)."""
    generated = generated or datetime.now()
    summary = summarize(serial, records)
    info = _dict(_read(records[-1].path).get("battery_info")) if records else {}
    name = info.get("name") or (summary.names[-1] if summary.names else serial)
    images: Dict[str, bytes] = {}

    soh = [(r.date, r.soh_pct) for r in records if r.soh_pct is not None]
    if soh:
        images["soh.png"] = _chart([("SoH", [d for d, _ in soh], [v for _, v in soh])], "Date",
                                   "State of health (%)", dates=True, limit=END_OF_LIFE_SOH,
                                   y_min=0, y_max=max([110.0] + [1.05 * v for _, v in soh]))
    resistance = [(r.date, r.resistance_mohm) for r in records if r.resistance_mohm is not None]
    if resistance:
        images["resistance.png"] = _chart([("R", [d for d, _ in resistance], [v for _, v in resistance])],
                                          "Date", "Resistance (mΩ)", dates=True)
    capacity_tests = [r for r in records if r.capacity_mah is not None]
    curve_note = ""
    if capacity_tests:
        latest = capacity_tests[-1]
        curve = _discharge_curve(latest)
        if len(curve) >= 2:
            images["discharge.png"] = _chart([("V", [c for c, _ in curve], [v for _, v in curve])],
                                             "Capacity (mAh)", "Voltage (V)")
            curve_note = f"Latest capacity test, {latest.date:%Y-%m-%d}"

    facts = [
        ("Serial number", serial), ("Name", name), ("Manufacturer", info.get("manufacturer") or ""),
        ("Technology", info.get("technology") or ""),
        ("Rated voltage", f"{info['rated_voltage']:g} V" if isinstance(info.get("rated_voltage"), (int, float))
         and info.get("rated_voltage") else ""),
        ("Nominal capacity", f"{info['nominal_capacity_mah']:g} mAh"
         if isinstance(info.get("nominal_capacity_mah"), (int, float)) and info.get("nominal_capacity_mah") else ""),
        ("Manufactured", info.get("manufactured") or ""),
        ("Tests", str(len(records))),
    ]
    verdict_color = "#c62828" if summary.worn_out else "#2e7d32" if summary.latest_soh_pct is not None else "#555"
    parts = [
        "<html><head><meta charset='utf-8'><style>",
        "body{font-family:sans-serif;font-size:10pt;color:#222} h1{font-size:15pt;margin:0}",
        "table{border-collapse:collapse;margin:6px 0} td,th{border:1px solid #ccc;padding:3px 6px;text-align:left}",
        "th{background:#f0f0f0} .muted{color:#666;font-size:8pt}",
        "</style></head><body>",
        f"<h1>Battery report: {html.escape(name)} ({html.escape(serial)})</h1>",
        f"<p class='muted'>Generated {generated:%Y-%m-%d %H:%M} by Load Test Bench</p>",
        "<table>" + "".join(_row([k, v]) for k, v in facts if v) + "</table>",
        f"<p style='color:{verdict_color};font-weight:bold'>{html.escape(summary.text())}</p>",
    ]
    charts = [(image, caption) for image, caption in (
        ("soh.png", "State of health"), ("resistance.png", "Resistance (incl. leads)"),
        ("discharge.png", curve_note)) if image in images]
    if charts:
        parts.append("<table>")
        for i in range(0, len(charts), 2):  # Two charts per row fit an A4 page
            parts.append("<tr>" + "".join(
                f"<td><img src=\"{image}\" width='320'><br><span class='muted'>{html.escape(caption)}</span></td>"
                for image, caption in charts[i:i + 2]) + "</tr>")
        parts.append("</table>")
    parts.append("<h2 style='font-size:12pt'>Tests</h2><table>")
    parts.append(_row(["Date", "Test", "Name", "Result"], header=True))
    for r in records:
        parts.append(_row([f"{r.date:%Y-%m-%d %H:%M}", TEST_NAMES.get(r.test_type, r.test_type), r.name, r.result]))
    parts.append("</table>")
    parts.append(
        "<p class='muted'>State of health = capacity measured to the cutoff / nominal capacity (assumes a full "
        "charge at the start). Resistance from current sweeps with a reliable fit; it includes leads and "
        "contacts (2-wire measurement). Values at 25 °C are converted from the external probe's "
        "temperature with typical models (approximate).</p>")
    parts.append("</body></html>")
    return Report(f"Battery report {serial}", "\n".join(parts), images)


def default_file_name(serial: str, generated: Optional[datetime] = None) -> str:
    safe = "".join(c if c.isalnum() or c == "-" else "-" for c in serial).strip("-") or "battery"
    return f"BatteryReport_{safe}_{(generated or datetime.now()):%Y%m%d}"


def save_html(report: Report, path: Path) -> None:
    Path(path).write_text(report.standalone_html(), encoding="utf-8")
