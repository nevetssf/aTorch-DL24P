"""Reusable Battery Info widget for test panels."""

from typing import Optional

from PySide6.QtWidgets import (
    QCheckBox,
    QGroupBox, QVBoxLayout, QHBoxLayout, QFormLayout,
    QLabel, QLineEdit, QComboBox, QSpinBox, QDoubleSpinBox,
    QPushButton, QTextEdit, QToolButton, QWidget, QCalendarWidget,
    QMenu,
)
from PySide6.QtWidgets import QWidgetAction
from PySide6.QtCore import Signal, QDate, Qt, QRegularExpression
from PySide6.QtGui import QRegularExpressionValidator, QColor, QIcon, QPixmap, QValidator

from .battery_icon import CYLINDER, POUCH, battery_pixmap, battery_shape

PROTECTABLE_TECHNOLOGIES = {"Li-Ion", "LiPo", "LiFePO4"}
PROTECTED_TOOLTIP = ("Cell with a built-in protection board (PCB): it adds resistance and switches off "
                     "above its trip current, so the rating allows for it and the test current is limited.")
from ..automation.plausibility import capacity_warning, estimate_pouch_capacity_mah

# Default battery preset files (resources/), in category order
DEFAULT_PRESET_FILES = [
    ("Camera", "battery_capacity/presets_camera.json"),
    ("Cylindrical", "battery_capacity/presets_cylindrical.json"),
    ("AA/AAA/9V", "battery_capacity/presets_household.json"),
    ("LiPo pouch", "battery_capacity/presets_pouch.json"),
    ("RC LiPo", "battery_capacity/presets_rc_lipo.json"),
    ("Coin", "battery_capacity/presets_coin.json"),
    ("Lead acid", "battery_capacity/presets_lead_acid.json"),
]
USER_PRESETS_CATEGORY = "My batteries"
UNSORTED_CATEGORIES = {"LiPo pouch", "Coin", "RC LiPo", "Lead acid"}  # Listed in file order (by capacity), not alphabetically


def preset_names(category: str, presets: dict) -> list:
    """Preset names of a category in display order."""
    return list(presets) if category in UNSORTED_CATEGORIES else sorted(presets)

# Suggested values; any other value can be typed in
MANUFACTURERS = [
    "Samsung", "LG", "Panasonic", "Sanyo", "Sony / Murata", "Molicel", "EVE",
    "BAK", "Lishen", "Nitecore", "Xtar", "Noname",
]

from ..automation.cutoff_check import NOMINAL_CELL_V  # used for the 1S/2S/... selector

MAX_SERIES_CELLS = 12
SERIES_TOLERANCE = 0.06  # rated voltage within 6 % of n x nominal counts as nS

# Suggested connectors / terminals; any other value can be typed in
CONNECTORS = [
    "Bare tabs", "Button top", "Flat top", "Wires", "JST-PH 2.0", "JST-XH 2.54", "JST-SH 1.0",
    "Molex PicoBlade 1.25", "JST-RCY (BEC)", "XT30", "XT60", "XT90", "Deans (T-plug)", "EC3", "EC5",
    "Tamiya",
]

COLORS = {
    "Black": "#000000", "White": "#ffffff", "Grey": "#808080", "Silver": "#c0c0c0",
    "Red": "#d32f2f", "Pink": "#f48fb1", "Purple": "#7b1fa2", "Blue": "#1976d2",
    "Light Blue": "#81d4fa", "Teal": "#00897b", "Green": "#388e3c", "Yellow": "#fbc02d",
    "Gold": "#c9a227", "Orange": "#f57c00", "Brown": "#6d4c41",
}


class MaxDischargeSpinBox(QDoubleSpinBox):
    """Maximum discharge current in A; also accepts a C rating ("15C"), converted with the capacity.

    The value is always stored in A; the C equivalent is shown in the suffix.
    """

    def __init__(self, capacity_mah, parent=None):
        super().__init__(parent)
        self._capacity_mah = capacity_mah  # Callable returning the nominal capacity (mAh)
        self.setKeyboardTracking(False)  # Suffix changes while typing would move the cursor
        self.valueChanged.connect(self.update_suffix)

    def _body(self, text: str) -> str:
        """Text without prefix and suffix (and a typed unit)."""
        body = text
        if self.prefix() and body.startswith(self.prefix()):
            body = body[len(self.prefix()):]
        if self.suffix() and body.endswith(self.suffix()):
            body = body[:-len(self.suffix())]
        body = body.strip()
        if body[-1:] in ("A", "a"):
            body = body[:-1].strip()
        return body

    @staticmethod
    def _c_rating(body: str):
        """C rating typed as e.g. "15C" or "15 c", None if not a C rating, -1 if incomplete."""
        if body[-1:] not in ("C", "c"):
            return None
        number = body[:-1].strip().replace(",", ".")
        try:
            return float(number)
        except ValueError:
            return -1

    def validate(self, text, pos):
        c_rating = self._c_rating(self._body(text))
        if c_rating is None:
            return super().validate(text, pos)
        if c_rating < 0 or self._capacity_mah() <= 0:
            return QValidator.Intermediate, text, pos  # Needs a number and a capacity
        return QValidator.Acceptable, text, pos

    def valueFromText(self, text):
        c_rating = self._c_rating(self._body(text))
        if c_rating is not None and c_rating >= 0:
            return round(c_rating * self._capacity_mah() / 1000, 2)
        return super().valueFromText(text)

    def update_suffix(self, *args) -> None:
        """Show the C equivalent next to the current, e.g. "22.50 A (15C)"."""
        capacity = self._capacity_mah()
        if self.value() > 0 and capacity > 0:
            c_rating = self.locale().toString(self.value() * 1000 / capacity, "g", 3)
            self.setSuffix(f" A ({c_rating}C)")
        else:
            self.setSuffix(" A")


