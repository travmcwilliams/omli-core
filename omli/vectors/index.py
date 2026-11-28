"""VectorIndex — a small, persistable nearest-neighbour store over artifact vectors.

A derived projection of the artifact store (Primitive 3), never a second source of truth:
every row is keyed by `content_id` (the integrity hash of the exact artifact line), so the
index is idempotent — an unchanged artifact is embedded once and never again — and it is an
*integrity-keyed* projection, because the key only exists for a line that hashes to it
(content-keying, not tamper-evidence — see the re-seal caveat in `omli/integrity`).

Storage is JSONL (one row per vector, like the artifact log) and search is pure-Python
cosine. That keeps the layer dependency-free; swapping in a real ANN store (sqlite-vec /
lancedb) later is a backend change behind this same surface.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence


@dataclass(frozen=True)
class Hit:
    """One search result: which artifact, where, and how close."""

    artifact_id: str
    kind: str
    project: str
    score: float
    preview: str
    content_id: str


def _cosine(a: Sequence[float], b: Sequence[float]) -> float:
    if len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (na * nb)


class VectorIndex:
    """Append-keyed vector store: one vector per artifact content id."""

    def __init__(self) -> None:
        self._rows: List[Dict[str, Any]] = []
        self._ids: set[str] = set()

    def __len__(self) -> int:
        return len(self._rows)

    def has(self, content_id: str) -> bool:
        return content_id in self._ids

    def vector_for(self, content_id: str) -> Optional[List[float]]:
        """The stored vector for a content id, or None. Lets a trainer use the index as
        its feature matrix without re-embedding (step e)."""
        for r in self._rows:
            if r["content_id"] == content_id:
                return list(r["vector"])
        return None

    def meta_for(self, content_id: str) -> Optional[dict]:
        """The full stored row (vector + project + kind + ...) for a content id, or None.
        Lets a trainer recover the project that was part of the embedded text (step e)."""
        for r in self._rows:
            if r["content_id"] == content_id:
                return r
        return None

    def add(self, *, content_id: str, artifact_id: str, kind: str, project: str,
            vector: List[float], preview: str, embedder: str,
            meta: Optional[Dict[str, Any]] = None) -> bool:
        """Add a vector. No-op (returns False) if this content id is already present.

        ``meta`` carries the row's filterable facets (event, model, cost metrics, …) so
        a training-set export can slice the index without going back to the source logs.
        Additive: rows written before this field existed load as ``meta == {}``.
        """
        if content_id in self._ids:
            return False
        self._rows.append({
            "content_id": content_id, "artifact_id": artifact_id, "kind": kind,
            "project": project, "vector": vector, "preview": preview,
            "embedder": embedder, "dim": len(vector), "meta": dict(meta or {}),
        })
        self._ids.add(content_id)
        return True

    def search(self, query_vector: Sequence[float], k: int = 5,
               where: Optional[Callable[[Dict[str, Any]], bool]] = None) -> List[Hit]:
        """Top-k by cosine similarity, optionally filtered by a predicate over the row."""
        hits = [
            Hit(artifact_id=r["artifact_id"], kind=r["kind"], project=r["project"],
                score=round(_cosine(query_vector, r["vector"]), 6),
                preview=r["preview"], content_id=r["content_id"])
            for r in self._rows if (where is None or where(r))
        ]
        hits.sort(key=lambda h: h.score, reverse=True)
        return hits[:k]

    # -- persistence ---------------------------------------------------------
    def save(self, path: str | Path) -> Path:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("w", encoding="utf-8") as fh:
            for r in self._rows:
                fh.write(json.dumps(r) + "\n")
        return p

    @classmethod
    def load(cls, path: str | Path) -> "VectorIndex":
        idx = cls()
        p = Path(path)
        if not p.exists():
            return idx
        for line in p.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            r = json.loads(line)
            if r["content_id"] in idx._ids:
                continue
            idx._rows.append(r)
            idx._ids.add(r["content_id"])
        return idx
