"""Unified note search — merge the lexical mind-map corpus with the semantic index.

The requirements chose BOTH indexes: lexical (mind-map TF-IDF, keyword/overlap) and
semantic (vector cosine, by-meaning). This merges them into one ranked list with a
`source` label per hit ("lexical" | "semantic" | "both") so a caller sees which surface
found each note and can trust overlap. Reciprocal-rank fusion keeps it embedder-agnostic
(no cross-scale score math between TF-IDF and cosine).
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from omli.mindmap.retrieve import retrieve as lexical_retrieve
from omli.notes.index import NoteIndex


@dataclass(frozen=True)
class NoteHit:
    note_id: str
    score: float
    sources: tuple[str, ...]        # subset of {"lexical", "semantic"}
    preview: str

    def to_dict(self) -> dict:
        return {"note_id": self.note_id, "score": round(self.score, 6),
                "sources": list(self.sources), "preview": self.preview}


def _rrf(rank: int, kconst: int = 60) -> float:
    return 1.0 / (kconst + rank)


def related_notes(idea: str, k: int = 3, *, root: Optional[Path] = None) -> list[dict]:
    """Lexical note snippets related to a typed idea — what the mind-map canvas surfaces
    when expanding a node. Filters the shared corpus down to note: sources."""
    out = []
    for r in lexical_retrieve(idea, k=k * 4, root=root, refresh=True):
        src = str(r.get("source", ""))
        if src.startswith("note:"):
            out.append({"note_id": src.split("note:", 1)[1],
                        "title": r.get("title", ""), "snippet": r.get("snippet", ""),
                        "score": r.get("score", 0.0)})
        if len(out) >= k:
            break
    return out


def search_notes(query: str, k: int = 8, *, root: Optional[Path] = None,
                 project: Optional[str] = None, index: Optional[NoteIndex] = None,
                 refresh_lexical: bool = True) -> list[NoteHit]:
    """Reciprocal-rank-fused merge of lexical + semantic note hits."""
    fused: dict[str, dict] = {}

    # Lexical: filter the mind-map corpus down to note: sources.
    lex = [r for r in lexical_retrieve(query, k=k * 4, root=root, refresh=refresh_lexical)
           if str(r.get("source", "")).startswith("note:")]
    for rank, r in enumerate(lex):
        nid = str(r["source"]).split("note:", 1)[1]
        e = fused.setdefault(nid, {"score": 0.0, "sources": set(), "preview": ""})
        e["score"] += _rrf(rank)
        e["sources"].add("lexical")
        e["preview"] = e["preview"] or r.get("snippet", "")

    # Semantic: vector cosine hits from the note index.
    own = index is None
    idx = index or NoteIndex(root=root)
    try:
        sem = idx.search(query, k=k * 4, project=project)
    finally:
        if own:
            idx.close()
    for rank, hit in enumerate(sem):
        nid = hit.record_id
        e = fused.setdefault(nid, {"score": 0.0, "sources": set(), "preview": ""})
        e["score"] += _rrf(rank)
        e["sources"].add("semantic")
        e["preview"] = e["preview"] or hit.preview

    hits = [NoteHit(note_id=nid, score=e["score"],
                    sources=tuple(sorted(e["sources"])), preview=e["preview"])
            for nid, e in fused.items()]
    hits.sort(key=lambda h: h.score, reverse=True)
    return hits[:k]