class EditableCombo(QComboBox):
    """Editable combo box with a QLineEdit-like API (text/setText/textChanged)."""

    def __init__(self, items, placeholder: str = "", parent=None):
        super().__init__(parent)
        self.setEditable(True)
        self.setInsertPolicy(QComboBox.NoInsert)
        for item in items:
            if isinstance(item, tuple):
                self.addItem(*item)
            else:
                self.addItem(item)
        self.setCurrentIndex(-1)
        self.lineEdit().setPlaceholderText(placeholder)
        self.textChanged = self.currentTextChanged

    def text(self) -> str:
        return self.currentText()

    def setText(self, text: str) -> None:
        index = self.findText(text or "", Qt.MatchExactly | Qt.MatchCaseSensitive)
        if text and index >= 0:
            self.setCurrentIndex(index)
        else:
            self.setCurrentIndex(-1)
            self.setEditText(text or "")
        self.lineEdit().setCursorPosition(0)  # Show the start of long values in a narrow field


def _label(text: str, tooltip: str) -> QLabel:
    """Short form label with the full meaning as tooltip (keeps the narrow panel readable)."""
    label = QLabel(text)
    label.setToolTip(tooltip)
    return label


def _color_icon(color: str) -> QIcon:
    pixmap = QPixmap(14, 14)
    pixmap.fill(QColor(color))
    return QIcon(pixmap)


class DateLineEdit(QWidget):
    """Date input widget that allows typing YYYY-MM-DD or picking from a calendar popup."""

    dateChanged = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(2)

        self._line_edit = QLineEdit()
        self._line_edit.setPlaceholderText("YYYY-MM-DD")
        # Allow digits and dashes, loosely validated on edit
        validator = QRegularExpressionValidator(
            QRegularExpression(r"\d{0,4}-?\d{0,2}-?\d{0,2}")
        )
        self._line_edit.setValidator(validator)
        self._line_edit.editingFinished.connect(self._on_text_edited)
        layout.addWidget(self._line_edit)

        self._cal_btn = QToolButton()
        self._cal_btn.setText("\u25bc")  # ▼
        self._cal_btn.setFixedWidth(20)
        self._cal_btn.clicked.connect(self._show_calendar)
        layout.addWidget(self._cal_btn)

        self._minimum_date = QDate(2000, 1, 1)
        self._maximum_date = QDate.currentDate()
        self._current_date = QDate()  # Invalid = unset

    def date(self) -> QDate:
        """Return the current date, or an invalid QDate if unset."""
        return self._current_date

    def setDate(self, date: QDate) -> None:
        """Set the date programmatically."""
        if date.isValid() and date != self._minimum_date:
            self._current_date = date
            self._line_edit.setText(date.toString("yyyy-MM-dd"))
        else:
            self._current_date = QDate(self._minimum_date)
            self._line_edit.clear()
        self.dateChanged.emit()

    def setMinimumDate(self, date: QDate) -> None:
        self._minimum_date = date

    def setMaximumDate(self, date: QDate) -> None:
        self._maximum_date = date

    def setSpecialValueText(self, text: str) -> None:
        """Compatibility stub — placeholder serves this purpose."""
        pass

    def setDisplayFormat(self, fmt: str) -> None:
        """Compatibility stub — always uses YYYY-MM-DD."""
        pass

    def setCalendarPopup(self, enabled: bool) -> None:
        """Compatibility stub — calendar popup is always available."""
        pass

    def calendarWidget(self):
        """Compatibility stub — calendar is created on demand in the popup."""
        return None

    def setEnabled(self, enabled: bool) -> None:
        super().setEnabled(enabled)
        self._line_edit.setEnabled(enabled)
        self._cal_btn.setEnabled(enabled)

    def _on_text_edited(self) -> None:
        """Validate and apply typed date."""
        text = self._line_edit.text().strip()
        if not text:
            self._current_date = QDate(self._minimum_date)
            self.dateChanged.emit()
            return

        date = QDate.fromString(text, "yyyy-MM-dd")
        if date.isValid() and date >= self._minimum_date and date <= self._maximum_date:
            self._current_date = date
            self.dateChanged.emit()
        else:
            # Try without dashes (20240315)
            date = QDate.fromString(text, "yyyyMMdd")
            if date.isValid() and date >= self._minimum_date and date <= self._maximum_date:
                self._current_date = date
                self._line_edit.setText(date.toString("yyyy-MM-dd"))
                self.dateChanged.emit()

    def _show_calendar(self) -> None:
        """Show calendar popup below the widget."""
        menu = QMenu(self)
        calendar = QCalendarWidget()
        calendar.setNavigationBarVisible(True)
        calendar.setHorizontalHeaderFormat(QCalendarWidget.HorizontalHeaderFormat.ShortDayNames)
        calendar.setVerticalHeaderFormat(QCalendarWidget.VerticalHeaderFormat.NoVerticalHeader)
        calendar.setMinimumDate(self._minimum_date)
        calendar.setMaximumDate(self._maximum_date)
        if self._current_date.isValid() and self._current_date != self._minimum_date:
            calendar.setSelectedDate(self._current_date)
        else:
            calendar.setSelectedDate(QDate.currentDate())

        action = QWidgetAction(menu)
        action.setDefaultWidget(calendar)
        menu.addAction(action)

        def on_date_selected(date):
            self._current_date = date
            self._line_edit.setText(date.toString("yyyy-MM-dd"))
            self.dateChanged.emit()
            menu.close()

        calendar.clicked.connect(on_date_selected)
        menu.exec(self._cal_btn.mapToGlobal(self._cal_btn.rect().bottomLeft()))


