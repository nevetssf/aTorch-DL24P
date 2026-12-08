"""Grading of cells and matching them into packs, from their saved tests (Battery History).

Each cell (by serial number) is described by its latest capacity to the cutoff and its
latest reliable resistance (both at 25 °C when the probe was on the battery). Cells
in a series pack should have about the same capacity and resistance: the weakest cell
limits the pack and is stressed the most.

Grades by state of health: A >= 90 %, B >= 80 %, C below (worn out); "?" without a
capacity test. A resistance far above the batch's median is flagged.

Matching (a heuristic): groups of consecutive cells in capacity order with the least
capacity spread (optimal for the capacity alone), then improved by swapping cells
between the groups and with unused cells while the combined spread of capacity and
resistance falls. Capacities are only comparable at about the same test current:
cells tested at different currents are reported.
"""

import itertools
import statistics
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

from .battery_history import TestRecord

GRADE_A_SOH = 90.0
GRADE_B_SOH = 80.0
HIGH_RESISTANCE_FACTOR = 1.5  # Flag a resistance above this times the batch median
# Spreads above these are shown as poor matches (typical matching targets are tighter)
MAX_CAPACITY_SPREAD_PCT = 3.0
MAX_RESISTANCE_SPREAD_PCT = 15.0
RESISTANCE_WEIGHT = 0.5  # Weight of the resistance spread against the capacity spread
# Test currents differing by more than this fraction give capacities that are not comparable
CURRENT_TOLERANCE_FRACTION = 0.1
MAX_SWAP_ROUNDS = 50


@dataclass
class Cell:
    serial: str
    name: str
    capacity_mah: Optional[float] = None
    soh_pct: Optional[float] = None
    resistance_mohm: Optional[float] = None
    high_resistance: bool = False
    test_current_a: Optional[float] = None  # Current of the capacity test

    @property
    def grade(self) -> str:
        if self.soh_pct is None:
            return "?"
        if self.soh_pct >= GRADE_A_SOH:
            return "A"
        return "B" if self.soh_pct >= GRADE_B_SOH else "C"


def cells_from_records(groups: Dict[str, List[TestRecord]]) -> List[Cell]:
    """One cell per serial with its latest capacity and resistance (records oldest first)."""
    cells = []
    for serial, records in groups.items():
        names = [r.name for r in records if r.name]
        cell = Cell(serial, names[-1] if names else "")
        for record in records:
            if record.capacity_mah is not None:
                cell.capacity_mah, cell.soh_pct = record.capacity_mah, record.soh_pct
                cell.test_current_a = record.test_current_a
            if record.resistance_mohm is not None:
                cell.resistance_mohm = record.resistance_mohm
        cells.append(cell)
    flag_high_resistance(cells)
    return cells


def flag_high_resistance(cells: List[Cell]) -> None:
    values = [c.resistance_mohm for c in cells if c.resistance_mohm is not None]
    median = statistics.median(values) if len(values) >= 3 else None
    for cell in cells:
        cell.high_resistance = (median is not None and cell.resistance_mohm is not None
                                and cell.resistance_mohm > HIGH_RESISTANCE_FACTOR * median)


def spread_pct(values: List[float]) -> Optional[float]:
    """(max - min) / mean in %: 0 for one value, None without values or with a mean <= 0."""
    values = [v for v in values if v is not None]
    if len(values) < 2:
        return 0.0 if values else None
    mean = sum(values) / len(values)
    return 100.0 * (max(values) - min(values)) / mean if mean > 0 else None


@dataclass
class Group:
    cells: List[Cell] = field(default_factory=list)

    @property
    def capacity_spread_pct(self) -> Optional[float]:
        return spread_pct([c.capacity_mah for c in self.cells])

    @property
    def resistance_spread_pct(self) -> Optional[float]:
        known = [c.resistance_mohm for c in self.cells if c.resistance_mohm is not None]
        return spread_pct(known) if len(known) == len(self.cells) else None

    @property
    def capacity_mah(self) -> float:
        """A series pack has the capacity of its weakest cell."""
        return min(c.capacity_mah for c in self.cells)

    @property
    def good_match(self) -> bool:
        cap = self.capacity_spread_pct
        res = self.resistance_spread_pct
        return (cap is not None and cap <= MAX_CAPACITY_SPREAD_PCT
                and (res is None or res <= MAX_RESISTANCE_SPREAD_PCT))


