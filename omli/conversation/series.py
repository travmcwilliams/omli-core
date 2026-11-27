"""Load a labelled daily series from a producer's CSV output (generic, stdlib only).

A producer (a participant's subprocess) writes a CSV; this reads two named columns out of
it as `(date, value)` points for the verification gate. It knows nothing about what the
columns mean — the column names come from the conversation pack (Primitive 1).
"""

from __future__ import annotations

import csv
from pathlib import Path
from typing import List, Tuple

Point = Tuple[str, float]


def load_series(path: str | Path, *, date_col: str, value_col: str) -> List[Point]:
    """Read `(date, value)` points from `path`, skipping rows with a missing/non-numeric
    value. Raises FileNotFoundError if the producer wrote nothing (the caller gates on it).
    """
    points: List[Point] = []
    with Path(path).open(newline="", encoding="utf-8") as fh:
        reader = csv.DictReader(fh)
        if reader.fieldnames is None:
            return points
        if date_col not in reader.fieldnames or value_col not in reader.fieldnames:
            raise ValueError(
                f"{path}: expected columns {date_col!r} and {value_col!r}, "
                f"found {reader.fieldnames}"
            )
        for row in reader:
            raw_date = row.get(date_col)
            raw_val = row.get(value_col)
            if not raw_date or raw_val in (None, ""):
                continue
            try:
                value = float(raw_val)
            except (TypeError, ValueError):
                continue
            points.append((str(raw_date), value))
    return points
