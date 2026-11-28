"""SqliteVectorIndex — the real vector DB behind the VectorIndex seam (Loop 3).

Drop-in for ``VectorIndex`` (same add/has/search/save/load/vector_for/meta_for
surface): rows live in a ``vectors`` table with float32-blob embeddings, so adds are
O(1) INSERTs and nothing rewrites the whole file on save — the failure mode the JSONL
index promised to outgrow. Follows the house pattern ``omli/logdb/vector_store.py``
established: stdlib ``array``/``struct`` packing (no numpy — repo discipline), unit
norm applied at write time so search is a plain dot product via ``math.sumprod``
(C-speed on 3.12+). No sqlite extension (sqlite-vec/lancedb) is required; if ANN at
much larger scale is ever needed, that lands behind this same class.

``make_index(path)`` picks the backend by suffix: ``.sqlite``/``.db`` → this class,
anything else → the JSONL ``VectorIndex``. Both remain derived projections of their
sources (Primitive 3): delete and rebuild at any time.
"""

from __future__ import annotations

import json
import math
import sqlite3
import threading
from array import array
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence

from omli.vectors.index import Hit, VectorIndex

_SCHEMA = """
CREATE TABLE IF NOT EXISTS vectors (
    content_id  TEXT PRIMARY KEY,
    artifact_id TEXT NOT NULL,
    kind        TEXT NOT NULL,
    project     TEXT,
    preview     TEXT,
    embedder    TEXT NOT NULL,
    dim         INTEGER NOT NULL,
    meta        TEXT NOT NULL DEFAULT '{}',   -- JSON: filterable facets (event, model, cost)
    vector      BLOB NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_vectors_kind ON vectors(kind);
"""


def _pack(vector: Sequence[float]) -> tuple[bytes, int]:
    norm = math.sqrt(sum(x * x for x in vector)) or 1.0
    return array("f", (x / norm for x in vector)).tobytes(), len(vector)


def _unpack(blob: bytes) -> List[float]:
    a = array("f")
    a.frombytes(blob)
    return list(a)


def _meta_dict(raw: Any) -> Dict[str, Any]:
    """Parse a stored meta JSON string; malformed/legacy values degrade to {}."""
    if isinstance(raw, dict):
        return raw
    try:
        d = json.loads(raw or "{}")
        return d if isinstance(d, dict) else {}
    except (ValueError, TypeError):
        return {}


class SqliteVectorIndex:
    """VectorIndex-compatible store over a SQLite ``vectors`` table."""

    def __init__(self, path: str | Path) -> None:
        self._path = Path(path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        # Server routes run in a threadpool (threads vary per request), so the connection
        # is shared across threads and every touch is serialized through _lock instead.
        self._conn = sqlite3.connect(str(self._path), check_same_thread=False)
        self._lock = threading.Lock()
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(_SCHEMA)
        # Additive upgrade for indexes created before the meta column existed.
        cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(vectors)")}
        if "meta" not in cols:
            self._conn.execute(
                "ALTER TABLE vectors ADD COLUMN meta TEXT NOT NULL DEFAULT '{}'")
            self._conn.commit()

    def __len__(self) -> int:
        with self._lock:
            return self._conn.execute("SELECT COUNT(*) FROM vectors").fetchone()[0]

    def has(self, content_id: str) -> bool:
        with self._lock:
            return self._conn.execute(
                "SELECT 1 FROM vectors WHERE content_id = ?", (content_id,)).fetchone() is not None

    def vector_for(self, content_id: str) -> Optional[List[float]]:
        with self._lock:
            row = self._conn.execute(
                "SELECT vector FROM vectors WHERE content_id = ?", (content_id,)).fetchone()
        return _unpack(row["vector"]) if row else None

    def meta_for(self, content_id: str) -> Optional[dict]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM vectors WHERE content_id = ?", (content_id,)).fetchone()
        if row is None:
            return None
        d = dict(row)
        d["vector"] = _unpack(d["vector"])
        d["meta"] = _meta_dict(d.get("meta"))
        return d

    def add(self, *, content_id: str, artifact_id: str, kind: str, project: str,
            vector: List[float], preview: str, embedder: str,
            meta: Optional[Dict[str, Any]] = None) -> bool:
        blob, dim = _pack(vector)
        with self._lock:
            cur = self._conn.execute(
                "INSERT OR IGNORE INTO vectors "
                "(content_id, artifact_id, kind, project, preview, embedder, dim, meta, vector) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (content_id, artifact_id, kind, project, preview, embedder, dim,
                 json.dumps(dict(meta or {}), ensure_ascii=False, default=str), blob))
            self._conn.commit()
        return cur.rowcount > 0

    def search(self, query_vector: Sequence[float], k: int = 5,
               where: Optional[Callable[[Dict[str, Any]], bool]] = None) -> List[Hit]:
        qnorm = math.sqrt(sum(x * x for x in query_vector)) or 1.0
        q = [x / qnorm for x in query_vector]
        hits: List[Hit] = []
        with self._lock:
            rows = self._conn.execute("SELECT * FROM vectors").fetchall()
        for row in rows:
            meta = {"content_id": row["content_id"], "artifact_id": row["artifact_id"],
                    "kind": row["kind"], "project": row["project"],
                    "preview": row["preview"], "embedder": row["embedder"],
                    "meta": _meta_dict(row["meta"])}
            if where is not None and not where(meta):
                continue
            v = _unpack(row["vector"])
            if len(v) != len(q):
                continue
            score = math.sumprod(q, v)
            hits.append(Hit(artifact_id=row["artifact_id"], kind=row["kind"],
                            project=row["project"] or "", score=round(score, 6),
                            preview=row["preview"] or "", content_id=row["content_id"]))
        hits.sort(key=lambda h: h.score, reverse=True)
        return hits[:k]

    # -- persistence parity with the JSONL index ------------------------------
    def save(self, path: str | Path | None = None) -> Path:
        """Writes are already durable; save is a commit for interface parity."""
        with self._lock:
            self._conn.commit()
        return self._path

    def close(self) -> None:
        """Release the file handle (lets a disposable session index be evicted on
        platforms that hold open files hostage, i.e. Windows)."""
        with self._lock:
            self._conn.close()

    @classmethod
    def load(cls, path: str | Path) -> "SqliteVectorIndex":
        return cls(path)


def make_index(path: str | Path):
    """Backend by suffix: .sqlite/.db -> SqliteVectorIndex, else the JSONL VectorIndex."""
    p = Path(path)
    if p.suffix.lower() in (".sqlite", ".db"):
        return SqliteVectorIndex(p)
    return VectorIndex.load(p)
