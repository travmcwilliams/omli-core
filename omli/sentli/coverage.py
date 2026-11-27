"""Phase-1 identity-coverage audit — how close is OMLi to the SENTLI S2 hard gate?

The research's single non-negotiable schema requirement is that every operational event
carry ``agent_identity`` (which agent acted) and ``active_goal_id`` (what goal it was
pursuing). Those two fields are what make an agent behavioral baseline possible, and
SENTLI S2 makes 100% coverage a hard gate on Phase 1.

This module measures the present-day gap over the two real event surfaces:

  * ``var/activity.jsonl`` — the beacon stream (``omli.beacon.beat``).
  * ``var/logdb.sqlite``   — the normalized projection of every ``var/`` log, where
    unmapped fields land in the ``facets`` JSON column.

It also reports ``actor`` separately as an ADJACENT field, not a substitute: activity rows
carry ``actor`` (e.g. "dev") and logdb has an ``actor`` column, but that names a human or
a coarse role, not a personnel-layer agent identity. Counting it toward the gate would
overstate readiness, so it is reported alongside and labelled.

Deterministic and read-only: no model call (Primitive 2 holds trivially), no writes
(Primitives 4/5 untouched). Opens SQLite read-only so a live server is never disturbed.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

_REPO = Path(__file__).resolve().parents[2]

# Test seams.
ACTIVITY_LOG = _REPO / "var" / "activity.jsonl"
LOGDB = _REPO / "var" / "logdb.sqlite"

#: The two fields SENTLI S2 gates on. Adjacent-but-insufficient fields are NOT here.
REQUIRED_FIELDS = ("agent_identity", "active_goal_id")
#: Reported for context, never counted toward the gate.
ADJACENT_FIELDS = ("actor",)

#: Default rows sampled per surface. logdb holds ~2M rows on a 2.3 GB file, where a full
#: scan costs minutes; the CLI says plainly when it sampled.
DEFAULT_LIMIT = 50_000


@dataclass(frozen=True)
class FieldCoverage:
    field: str
    present: int
    total: int
    required: bool

    @property
    def pct(self) -> float:
        return (100.0 * self.present / self.total) if self.total else 0.0


@dataclass
class SurfaceReport:
    surface: str
    total: int
    sampled: bool
    fields: list[FieldCoverage] = field(default_factory=list)
    error: str = ""

    @property
    def gate_met(self) -> bool:
        """True only if every REQUIRED field is on every row of this surface."""
        req = [f for f in self.fields if f.required]
        return bool(self.total) and bool(req) and all(
            f.present == f.total for f in req)


@dataclass
class CoverageReport:
    surfaces: list[SurfaceReport] = field(default_factory=list)

    @property
    def gate_met(self) -> bool:
        """The S2 hard gate: 100% coverage on every surface that has any events."""
        live = [s for s in self.surfaces if s.total and not s.error]
        return bool(live) and all(s.gate_met for s in live)

    def as_dict(self) -> dict[str, Any]:
        return {
            "gate_met": self.gate_met,
            "required_fields": list(REQUIRED_FIELDS),
            "surfaces": [{
                "surface": s.surface, "total": s.total, "sampled": s.sampled,
                "error": s.error, "gate_met": s.gate_met,
                "fields": [{"field": f.field, "present": f.present, "total": f.total,
                            "required": f.required, "pct": round(f.pct, 2)}
                           for f in s.fields],
            } for s in self.surfaces],
        }


def _nonempty(value: Any) -> bool:
    """A field counts as present only if it carries a real value, not '' or null."""
    return value is not None and value != ""


def audit_activity(path: Optional[Path] = None, *,
                   limit: Optional[int] = DEFAULT_LIMIT) -> SurfaceReport:
    """Field coverage over the beacon stream (``var/activity.jsonl``)."""
    p = Path(path) if path is not None else ACTIVITY_LOG
    names = REQUIRED_FIELDS + ADJACENT_FIELDS
    counts = dict.fromkeys(names, 0)
    total = 0
    if not p.exists():
        return SurfaceReport(surface="activity.jsonl", total=0, sampled=False,
                             error="no activity log on disk")
    try:
        # Tail the file: the recent window is what reflects current emitter behavior.
        lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as exc:
        return SurfaceReport(surface="activity.jsonl", total=0, sampled=False,
                             error=f"unreadable: {exc}")
    sampled = limit is not None and len(lines) > limit
    if sampled:
        lines = lines[-limit:]
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except (ValueError, TypeError):
            continue  # a malformed line is not an event; it is not counted either way
        if not isinstance(rec, dict):
            continue
        total += 1
        for n in names:
            if _nonempty(rec.get(n)):
                counts[n] += 1
    return SurfaceReport(
        surface="activity.jsonl", total=total, sampled=sampled,
        fields=[FieldCoverage(n, counts[n], total, n in REQUIRED_FIELDS) for n in names])


def audit_logdb(path: Optional[Path] = None, *,
                limit: Optional[int] = DEFAULT_LIMIT) -> SurfaceReport:
    """Field coverage over the normalized log DB (``var/logdb.sqlite``)."""
    p = Path(path) if path is not None else LOGDB
    names = REQUIRED_FIELDS + ADJACENT_FIELDS
    if not p.exists():
        return SurfaceReport(surface="logdb.sqlite", total=0, sampled=False,
                             error="no logdb on disk (run python -m omli.logdb)")
    try:
        con = sqlite3.connect(f"file:{p.as_posix()}?mode=ro", uri=True)
    except sqlite3.Error as exc:
        return SurfaceReport(surface="logdb.sqlite", total=0, sampled=False,
                             error=f"unopenable: {exc}")
    try:
        # agent_identity/active_goal_id have no column, so they can only arrive inside
        # the facets JSON. actor has a real column. Check both shapes for every field.
        sel = ", ".join(
            f"SUM(CASE WHEN (json_extract(facets, '$.{n}') IS NOT NULL "
            f"AND json_extract(facets, '$.{n}') != '') THEN 1 ELSE 0 END)"
            for n in names)
        # The cursor index (ingested_at, record_id) makes the recent window cheap.
        window = ("SELECT actor, facets FROM records "
                  "ORDER BY ingested_at DESC, record_id DESC LIMIT ?"
                  if limit is not None else "SELECT actor, facets FROM records")
        params: tuple = (limit,) if limit is not None else ()
        row = con.execute(
            f"SELECT COUNT(*), {sel}, "
            "SUM(CASE WHEN actor IS NOT NULL AND actor != '' THEN 1 ELSE 0 END) "
            f"FROM ({window})", params).fetchone()
        total = int(row[0] or 0)
        counts = {n: int(row[i + 1] or 0) for i, n in enumerate(names)}
        # actor lives in a real column; prefer that over the facets reading.
        counts["actor"] = max(counts.get("actor", 0), int(row[-1] or 0))
        grand = int(con.execute(
            "SELECT COUNT(*) FROM records").fetchone()[0] or 0) if limit is None else None
    except sqlite3.Error as exc:
        return SurfaceReport(surface="logdb.sqlite", total=0, sampled=False,
                             error=f"query failed: {exc}")
    finally:
        con.close()
    sampled = limit is not None and total >= limit
    if grand is not None:
        total = grand
    return SurfaceReport(
        surface="logdb.sqlite", total=total, sampled=sampled,
        fields=[FieldCoverage(n, counts[n], total, n in REQUIRED_FIELDS) for n in names])


def audit(*, limit: Optional[int] = DEFAULT_LIMIT,
          activity_path: Optional[Path] = None,
          logdb_path: Optional[Path] = None) -> CoverageReport:
    """Coverage across every event surface. ``limit=None`` scans everything."""
    return CoverageReport(surfaces=[
        audit_activity(activity_path, limit=limit),
        audit_logdb(logdb_path, limit=limit),
    ])