def _cost(cells: List[Cell]) -> float:
    capacity = spread_pct([c.capacity_mah for c in cells])
    if capacity is None:
        return float("inf")  # Degenerate data never counts as a perfect match
    cost = capacity
    resistances = [c.resistance_mohm for c in cells if c.resistance_mohm is not None]
    if len(resistances) == len(cells):
        resistance = spread_pct(resistances)
        cost += float("inf") if resistance is None else RESISTANCE_WEIGHT * resistance
    return cost


def left_out_reason(cell: Cell) -> Optional[str]:
    """Why a cell does not take part in matching, None if it does."""
    if cell.capacity_mah is None:
        return "no capacity test"
    if cell.soh_pct is None:
        return "no nominal capacity (health unknown)"
    if cell.grade == "C":
        return "worn out"
    if cell.high_resistance:
        return "high resistance"
    return None


def mixed_currents(cells: List[Cell]) -> bool:
    """True if the capacities were measured at clearly different currents (not comparable)."""
    currents = [c.test_current_a for c in cells if c.test_current_a]
    return bool(currents) and max(currents) > min(currents) * (1 + CURRENT_TOLERANCE_FRACTION)


def _improve(groups: List[List[Cell]], spare: List[Cell]) -> None:
    """Swap cells between groups (and with unused cells) while the total cost falls."""
    for _ in range(MAX_SWAP_ROUNDS):
        improved = False
        for a, b in itertools.combinations(range(len(groups)), 2):
            for i, j in itertools.product(range(len(groups[a])), range(len(groups[b]))):
                before = _cost(groups[a]) + _cost(groups[b])
                groups[a][i], groups[b][j] = groups[b][j], groups[a][i]
                if _cost(groups[a]) + _cost(groups[b]) < before - 1e-9:
                    improved = True
                else:
                    groups[a][i], groups[b][j] = groups[b][j], groups[a][i]
        for a in range(len(groups)):
            for i, s in itertools.product(range(len(groups[a])), range(len(spare))):
                before = _cost(groups[a])
                groups[a][i], spare[s] = spare[s], groups[a][i]
                if _cost(groups[a]) < before - 1e-9:
                    improved = True
                else:
                    groups[a][i], spare[s] = spare[s], groups[a][i]
        if not improved:
            return


def match(cells: List[Cell], size: int, count: Optional[int] = None) -> List[Group]:
    """Up to `count` groups of `size` cells (as many as possible by default) with the least spread.

    Only cells with a capacity take part; worn-out cells (grade C) and high-resistance
    cells are left out. Groups are consecutive in capacity order (optimal for the spread).
    """
    usable = sorted((c for c in cells if left_out_reason(c) is None), key=lambda c: -c.capacity_mah)
    if size < 1:
        return []
    groups_max = len(usable) // size if count is None else min(count, len(usable) // size)
    if groups_max <= 0:
        return []
    n = len(usable)
    inf = float("inf")
    # best[i][k]: least cost choosing k groups among the first i cells; choice[i][k] for the path
    best = [[inf] * (groups_max + 1) for _ in range(n + 1)]
    take = [[False] * (groups_max + 1) for _ in range(n + 1)]
    for i in range(n + 1):
        best[i][0] = 0.0
    for i in range(1, n + 1):
        for k in range(1, groups_max + 1):
            best[i][k] = best[i - 1][k]  # Cell i-1 left out
            if i >= size and best[i - size][k - 1] < inf:
                cost = best[i - size][k - 1] + _cost(usable[i - size:i])
                if cost < best[i][k]:
                    best[i][k] = cost
                    take[i][k] = True
    chosen = []
    i, k = n, groups_max
    while k > 0 and i > 0:
        if take[i][k]:
            chosen.append(list(usable[i - size:i]))
            i, k = i - size, k - 1
        else:
            i -= 1
    used = {id(c) for group in chosen for c in group}
    spare = [c for c in usable if id(c) not in used]
    _improve(chosen, spare)  # Resistance can make non-consecutive groups better
    return sorted((Group(g) for g in chosen), key=lambda g: -g.capacity_mah)
