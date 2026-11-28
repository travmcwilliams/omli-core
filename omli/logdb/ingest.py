"""Ingest — scan every log under ``var/`` into the SQLite database, idempotently.

A file whose size and mtime match its last ingest is skipped outright; otherwise every
line is (re)offered and ``INSERT OR IGNORE`` keeps duplicates out, so appends are cheap
and rewrites are safe. Unparseable lines are counted, never fatal — a log database that
dies on one bad line is useless for forensics.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional

from omli.logdb.db import LogDB
from omli.logdb.sources import discover_sources, normalize_row, spec_for


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def normalize_ts(value: Optional[str]) -> Optional[str]:
    """Coerce a timestamp string to ISO-8601 UTC; None if unparseable."""
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat()


@dataclass
class SourceReport:
    source: str
    registered: bool
    n_lines: int = 0
    n_new: int = 0
    n_bad: int = 0
    skipped: bool = False


@dataclass
class IngestReport:
    sources: List[SourceReport] = field(default_factory=list)

    @property
    def total_new(self) -> int:
        return sum(s.n_new for s in self.sources)

    @property
    def total_lines(self) -> int:
        return sum(s.n_lines for s in self.sources)


def ingest(var_dir: str | Path, db: LogDB, force: bool = False) -> IngestReport:
    """Ingest every discoverable log under ``var_dir`` into ``db``."""
    var_dir = Path(var_dir)
    report = IngestReport()
    now = _utcnow()

    for path in discover_sources(var_dir):
        rel = path.relative_to(var_dir).as_posix()
        spec = spec_for(rel)
        sr = SourceReport(source=rel, registered=spec.registered)
        report.sources.append(sr)

        stat = path.stat()
        prev = db.query(
            "SELECT file_bytes, file_mtime FROM sources WHERE source = ?", (rel,))
        if prev and not force and prev[0]["file_bytes"] == stat.st_size \
                and prev[0]["file_mtime"] == stat.st_mtime:
            sr.skipped = True
            continue

        rows = []
        for line_no, line in enumerate(
                path.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
            line = line.strip()
            if not line:
                continue
            sr.n_lines += 1
            if spec.format == "text":   # plain .log: the whole line is the record
                norm = {"ts": None, "project": None, "kind": "text",
                        "actor": None, "status": None, "event": None, "model": None,
                        "ms": None, "in_tok": None, "out_tok": None, "facets": {},
                        "text": line}
            else:
                try:
                    raw = json.loads(line)
                    if not isinstance(raw, dict):
                        raise ValueError("non-object row")
                except ValueError:
                    sr.n_bad += 1
                    continue
                norm = normalize_row(spec, raw)
            text = norm["text"] or ""
            rows.append({
                "record_id": hashlib.sha256((rel + "\n" + line).encode("utf-8")).hexdigest(),
                "source": rel,
                "line_no": line_no,
                "ts": normalize_ts(norm["ts"]),
                "project": norm["project"],
                "kind": norm["kind"],
                "actor": norm["actor"],
                "status": norm["status"],
                "event": norm["event"],
                "model": norm["model"],
                "ms": norm["ms"],
                "in_tok": norm["in_tok"],
                "out_tok": norm["out_tok"],
                "facets": json.dumps(norm["facets"], ensure_ascii=False, default=str),
                "text": text,
                "n_chars": len(text),
                "raw": line,
                "ingested_at": now,
            })

        sr.n_new = db.upsert_records(rows) if rows else 0
        db.record_source(
            source=rel, registered=int(spec.registered), n_lines=sr.n_lines,
            n_records=sr.n_lines - sr.n_bad, n_bad_lines=sr.n_bad,
            file_bytes=stat.st_size, file_mtime=stat.st_mtime, ingested_at=now,
        )
    return report
