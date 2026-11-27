"""LogDB — the SQLite store behind the log database (stdlib ``sqlite3`` only).

One table of unified records plus one of per-file ingest bookkeeping. Records are keyed by
``record_id`` — sha256 of ``source + raw line`` — so re-ingesting is a no-op for unchanged
lines and the database can always be deleted and rebuilt from the JSONL logs (a derived
projection, never a second source of truth).
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

# Bump on any records/sources shape change: the database is a derived projection, so a
# version mismatch drops the tables and the next ingest rebuilds from the canonical JSONL.
_SCHEMA_VERSION = 2

_SCHEMA = """
CREATE TABLE IF NOT EXISTS records (
    record_id   TEXT PRIMARY KEY,      -- sha256(source + raw line)
    source      TEXT NOT NULL,         -- path relative to var/, posix-style
    line_no     INTEGER NOT NULL,
    ts          TEXT,                  -- normalized ISO-8601 UTC when parseable
    project     TEXT,
    kind        TEXT,
    actor       TEXT,
    status      TEXT,
    event       TEXT,                  -- architectural event name (model_call, post_gate, …)
    model       TEXT,                  -- model_id involved, when the row names one
    ms          REAL,                  -- latency/duration in milliseconds, when present
    in_tok      INTEGER,               -- model input tokens, when present
    out_tok     INTEGER,               -- model output tokens, when present
    facets      TEXT NOT NULL DEFAULT '{}',  -- JSON: remaining categorical fields
    text        TEXT NOT NULL,         -- extracted embeddable text ('' if none)
    n_chars     INTEGER NOT NULL,
    raw         TEXT NOT NULL,         -- the exact source line
    ingested_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_records_source  ON records(source);
CREATE INDEX IF NOT EXISTS idx_records_ts      ON records(ts);
CREATE INDEX IF NOT EXISTS idx_records_project ON records(project);
CREATE INDEX IF NOT EXISTS idx_records_kind    ON records(kind);
CREATE INDEX IF NOT EXISTS idx_records_event   ON records(event);
CREATE INDEX IF NOT EXISTS idx_records_model   ON records(model);
-- The embed pipeline pages through records with
--   WHERE ingested_at > ? OR (ingested_at = ? AND record_id > ?) ORDER BY ingested_at, record_id
-- once per pass. Without a matching composite index that is a full table SCAN plus a temp
-- B-tree sort on every pass, which does not stay cheap as the log grows.
CREATE INDEX IF NOT EXISTS idx_records_ingest_cursor
    ON records(ingested_at, record_id);

CREATE TABLE IF NOT EXISTS sources (
    source       TEXT PRIMARY KEY,
    registered   INTEGER NOT NULL,
    n_lines      INTEGER NOT NULL,
    n_records    INTEGER NOT NULL,
    n_bad_lines  INTEGER NOT NULL,
    file_bytes   INTEGER NOT NULL,
    file_mtime   REAL NOT NULL,
    ingested_at  TEXT NOT NULL
);
"""


class LogDB:
    """Thin connection wrapper; callers use plain SQL through helpers below."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # 30s busy wait + WAL: the collector, the embed pipeline, and the status page
        # all touch this file concurrently — readers must never block behind a writer.
        self.conn = sqlite3.connect(str(self.path), timeout=30.0)
        self.conn.row_factory = sqlite3.Row
        try:
            self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.execute("PRAGMA synchronous=NORMAL")
        except sqlite3.OperationalError:
            pass   # e.g. WAL unsupported on the filesystem — defaults still work
        # Schema versioning for a derived projection: no migrations, just rebuild.
        # A mismatched (older) database drops its tables here; the next ingest
        # re-populates everything from the canonical JSONL logs.
        current = self.conn.execute("PRAGMA user_version").fetchone()[0]
        if current != _SCHEMA_VERSION:
            self.conn.executescript(
                "DROP TABLE IF EXISTS records; DROP TABLE IF EXISTS sources;")
            self.conn.execute(f"PRAGMA user_version = {_SCHEMA_VERSION}")
        self.conn.executescript(_SCHEMA)

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> "LogDB":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.conn.commit()
        self.close()

    # -- writes ---------------------------------------------------------------
    # Training-signal columns added in schema v2; writers that predate them (or don't
    # carry them) get NULL/empty defaults so every row family keeps ingesting.
    _V2_DEFAULTS = {"event": None, "model": None, "ms": None,
                    "in_tok": None, "out_tok": None, "facets": "{}"}

    def upsert_records(self, rows: Iterable[Dict[str, Any]]) -> int:
        """Insert records, ignoring ones already present. Returns rows actually added."""
        rows = [{**self._V2_DEFAULTS, **r} for r in rows]
        cur = self.conn.executemany(
            "INSERT OR IGNORE INTO records "
            "(record_id, source, line_no, ts, project, kind, actor, status, "
            " event, model, ms, in_tok, out_tok, facets, text, "
            " n_chars, raw, ingested_at) "
            "VALUES (:record_id, :source, :line_no, :ts, :project, :kind, :actor, "
            "        :status, :event, :model, :ms, :in_tok, :out_tok, :facets, "
            "        :text, :n_chars, :raw, :ingested_at)",
            rows,
        )
        self.conn.commit()
        return cur.rowcount

    def record_source(self, **fields: Any) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO sources "
            "(source, registered, n_lines, n_records, n_bad_lines, file_bytes, "
            " file_mtime, ingested_at) "
            "VALUES (:source, :registered, :n_lines, :n_records, :n_bad_lines, "
            "        :file_bytes, :file_mtime, :ingested_at)",
            fields,
        )
        self.conn.commit()

    # -- reads ----------------------------------------------------------------
    def query(self, sql: str, params: tuple = ()) -> List[sqlite3.Row]:
        return self.conn.execute(sql, params).fetchall()

    def count(self) -> int:
        return self.query("SELECT COUNT(*) AS n FROM records")[0]["n"]

    def source_mtime(self, source: str) -> Optional[float]:
        rows = self.query("SELECT file_mtime FROM sources WHERE source = ?", (source,))
        return rows[0]["file_mtime"] if rows else None

    def iter_texts(self, min_chars: int = 1) -> Iterable[sqlite3.Row]:
        """Records with embeddable text, for the prep stage."""
        return self.conn.execute(
            "SELECT record_id, source, ts, project, kind, event, model, ms, "
            "       in_tok, out_tok, facets, text FROM records "
            "WHERE n_chars >= ? ORDER BY source, line_no", (min_chars,))

    def dump_record(self, record_id: str) -> Optional[dict]:
        rows = self.query("SELECT * FROM records WHERE record_id = ?", (record_id,))
        if not rows:
            return None
        d = dict(rows[0])
        d["raw"] = json.loads(d["raw"])
        return d
