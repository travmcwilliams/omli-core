"""VectorStore — the vector database: embeddings as float32 blobs inside logdb.sqlite.

The JSONL ``VectorIndex`` rewrites its whole file on every save, which is fine at a few
thousand rows and hopeless for a continuous pipeline over 100k+ log records. This store is
the "swap in a real store later" seam ``omli/vectors/index.py`` promised: same conceptual
surface (content-hash keyed, idempotent add, cosine top-k with filters), but rows live in
a ``vectors`` table in the same SQLite file as the records — appends are O(1), restarts
lose nothing, and a vector can join back to its source record by ``record_id``.

Vectors are packed float32 (stdlib ``struct``/``array``, no numpy — repo discipline) and
scored with ``math.sumprod`` (C-speed since 3.12). Rows are stamped with the embedder
name; search filters to ONE embedder, because cosine across different embedders is
meaningless. Unit-norm is applied at write time so search is a plain dot product.
"""

from __future__ import annotations

import math
import sqlite3
from array import array
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence

_SCHEMA = """
CREATE TABLE IF NOT EXISTS vectors (
    content_id  TEXT PRIMARY KEY,      -- sha256 of the chunk text (global dedup)
    record_id   TEXT NOT NULL,         -- joins records.record_id
    source      TEXT NOT NULL,
    project     TEXT,
    kind        TEXT,
    ts          TEXT,
    chunk_index INTEGER NOT NULL,
    preview     TEXT NOT NULL,
    embedder    TEXT NOT NULL,
    dim         INTEGER NOT NULL,
    vector      BLOB NOT NULL,         -- float32, unit-normalized
    created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_vectors_embedder ON vectors(embedder);
CREATE INDEX IF NOT EXISTS idx_vectors_source   ON vectors(source);
CREATE INDEX IF NOT EXISTS idx_vectors_project  ON vectors(project);

CREATE TABLE IF NOT EXISTS pipeline_state (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


@dataclass(frozen=True)
class VectorHit:
    content_id: str
    record_id: str
    source: str
    project: str
    kind: str
    ts: Optional[str]
    score: float
    preview: str


def _pack(vec: Sequence[float]) -> bytes:
    norm = math.sqrt(math.fsum(v * v for v in vec))
    if norm > 0.0:
        vec = [v / norm for v in vec]
    return array("f", vec).tobytes()


def _dot(a: array, b: array) -> float:
    try:
        return math.sumprod(a, b)          # 3.12+: C-speed
    except AttributeError:                  # pragma: no cover - older interpreter
        return sum(x * y for x, y in zip(a, b))


class VectorStore:
    """Append-only vector table over an existing sqlite connection."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn
        self.conn.executescript(_SCHEMA)

    # -- state (the pipeline's cursor lives next to the vectors it justifies) ----
    def get_state(self, key: str, default: str = "") -> str:
        row = self.conn.execute(
            "SELECT value FROM pipeline_state WHERE key = ?", (key,)).fetchone()
        return row[0] if row else default

    def set_state(self, key: str, value: str) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO pipeline_state (key, value) VALUES (?, ?)",
            (key, value))
        self.conn.commit()

    # -- writes -------------------------------------------------------------------
    def has(self, content_id: str) -> bool:
        return self.conn.execute(
            "SELECT 1 FROM vectors WHERE content_id = ?", (content_id,)).fetchone() is not None

    def add(self, *, content_id: str, record_id: str, source: str, project: str,
            kind: str, ts: Optional[str], chunk_index: int, preview: str,
            embedder: str, vector: Sequence[float], created_at: str) -> bool:
        cur = self.conn.execute(
            "INSERT OR IGNORE INTO vectors (content_id, record_id, source, project, "
            " kind, ts, chunk_index, preview, embedder, dim, vector, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (content_id, record_id, source, project, kind, ts, chunk_index,
             preview, embedder, len(vector), _pack(vector), created_at))
        return cur.rowcount > 0

    def commit(self) -> None:
        self.conn.commit()

    # -- reads --------------------------------------------------------------------
    def count(self, embedder: Optional[str] = None) -> int:
        if embedder:
            return self.conn.execute(
                "SELECT COUNT(*) FROM vectors WHERE embedder = ?", (embedder,)).fetchone()[0]
        return self.conn.execute("SELECT COUNT(*) FROM vectors").fetchone()[0]

    def embedders(self) -> Dict[str, int]:
        return {r[0]: r[1] for r in self.conn.execute(
            "SELECT embedder, COUNT(*) FROM vectors GROUP BY embedder")}

    def search(self, query_vector: Sequence[float], embedder: str, k: int = 8,
               project: Optional[str] = None, source_like: Optional[str] = None,
               ) -> List[VectorHit]:
        """Top-k cosine within ONE embedder's rows, optionally filtered."""
        q = array("f", _pack(query_vector))
        sql = ("SELECT content_id, record_id, source, project, kind, ts, preview, vector "
               "FROM vectors WHERE embedder = ?")
        params: List[Any] = [embedder]
        if project:
            sql += " AND project = ?"
            params.append(project)
        if source_like:
            sql += " AND source LIKE ?"
            params.append(f"%{source_like}%")

        hits: List[VectorHit] = []
        for row in self.conn.execute(sql, params):
            v = array("f")
            v.frombytes(row[7])
            if len(v) != len(q):
                continue
            score = _dot(q, v)   # both unit-norm -> dot == cosine
            hits.append(VectorHit(
                content_id=row[0], record_id=row[1], source=row[2],
                project=row[3] or "", kind=row[4] or "", ts=row[5],
                score=round(score, 6), preview=row[6]))
        hits.sort(key=lambda h: h.score, reverse=True)
        return hits[:k]