class BatteryInfoWidget(QGroupBox):
    """Reusable battery information widget with presets."""

    # Signal emitted when any battery info field changes
    settings_changed = Signal()
    # Signal emitted when a preset is saved or deleted (so other panels can reload)
    preset_list_changed = Signal()

    def __init__(self, title: str = "Battery Info", fixed_width: int = 430):
        super().__init__(title)
        self.setFixedWidth(fixed_width)

        self._loading = False  # Flag to prevent signal emission during programmatic updates
        self._inputs_enabled = True

        self._create_ui()

    def _create_ui(self):
        """Create the battery info UI."""
        info_main_layout = QVBoxLayout(self)

        # Presets row: category, then the presets of that category
        presets_layout = QHBoxLayout()
        self.category_combo = QComboBox()
        self.category_combo.setToolTip("Preset category")
        self.category_combo.currentIndexChanged.connect(self._on_category_changed)
        presets_layout.addWidget(self.category_combo)
        self.presets_combo = QComboBox()
        self.presets_combo.setToolTip("Battery preset")
        self.presets_combo.setSizePolicy(
            self.presets_combo.sizePolicy().horizontalPolicy(),
            self.presets_combo.sizePolicy().verticalPolicy()
        )
        presets_layout.addWidget(self.presets_combo, 1)  # Stretch to fill

        self.save_preset_btn = QPushButton("Save")
        self.save_preset_btn.setMaximumWidth(50)
        presets_layout.addWidget(self.save_preset_btn)

        self.delete_preset_btn = QPushButton("Delete")
        self.delete_preset_btn.setMaximumWidth(50)
        self.delete_preset_btn.setEnabled(False)
        presets_layout.addWidget(self.delete_preset_btn)
        info_main_layout.addLayout(presets_layout)

        # Sub-panel for battery specs (outlined, no label)
        specs_group = QGroupBox()
        info_layout = QFormLayout(specs_group)
        info_layout.setContentsMargins(6, 6, 6, 6)
        info_layout.setVerticalSpacing(4)

        self.battery_name_edit = QLineEdit()
        self.battery_name_edit.setPlaceholderText("e.g., INR18650-30Q")
        name_layout = QHBoxLayout()
        name_layout.addWidget(self.battery_name_edit)
        self.icon_label = QLabel()
        self.icon_label.setFixedSize(40, 22)
        name_layout.addWidget(self.icon_label)
        info_layout.addRow("Name", name_layout)

        manufacturer_layout = QHBoxLayout()
        self.manufacturer_edit = EditableCombo(MANUFACTURERS, "Select")
        manufacturer_layout.addWidget(self.manufacturer_edit, 3)
        manufacturer_layout.addWidget(QLabel("OEM"))
        self.oem_equiv_edit = QLineEdit()
        self.oem_equiv_edit.setPlaceholderText("e.g., 30Q")
        self.oem_equiv_edit.setToolTip("OEM equivalent")
        manufacturer_layout.addWidget(self.oem_equiv_edit, 2)
        info_layout.addRow(_label("Maker", "Manufacturer"), manufacturer_layout)

        voltage_tech_layout = QHBoxLayout()
        self.rated_voltage_spin = QDoubleSpinBox()
        self.rated_voltage_spin.setRange(0.0, 100.0)
        self.rated_voltage_spin.setDecimals(2)
        self.rated_voltage_spin.setValue(3.7)
        self.rated_voltage_spin.setSuffix(" V")
        voltage_tech_layout.addWidget(self.rated_voltage_spin)

        self.series_combo = QComboBox()
        self.series_combo.addItem("Custom", 0)
        for n in range(1, MAX_SERIES_CELLS + 1):
            self.series_combo.addItem(f"{n}S", n)
        self.series_combo.setToolTip("Cells in series; sets Rated Voltage from the technology's nominal cell voltage")
        voltage_tech_layout.addWidget(self.series_combo)

        self.technology_combo = QComboBox()
        self.technology_combo.addItems(["Li-Ion", "LiPo", "NiMH", "NiCd", "LiFePO4", "Lead Acid"])
        self.technology_combo.setToolTip("Battery chemistry/technology")
        voltage_tech_layout.addWidget(self.technology_combo)
        info_layout.addRow(_label("Voltage", "Rated voltage, cells in series, technology"), voltage_tech_layout)

        capacity_layout = QHBoxLayout()
        self.nominal_capacity_spin = QSpinBox()
        self.nominal_capacity_spin.setRange(0, 100000)
        self.nominal_capacity_spin.setValue(0)  # 0 = not set
        self.nominal_capacity_spin.setSuffix(" mAh")
        self.nominal_capacity_spin.setSpecialValueText("– mAh")
        capacity_layout.addWidget(self.nominal_capacity_spin)
        self.estimate_btn = QToolButton()
        self.estimate_btn.setText("Est.")
        self.estimate_btn.setToolTip(
            "Conservative capacity estimate of a LiPo pouch cell from its size (L x W x T), "
            "for cells with an unreadable label. Gives roughly 70-80 % of a typical cell.")
        self.estimate_btn.clicked.connect(self._estimate_capacity)
        capacity_layout.addWidget(self.estimate_btn)

        self.nominal_energy_spin = QDoubleSpinBox()
        self.nominal_energy_spin.setRange(0.0, 1000.0)
        self.nominal_energy_spin.setDecimals(2)
        self.nominal_energy_spin.setValue(0.0)  # 0 = not set
        self.nominal_energy_spin.setSuffix(" Wh")
        self.nominal_energy_spin.setSpecialValueText("– Wh")
        self.nominal_energy_spin.setButtonSymbols(QDoubleSpinBox.NoButtons)
        self.nominal_capacity_spin.setToolTip("Nominal capacity")
        self.nominal_capacity_spin.setButtonSymbols(QSpinBox.NoButtons)
        self.nominal_energy_spin.setToolTip("Nominal energy")
        capacity_layout.addWidget(self.nominal_energy_spin)

        # Maximum continuous discharge current from the datasheet; 0 = unknown
        self.max_discharge_spin = MaxDischargeSpinBox(lambda: self.nominal_capacity_spin.value())
        self.max_discharge_spin.setRange(0.0, 1000.0)
        self.max_discharge_spin.setDecimals(2)
        self.max_discharge_spin.setButtonSymbols(QDoubleSpinBox.NoButtons)
        self.max_discharge_spin.setPrefix("max ")
        self.max_discharge_spin.setSuffix(" A")
        self.max_discharge_spin.setSpecialValueText("max –")
        self.max_discharge_spin.setToolTip(
            "Maximum continuous discharge current (datasheet). Enter amps, or a C rating such as "
            "\"15C\" (converted with the capacity). Tests above it are not started; "
            "when unset, the limit is 2C for load sweeps and 1C for capacity tests.")
        capacity_layout.addWidget(self.max_discharge_spin)
        info_layout.addRow("Capacity", capacity_layout)

        # Physical size; 0 = not set. Cylindrical cells: width = thickness = diameter
        size_layout = QHBoxLayout()
        self.dimension_spins = {}
        for key, label in (("length", "L"), ("width", "W"), ("thickness", "T")):
            spin = QDoubleSpinBox()
            spin.setRange(0.0, 999.9)
            spin.setDecimals(1)
            spin.setPrefix(f"{label} ")
            spin.setSpecialValueText(f"{label} –")
            spin.setToolTip({"length": "Length (mm)", "width": "Width or diameter (mm)",
                             "thickness": "Thickness or diameter (mm)"}[key])
            size_layout.addWidget(spin)
            self.dimension_spins[key] = spin
        info_layout.addRow(_label("Size", "Length x width x thickness in mm"), size_layout)

        info_main_layout.addWidget(specs_group)

        # Instance fields (SN, date, color, notes) share the same form
        instance_layout = info_layout

        self.manufactured_date_edit = DateLineEdit()
        self.manufactured_date_edit.setMinimumDate(QDate(2000, 1, 1))
        self.manufactured_date_edit.setMaximumDate(QDate.currentDate())
        self.manufactured_date_edit.setDate(QDate(2000, 1, 1))  # Start with minimum date (unset)

        # Serial Number and Manufactured date on same row
        sn_manuf_layout = QHBoxLayout()
        self.serial_number_edit = QLineEdit()
        self.serial_number_edit.setPlaceholderText("Serial #")
        sn_manuf_layout.addWidget(self.serial_number_edit)
        sn_manuf_layout.addWidget(QLabel("Manuf"))
        sn_manuf_layout.addWidget(self.manufactured_date_edit)
        instance_layout.addRow("SN", sn_manuf_layout)

        self.color_edit = EditableCombo(
            [(_color_icon(code), name) for name, code in COLORS.items()],
            "Color",
        )
        color_layout = QHBoxLayout()
        color_layout.addWidget(self.color_edit, 5)
        self.connector_edit = EditableCombo(CONNECTORS, "Connector")
        self.connector_edit.setToolTip("Connector or terminals (select or type)")
        color_layout.addWidget(self.connector_edit, 4)
        self.protected_check = QCheckBox("Protected")
        self.protected_check.setToolTip(PROTECTED_TOOLTIP)
        color_layout.addWidget(self.protected_check)
        instance_layout.addRow(_label("Color", "Wrap color, connector, protection board"), color_layout)

        self.notes_edit = QTextEdit()
        self.notes_edit.setMaximumHeight(44)
        self.notes_edit.setPlaceholderText("Notes...")
        instance_layout.addRow(self.notes_edit)


        # Connect signals for change tracking
        self._connect_change_signals()
        self._update_icon()

        # Keep the series selector and rated voltage in sync
        self.series_combo.activated.connect(self._on_series_selected)
        self.technology_combo.currentIndexChanged.connect(self._on_technology_changed)
        self.rated_voltage_spin.valueChanged.connect(self._on_voltage_changed)
        self._sync_series_from_voltage()

    def _on_series_selected(self) -> None:
        """User picked nS: set rated voltage to n x nominal cell voltage."""
        self._series_explicit = bool(self.series_combo.currentData())
        self._apply_series_voltage()

    def _apply_series_voltage(self) -> None:
        cells = self.series_combo.currentData()
        nominal = NOMINAL_CELL_V.get(self.technology_combo.currentText())
        if cells and nominal:
            self._setting_voltage = True
            try:
                self.rated_voltage_spin.setValue(round(cells * nominal, 2))
            finally:
                self._setting_voltage = False

    def _on_technology_changed(self) -> None:
        """Technology changed: rescale the voltage only if the user picked nS.

        A typed-in or loaded voltage (e.g. 7.2 V shown as 2S) is kept as is.
        """
        if not self._loading and getattr(self, "_series_explicit", False) and self.series_combo.currentData():
            self._apply_series_voltage()
        else:
            self._sync_series_from_voltage()

    def _on_voltage_changed(self) -> None:
        if not getattr(self, "_setting_voltage", False):
            self._series_explicit = False  # Voltage typed in or loaded
        self._sync_series_from_voltage()
        self._update_energy()

    def _estimate_capacity(self) -> None:
        """Set a conservative capacity estimate from the dimensions (LiPo pouch cells)."""
        dims = self._get_dimensions() or {}
        cells = self.series_combo.currentData() or 1
        estimate = estimate_pouch_capacity_mah(dims.get("length"), dims.get("width"), dims.get("thickness"),
                                               self.rated_voltage_spin.value() / cells)
        if not estimate:
            return
        self.nominal_capacity_spin.setValue(int(estimate // 10 * 10))  # Round down to 10 mAh
        note = "Capacity estimated from size (conservative)."
        if note not in self.notes_edit.toPlainText():
            text = self.notes_edit.toPlainText().strip()
            self.notes_edit.setPlainText(f"{text} {note}".strip())

    def _update_estimate_button(self, info: dict, shape: str) -> None:
        """Estimate only for LiPo pouch cells with all three dimensions set."""
        dims = info.get("dimensions_mm") or {}
        usable = (shape == POUCH and info.get("technology") == "LiPo"
                  and all(dims.get(k) for k in ("length", "width", "thickness")))
        self.estimate_btn.setEnabled(usable and self._inputs_enabled)

    def _on_capacity_edited(self) -> None:
        """Capacity changed by hand: values tied to the previous battery no longer apply."""
        if self._loading:
            return
        # The max discharge current belongs to a specific cell (e.g. 20 A of a 25R preset)
        # and must not carry over to a different battery
        if self.max_discharge_spin.value() > 0:
            self.max_discharge_spin.setValue(0.0)
        self._update_energy()

    def _update_energy(self) -> None:
        """Keep the nominal energy consistent with capacity x rated voltage when edited by hand."""
        if self._loading:
            return
        capacity = self.nominal_capacity_spin.value()
        voltage = self.rated_voltage_spin.value()
        self.nominal_energy_spin.setValue(round(capacity * voltage / 1000, 2) if capacity and voltage else 0.0)

    def _sync_series_from_voltage(self) -> None:
        """Show nS if rated voltage matches n x nominal cell voltage, else Custom."""
        nominal = NOMINAL_CELL_V.get(self.technology_combo.currentText())
        voltage = self.rated_voltage_spin.value()
        index = 0
        if nominal and voltage > 0:
            cells = round(voltage / nominal)
            if 1 <= cells <= MAX_SERIES_CELLS and abs(voltage - cells * nominal) <= SERIES_TOLERANCE * cells * nominal:
                index = cells
        self.series_combo.setCurrentIndex(index)

    def _connect_change_signals(self):
        """Connect all input widgets to emit settings_changed signal."""
        self.presets_combo.currentIndexChanged.connect(lambda: self._emit_changed())
        self.battery_name_edit.textChanged.connect(lambda: self._emit_changed())
        self.manufacturer_edit.textChanged.connect(lambda: self._emit_changed())
        self.serial_number_edit.textChanged.connect(lambda: self._emit_changed())
        self.color_edit.textChanged.connect(lambda: self._emit_changed())
        self.protected_check.toggled.connect(lambda: self._emit_changed())
        self.connector_edit.textChanged.connect(lambda: self._emit_changed())
        self.oem_equiv_edit.textChanged.connect(lambda: self._emit_changed())
        self.manufactured_date_edit.dateChanged.connect(lambda: self._emit_changed())
        self.rated_voltage_spin.valueChanged.connect(lambda: self._emit_changed())
        self.technology_combo.currentIndexChanged.connect(lambda: self._emit_changed())
        self.nominal_capacity_spin.valueChanged.connect(self._on_capacity_edited)
        self.nominal_capacity_spin.valueChanged.connect(self.max_discharge_spin.update_suffix)
        self.nominal_capacity_spin.valueChanged.connect(lambda: self._emit_changed())
        self.nominal_energy_spin.valueChanged.connect(lambda: self._emit_changed())
        for spin in self.dimension_spins.values():
            spin.valueChanged.connect(lambda: self._emit_changed())
        self.max_discharge_spin.valueChanged.connect(lambda: self._emit_changed())
        self.notes_edit.textChanged.connect(lambda: self._emit_changed())

    def _update_icon(self) -> None:
        """Redraw the battery type icon and flag an impossible capacity."""
        info = self.get_battery_info()
        category = self.category_combo.currentText() if self.presets_combo.currentText() else None
        shape = battery_shape(info, category)
        applicable = (shape in (CYLINDER, POUCH) and category != "RC LiPo"
                      and info.get("technology") in PROTECTABLE_TECHNOLOGIES)
        if applicable != getattr(self, "_protection_applicable", True):
            self._protection_applicable = applicable
            info = self.get_battery_info()  # "protected" depends on it
        self.protected_check.setEnabled(applicable and self._inputs_enabled)
        self._update_estimate_button(info, shape)
        self.protected_check.setToolTip(PROTECTED_TOOLTIP if applicable else
                                        "Not applicable: only lithium cylindrical or pouch cells "
                                        "can have their own protection board")
        warning = capacity_warning(info)
        self.nominal_capacity_spin.setStyleSheet("QSpinBox { background: #f9a825; color: black; }" if warning else "")
        self.nominal_capacity_spin.setToolTip(warning or "Nominal capacity")
        color = COLORS.get(info.get("color", "").title(), info.get("color", ""))
        self.icon_label.setPixmap(battery_pixmap(shape, color, protected=info.get("protected", False)))
        self.icon_label.setToolTip({"cylinder": "Cylindrical cell", "aa": "AA/AAA cell",
                                    "pouch": "Pouch cell", "pack": "Battery pack", "coin": "Coin cell",
                                    "sla": "Lead acid battery", "9v": "9V battery"}[shape])

    def _emit_changed(self):
        """Emit settings_changed signal if not currently loading."""
        if self._loading:
            return  # set_battery_info updates the icon once at the end
        self._update_icon()
        if not self._loading:
            self.settings_changed.emit()

    def set_inputs_enabled(self, enabled: bool) -> None:
        """Enable or disable all input widgets."""
        self.category_combo.setEnabled(enabled)
        self.presets_combo.setEnabled(enabled)
        self.save_preset_btn.setEnabled(enabled)
        self.delete_preset_btn.setEnabled(enabled)
        self.battery_name_edit.setEnabled(enabled)
        self.manufacturer_edit.setEnabled(enabled)
        self.oem_equiv_edit.setEnabled(enabled)
        self.rated_voltage_spin.setEnabled(enabled)
        self.technology_combo.setEnabled(enabled)
        self.series_combo.setEnabled(enabled)
        self.nominal_capacity_spin.setEnabled(enabled)
        self.nominal_energy_spin.setEnabled(enabled)
        for spin in self.dimension_spins.values():
            spin.setEnabled(enabled)
        self.max_discharge_spin.setEnabled(enabled)
        self.manufactured_date_edit.setEnabled(enabled)
        self.serial_number_edit.setEnabled(enabled)
        self.color_edit.setEnabled(enabled)
        self.connector_edit.setEnabled(enabled)
        self._update_icon()  # Also re-evaluates the estimate button and Protected
        self._inputs_enabled = enabled
        self.protected_check.setEnabled(enabled and getattr(self, "_protection_applicable", True))
        self.notes_edit.setEnabled(enabled)

    def get_battery_info(self) -> dict:
        """Get battery info as a dictionary."""
        # Get manufactured date, return None if it's the minimum date (unset)
        manufactured_date = self.manufactured_date_edit.date()
        if manufactured_date == QDate(2000, 1, 1):
            manufactured_str = None
        else:
            manufactured_str = manufactured_date.toString("yyyy-MM-dd")

        return {
            "name": self.battery_name_edit.text(),
            "manufacturer": self.manufacturer_edit.text(),
            "serial_number": self.serial_number_edit.text(),
            "color": self.color_edit.text(),
            "connector": self.connector_edit.text(),
            # Only meaningful for lithium cells that can have a protection board
            "protected": self.protected_check.isChecked() and getattr(self, "_protection_applicable", True),
            "oem_equivalent": self.oem_equiv_edit.text(),
            "manufactured": manufactured_str,
            "rated_voltage": self.rated_voltage_spin.value(),
            "technology": self.technology_combo.currentText(),
            "nominal_capacity_mah": self.nominal_capacity_spin.value(),
            "nominal_energy_wh": self.nominal_energy_spin.value(),
            "dimensions_mm": self._get_dimensions(),
            "max_discharge_a": self.max_discharge_spin.value() or None,
            "notes": self.notes_edit.toPlainText(),
        }

    # --- Preset categories -------------------------------------------------

    def set_preset_groups(self, groups: list) -> None:
        """Set presets as [(category, [preset names])]; keeps the current selection."""
        current = self.presets_combo.currentText()
        category = self.category_combo.currentText()
        self._preset_groups = [(cat, list(names)) for cat, names in groups if names]
        self.category_combo.blockSignals(True)
        self.category_combo.clear()
        for cat, _ in self._preset_groups:
            self.category_combo.addItem(cat)
        index = self.category_combo.findText(category)
        self.category_combo.setCurrentIndex(index if index >= 0 else 0)
        self.category_combo.blockSignals(False)
        self.presets_combo.blockSignals(True)
        self._fill_presets()
        self.presets_combo.blockSignals(False)
        if current and not self.select_preset(current):
            # Selected preset no longer exists (e.g. deleted): clear it and tell the panel
            self.presets_combo.setCurrentIndex(0)
            self.presets_combo.currentIndexChanged.emit(0)

    def _fill_presets(self) -> None:
        """Show the presets of the selected category."""
        names = dict(getattr(self, "_preset_groups", [])).get(self.category_combo.currentText(), [])
        self.presets_combo.clear()
        self.presets_combo.addItem("")  # Empty option
        self.presets_combo.addItems(names)

    def _on_category_changed(self) -> None:
        self._fill_presets()
        self._emit_changed()  # Save the category to the session and sync the other panel

    def clear_preset(self, category: Optional[str] = None) -> None:
        """Select no preset (optionally showing the given category), without signals."""
        combos = (self.category_combo, self.presets_combo)
        for combo in combos:
            combo.blockSignals(True)
        try:
            if category and self.category_combo.findText(category) >= 0:
                self.category_combo.setCurrentIndex(self.category_combo.findText(category))
            self._fill_presets()
            self.presets_combo.setCurrentIndex(0)
        finally:
            for combo in combos:
                combo.blockSignals(False)
        self._update_icon()

    def select_preset(self, name: str, notify: bool = False) -> bool:
        """Select a preset by name, switching category if needed.

        With notify=False no selection signals are emitted.
        Returns False if no preset of that name exists.
        """
        for cat, names in getattr(self, "_preset_groups", []):
            if name in names:
                break
        else:
            return False
        combos = (self.category_combo, self.presets_combo)
        if not notify:
            for combo in combos:
                combo.blockSignals(True)
        try:
            if self.category_combo.currentText() != cat:
                self.category_combo.setCurrentIndex(self.category_combo.findText(cat))
                if not notify:
                    self._fill_presets()
            index = self.presets_combo.findText(name)
            if notify and index == self.presets_combo.currentIndex():
                # Same item again (e.g. preset overwritten): still notify the panel
                self.presets_combo.currentIndexChanged.emit(index)
            else:
                self.presets_combo.setCurrentIndex(index)
        finally:
            if not notify:
                for combo in combos:
                    combo.blockSignals(False)
        self._update_icon()
        return True

    def _get_dimensions(self) -> Optional[dict]:
        """Dimensions in mm, or None when none is set."""
        dims = {key: spin.value() for key, spin in self.dimension_spins.items()}
        return dims if any(dims.values()) else None

    def set_battery_info(self, info: dict):
        """Set battery info from a dictionary.

        Args:
            info: Dictionary containing battery information
        """
        # Set loading flag to prevent signal emission
        was_loading = self._loading
        self._loading = True

        try:
            # Always set fields - use empty string if not in dict
            self.battery_name_edit.setText(info.get("name", ""))
            self.manufacturer_edit.setText(info.get("manufacturer", ""))
            self.serial_number_edit.setText(info.get("serial_number", ""))
            self.color_edit.setText(info.get("color", ""))
            self.connector_edit.setText(info.get("connector", ""))
            self.protected_check.setChecked(bool(info.get("protected", False)))
            self.oem_equiv_edit.setText(info.get("oem_equivalent", ""))

            # Handle manufactured date
            if "manufactured" in info and info["manufactured"]:
                try:
                    date = QDate.fromString(info["manufactured"], "yyyy-MM-dd")
                    if date.isValid():
                        self.manufactured_date_edit.setDate(date)
                    else:
                        # Set to minimum date (unset)
                        self.manufactured_date_edit.setDate(QDate(2000, 1, 1))
                except:
                    self.manufactured_date_edit.setDate(QDate(2000, 1, 1))
            elif "serial_number" in info and info["serial_number"]:
                # Backwards compatibility: Try to parse old serial_number field as a date
                # (Old data used serial_number to store manufactured date)
                try:
                    # Try common date formats
                    for fmt in ["yyyy-MM-dd", "MM/dd/yyyy", "dd-MM-yyyy", "yyyyMMdd"]:
                        date = QDate.fromString(info["serial_number"], fmt)
                        if date.isValid():
                            self.manufactured_date_edit.setDate(date)
                            break
                    else:
                        # Couldn't parse as date, set to minimum (unset)
                        self.manufactured_date_edit.setDate(QDate(2000, 1, 1))
                except:
                    self.manufactured_date_edit.setDate(QDate(2000, 1, 1))
            else:
                # No date info, set to minimum (unset)
                self.manufactured_date_edit.setDate(QDate(2000, 1, 1))

            # Rated voltage - default to 3.7V if missing
            self.rated_voltage_spin.setValue(info.get("rated_voltage", 3.7))

            # Technology - default to Li-Ion (index 0) if missing
            if "technology" in info:
                index = self.technology_combo.findText(info["technology"])
                if index >= 0:
                    self.technology_combo.setCurrentIndex(index)
                else:
                    self.technology_combo.setCurrentIndex(0)  # Default to Li-Ion
            else:
                self.technology_combo.setCurrentIndex(0)  # Default to Li-Ion

            # Handle both formats for backwards compatibility with preset files
            # Not set (0) if missing: a made-up default would loosen the current limits
            if "nominal_capacity_mah" in info:
                self.nominal_capacity_spin.setValue(info["nominal_capacity_mah"] or 0)
            elif "nominal_capacity" in info:
                self.nominal_capacity_spin.setValue(info["nominal_capacity"] or 0)
            else:
                self.nominal_capacity_spin.setValue(0)

            if "nominal_energy_wh" in info:
                self.nominal_energy_spin.setValue(info["nominal_energy_wh"] or 0.0)
            elif "nominal_energy" in info:
                self.nominal_energy_spin.setValue(info["nominal_energy"] or 0.0)
            else:
                self.nominal_energy_spin.setValue(0.0)

            # Notes - clear if missing
            self.notes_edit.setPlainText(info.get("notes", ""))

            self.max_discharge_spin.setValue(info.get("max_discharge_a") or 0.0)

            dimensions = info.get("dimensions_mm") or {}
            for key, spin in self.dimension_spins.items():
                spin.setValue(dimensions.get(key) or 0.0)
        finally:
            self._loading = was_loading
            self._update_icon()
