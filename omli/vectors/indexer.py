"""Indexer — embed the artifact log into the vector index (idempotent, integrity-gated).

This is where steps a, b, and c meet:

  * a (integrity) — before embedding anything, `verify()` the log. A tampered or truncated
    log is refused (override only with `force=True`). You do not build memory on a corpus
    you cannot prove is intact.
  * b (context)   — each vector is tagged with the project it belongs to, resolved from the
    artifact's source_refs against the project registry (the same mapping the matrix uses;
    honest raw-ref fallback when unregistered). So you can retrieve within a project.
  * c (vectors)   — each artifact line is embedded once, keyed by its `content_id`. Re-runs
    skip everything already embedded, so building is cheap and append-only.

Embedding text is a flat, generic rendering of the artifact (kind + project + payload) —
no domain assumptions, mirroring `agents._stringify`.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from omli.ingest.ingestor import source_ref_for
from omli.ingest.registry import ProjectRegistry
from omli.integrity.ledger import content_id, read_log_lines
from omli.integrity.verifier import IntegrityReport, verify
from omli.vectors.embedder import HashingEmbedder
from omli.vectors.index import VectorIndex

_UNRESOLVED = "(no-source)"


class IntegrityError(RuntimeError):
    """Raised when the log is not provably intact and indexing was not forced."""

    def __init__(self, report: IntegrityReport) -> None:
        super().__init__(f"artifact log is {report.status!r}; refusing to index "
                         f"(use force=True to override)")
        self.report = report


def _project_index(registry: Optional[ProjectRegistry]) -> Dict[str, str]:
    # source_ref -> project name; same mapping the matrix reducer builds (registry is data).
    if registry is None:
        return {}
    return {source_ref_for(e.path): e.name for e in registry.entries}


def _project_of(record: Dict[str, Any], index: Dict[str, str]) -> str:
    refs = record.get("provenance", {}).get("source_refs", []) or []
    for ref in refs:
        if ref in index:
            return index[ref]
    return refs[0] if refs else _UNRESOLVED


def embed_text(record: Dict[str, Any], project: str) -> str:
    """The exact text that gets embedded for an artifact: kind + project + payload.

    Public + shared so the feature-leakage guard (step e) can check a label against the
    SAME text that became the vector — not a narrower slice. Single source of truth.
    """
    payload = record.get("payload", {}) or {}
    body = " ".join(f"{k}={v}" for k, v in payload.items())
    return f"{record.get('kind', '')} {project} {body}".strip()


@dataclass(frozen=True)
class BuildResult:
    added: int
    total: int
    report: IntegrityReport
    index_path: Optional[Path]


def build_index(
    *,
    log_path: str | Path,
    registry: Optional[ProjectRegistry] = None,
    embedder=None,
    index: Optional[VectorIndex] = None,
    integrity_gate: bool = True,
    force: bool = False,
) -> Tuple[VectorIndex, BuildResult]:
    """Embed every not-yet-seen artifact line into the index. Returns (index, result)."""
    log_path = Path(log_path)
    report = verify(log_path)
    if integrity_gate and not force and report.status in ("tampered", "truncated"):
        raise IntegrityError(report)

    embedder = embedder or HashingEmbedder()
    index = index if index is not None else VectorIndex()
    proj_index = _project_index(registry)

    added = 0
    for line in read_log_lines(log_path):
        cid = content_id(line)
        if index.has(cid):
            continue
        record = json.loads(line)
        project = _project_of(record, proj_index)
        text = embed_text(record, project)
        vector = embedder.embed_one(text)
        index.add(
            content_id=cid, artifact_id=record.get("id", ""),
            kind=record.get("kind", ""), project=project,
            vector=vector, preview=text[:160], embedder=embedder.name,
        )
        added += 1

    return index, BuildResult(added=added, total=len(index), report=report,
                              index_path=None)


# --------------------------------------------------------------------------- #
# Learning records — route lessons + retros into the SAME index (gap: the indexer
# used to read only the artifact log, so the Reflector's learning was never embedded).
#
# Lessons/retros are the Reflector's append-only learning logs (var/lessons.jsonl,
# var/retros.jsonl). They are NOT in the integrity ledger, so they are embedded ungated
# — but still idempotent (keyed by the content_id of the exact line) and kind-tagged
# ('lesson' / 'retro'), so retrieval can scope to them and a training corpus can pull
# "everything OMLi learned" from one store. Sessions plug in here once captured.
# --------------------------------------------------------------------------- #
def _lesson_text(rec: Dict[str, Any]) -> str:
    tags = rec.get("tags")
    tags_s = " ".join(tags) if isinstance(tags, list) else str(tags or "")
    parts = [rec.get("category", ""), rec.get("project", ""), rec.get("sprint", ""),
             rec.get("text", ""), tags_s]
    return " ".join(p for p in parts if p).strip()


def _retro_text(rec: Dict[str, Any]) -> str:
    parts = [rec.get("project", ""), rec.get("sprint", ""), rec.get("summary", "")]
    return " ".join(p for p in parts if p).strip()


def index_learning_records(index: VectorIndex, embedder, *, path: str | Path,
                           kind: str, text_fn) -> int:
    """Embed each line of an append-only learning log into `index`; return #added.

    Plain-JSONL read (these logs are not ledger-framed); idempotent by content_id; each
    row is tagged with `kind` and the record's own ``project`` so search can scope to it.
    """
    p = Path(path)
    if not p.exists():
        return 0
    added = 0
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        cid = content_id(line)
        if index.has(cid):
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        text = text_fn(rec)
        if not text:
            continue
        index.add(
            content_id=cid, artifact_id=str(rec.get("id", "")), kind=kind,
            project=str(rec.get("project", "") or _UNRESOLVED),
            vector=embedder.embed_one(text), preview=text[:160], embedder=embedder.name,
        )
        added += 1
    return added


def index_learning(index: VectorIndex, embedder, *, var_dir: str | Path) -> Dict[str, int]:
    """Embed the Reflector's learning logs (lessons + retros) under `var_dir`.

    Returns {'lesson': n, 'retro': n}. The lessons/retros half of the learning corpus —
    call after build_index so artifacts and learning share one compact vector store.
    """
    var = Path(var_dir)
    return {
        "lesson": index_learning_records(index, embedder, path=var / "lessons.jsonl",
                                         kind="lesson", text_fn=_lesson_text),
        "retro": index_learning_records(index, embedder, path=var / "retros.jsonl",
                                        kind="retro", text_fn=_retro_text),
    }


def query_index(index: VectorIndex, embedder, text: str, k: int = 5,
                *, project: Optional[str] = None, kind: Optional[str] = None) -> List:
    """Embed `text` and return the k nearest artifacts, optionally scoped."""
    if not (text or "").strip():
        return []                              # blank query: no hits, embedder not called
    qvec = embedder.embed_one(text)
    where = None
    if project is not None or kind is not None:
        def where(r):  # noqa: E306
            return ((project is None or r["project"] == project)
                    and (kind is None or r["kind"] == kind))
    return index.search(qvec, k=k, where=where)
