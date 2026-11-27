"""Append-only spend ledger (Primitive 4).

One JSON line per run. Lines are never rewritten, never deduplicated, never compacted —
a correction is a new line, so the record of what was believed at the time survives. That
is the property that makes the ledger usable as evidence: "could a malicious or
hallucinating agent cover its tracks?" must stay answerable with no.

Cost totals are derived by folding the file, not stored in a field that could drift out
of step with the lines it summarises (the same reason the artifact chain has no status
field).
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator, Mapping, Optional


@dataclass(frozen=True)
class Totals:
    runs: int
    images: int
    measured_usd: float
    #: Runs whose actual cost could not be measured — their true spend is NOT in
    #: `measured_usd`, so a total is always reported alongside this count.
    unmeasured_runs: int
    estimated_usd_of_unmeasured: float

    @property
    def worst_case_usd(self) -> float:
        """Measured spend plus the best guess for runs we could not measure."""
        return self.measured_usd + self.estimated_usd_of_unmeasured


def append(path: str | Path, row: Mapping[str, Any]) -> Path:
    """Append one run record. Creates the parent directory on first use.

    The write is line-atomic: the row is serialised fully before the file is opened, so
    a serialisation error cannot leave a half-written line behind.
    """
    line = json.dumps(row, ensure_ascii=False, sort_keys=True, default=str)
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with open(target, "a", encoding="utf-8", newline="\n") as handle:
        handle.write(line + "\n")
        handle.flush()
        os.fsync(handle.fileno())  # spend records survive a crash
    return target


def read(path: str | Path) -> Iterator[dict]:
    """Yield every well-formed row. A corrupt line is skipped, never guessed at."""
    target = Path(path)
    if not target.exists():
        return
    with open(target, "r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(row, dict):
                yield row


def totals(path: str | Path) -> Totals:
    """Fold the ledger into a spend summary. Derived, never stored."""
    runs = images = unmeasured = 0
    measured_usd = 0.0
    unmeasured_est = 0.0
    for row in read(path):
        runs += 1
        actual = row.get("actual") or {}
        est = row.get("estimate") or {}
        # `or` would be wrong here: a measured ZERO images (every request rejected) is a
        # real count, not a missing one, and must not fall through to the estimate.
        count = actual.get("images")
        if count is None:
            count = est.get("images")
        images += int(count or 0)
        usd = actual.get("usd")
        if actual.get("measured") and isinstance(usd, (int, float)):
            measured_usd += float(usd)
        else:
            unmeasured += 1
            est_usd = est.get("usd")
            if isinstance(est_usd, (int, float)):
                unmeasured_est += float(est_usd)
    return Totals(
        runs=runs,
        images=images,
        measured_usd=measured_usd,
        unmeasured_runs=unmeasured,
        estimated_usd_of_unmeasured=unmeasured_est,
    )


def lifetime_usd(path: str | Path) -> float:
    """Spend-to-date for the pre-gate's lifetime backstop.

    Uses the WORST CASE (measured + estimates for unmeasured runs). A backstop that
    ignored unmeasurable runs would be easiest to blow through exactly when billing
    reporting is broken.
    """
    return totals(path).worst_case_usd


def build_row(
    *,
    run_id: str,
    prompt: str,
    model_id: str,
    registry_version: str,
    pack_version: str,
    connection_id: Optional[str],
    estimate_row: Mapping[str, Any],
    actual_row: Optional[Mapping[str, Any]],
    files: list,
    warnings: list,
    blocked_reasons: Optional[list] = None,
) -> dict:
    """Assemble one ledger row. Provenance is mandatory (never write a bare number)."""
    return {
        "run_id": run_id,
        "prompt": prompt,
        "model_id": model_id,
        "provenance": {
            "model_registry_version": registry_version,
            "pack_version": pack_version,
            "connection_id": connection_id,
            "produced_by": "omli.imagegen",
        },
        "estimate": dict(estimate_row),
        "actual": (dict(actual_row) if actual_row is not None else None),
        "files": list(files),
        "warnings": list(warnings),
        "blocked_reasons": list(blocked_reasons or []),
    }
