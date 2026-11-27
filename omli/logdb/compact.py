"""Heartbeat compaction — roll old 1 Hz beats into per-minute aggregates (memory
compaction, Tier C).

The raw JSONL under ``var/runtime/`` is canonical and is NEVER touched: this operates
on the SQLite projection only (Primitive 3 — delete the database and a rebuild
re-ingests the raw beats, then the next compact pass re-rolls them). Heartbeats are
65%+ of all records and carry no embeddable text; keeping every second forever in the
projection buys nothing after the recent window, while per-minute aggregates keep the
questions the drill-downs actually ask of old data answerable: was the server up
(sessions/gaps), how loaded was it (request sums, thread range).

Mechanics: beats from FULLY ELAPSED days older than ``retention.runtime_raw_days``
group per (source, pid, minute) into one ``heartbeat_rollup`` record whose
``record_id`` is a deterministic hash of that key — INSERT OR IGNORE makes the pass
idempotent and restart-safe. Only after the rollups are committed are the raw beat
rows deleted. Reclaiming file space (VACUUM) is a separate, explicit CLI act — never
run inside the server, where a long exclusive lock would starve readers (the measured
2026-07-07 wedge mechanism).
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

from omli.logdb.db import LogDB

ROLLUP_KIND = "heartbeat_rollup"


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


@dataclass(frozen=True)
class CompactReport:
    beats_rolled: int
    rollups_written: int
    beats_deleted: int
    cutoff: str


def _rollup_id(source: str, pid: Any, minute: str) -> str:
    key = f"rollup|{source}|{pid}|{minute}"
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def compact_heartbeats(db: LogDB, *, raw_days: int,
                       now: Optional[datetime] = None) -> CompactReport:
    """Roll heartbeat rows from days older than `raw_days` into per-minute records.

    Whole elapsed days only, so a day still being written is never half-rolled.
    """
    now = now or _utcnow()
    cutoff = (now - timedelta(days=raw_days)).date().isoformat()  # roll ts < this day

    rows = db.query(
        "SELECT record_id, source, ts, raw FROM records "
        "WHERE kind = 'heartbeat' AND source LIKE 'runtime/%' AND ts < ? "
        "ORDER BY source, ts", (cutoff,))
    if not rows:
        return CompactReport(0, 0, 0, cutoff)

    groups: Dict[tuple, Dict[str, Any]] = {}
    for r in rows:
        try:
            beat = json.loads(r["raw"])
        except json.JSONDecodeError:
            continue
        minute = (r["ts"] or "")[:16]                  # YYYY-MM-DDTHH:MM
        key = (r["source"], beat.get("pid"), minute)
        g = groups.setdefault(key, {
            "beats": 0, "first_ts": r["ts"], "last_ts": r["ts"],
            "req_1s_sum": 0, "req_1s_max": 0, "idle_s": 0,
            "threads_min": None, "threads_max": None,
            "req_total_last": None, "err_total_last": None, "uptime_s_last": None,
        })
        g["beats"] += 1
        g["last_ts"] = r["ts"]
        r1 = int(beat.get("requests_1s") or 0)
        g["req_1s_sum"] += r1
        g["req_1s_max"] = max(g["req_1s_max"], r1)
        if r1 == 0:
            g["idle_s"] += 1
        threads = beat.get("threads")
        if threads is not None:
            g["threads_min"] = threads if g["threads_min"] is None \
                else min(g["threads_min"], threads)
            g["threads_max"] = threads if g["threads_max"] is None \
                else max(g["threads_max"], threads)
        for src_field, dst_field in (("requests_total", "req_total_last"),
                                     ("errors_total", "err_total_last"),
                                     ("uptime_s", "uptime_s_last")):
            if beat.get(src_field) is not None:
                g[dst_field] = beat[src_field]

    stamp = now.isoformat()
    rollup_rows = []
    for (source, pid, minute), g in sorted(groups.items()):
        agg = {"pid": pid, "minute": minute, **g}
        rollup_rows.append({
            "record_id": _rollup_id(source, pid, minute),
            "source": source, "line_no": 0,
            "ts": f"{minute}:00+00:00",
            "project": None, "kind": ROLLUP_KIND, "actor": None, "status": None,
            "event": ROLLUP_KIND, "model": None, "ms": None,
            "in_tok": None, "out_tok": None, "facets": "{}",
            "text": "", "n_chars": 0,
            "raw": json.dumps(agg), "ingested_at": stamp,
        })
    written = db.upsert_records(rollup_rows)

    # Rollups are durable — only now may the raw beat rows leave the projection.
    cur = db.conn.execute(
        "DELETE FROM records "
        "WHERE kind = 'heartbeat' AND source LIKE 'runtime/%' AND ts < ?", (cutoff,))
    db.conn.commit()

    return CompactReport(beats_rolled=len(rows), rollups_written=written,
                         beats_deleted=cur.rowcount, cutoff=cutoff)


def vacuum(db: LogDB) -> int:
    """Reclaim file space after compaction. Explicit CLI act only — takes an
    exclusive lock for the duration; never call from the running server."""
    before = db.path.stat().st_size
    db.conn.execute("VACUUM")
    return before - db.path.stat().st_size
