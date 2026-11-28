"""Cross-project conversation affinity — who should this project talk to, and why.

Given one project, rank every OTHER ingested project by how much they have in common,
so the Mind can suggest a productive cross-project planning conversation (the existing
two-project converse flow). The ranking is pure, deterministic, and domain-free: it
compares only the normalized facts every CanonicalInput already carries — declared
`dependencies` and the inferred language/stack — and explains each suggestion with the
concrete overlap that earned it.

Three reason kinds, each derived purely from metadata:

  * shared dependencies — the two projects declare the same libraries; the strongest
    signal that a conversation has common ground to build on.
  * shared stack — they are written in overlapping languages, so patterns, tooling and
    conventions transfer directly.
  * complementary stack — the other project works in parts of the stack THIS one does
    not yet, so (given they already share something) its experience/lessons can apply.

A project is only a candidate if it shares at least one dependency or language; pure
strangers are never suggested. Ties break on project id for stable output.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Optional

from omli.artifacts import ArtifactStore

_OMLI_ROOT = Path(__file__).resolve().parents[2]
_INGEST_STORE = _OMLI_ROOT / "var" / "artifacts.jsonl"

# Reason weights. Shared dependencies are the most concrete common ground, shared
# language the next; a complementary stack is a softer, additive nudge.
_W_DEP = 3.0
_W_LANG = 2.0
_W_COMPLEMENT = 1.0
# Keep complementary-stack from dominating: it only ever contributes up to this many items.
_COMPLEMENT_CAP = 4


def _norm_set(values: Any) -> set[str]:
    """A lower-cased, stripped set from a list-ish field (tolerates None/garbage)."""
    out: set[str] = set()
    if not values:
        return out
    for v in values:
        s = str(v).strip().lower()
        if s:
            out.add(s)
    return out


def _languages(meta: dict) -> set[str]:
    """Union of declared languages and the code-census languages (robust to either)."""
    langs = _norm_set(meta.get("languages"))
    census = (meta.get("code") or {}).get("by_language") or {}
    langs |= _norm_set(census.keys())
    return langs


def _sorted_overlap(a: set[str], b: set[str]) -> list[str]:
    return sorted(a & b)


def score_pair(self_meta: dict, other_meta: dict) -> dict:
    """Score one candidate against the focus project; return {score, reasons}.

    `reasons` is an ordered list of {kind, label, items, weight}. A project with no
    shared dependency or language scores 0 with no reasons (caller drops it).
    """
    self_deps, other_deps = _norm_set(self_meta.get("dependencies")), _norm_set(other_meta.get("dependencies"))
    self_langs, other_langs = _languages(self_meta), _languages(other_meta)

    shared_deps = _sorted_overlap(self_deps, other_deps)
    shared_langs = _sorted_overlap(self_langs, other_langs)

    reasons: list[dict] = []
    score = 0.0

    if shared_deps:
        w = _W_DEP * len(shared_deps)
        score += w
        n = len(shared_deps)
        reasons.append({
            "kind": "shared_dependencies",
            "label": f"{n} shared dependenc{'y' if n == 1 else 'ies'}: "
                     + ", ".join(shared_deps[:6]) + ("…" if n > 6 else ""),
            "items": shared_deps,
            "weight": round(w, 3),
        })

    if shared_langs:
        w = _W_LANG * len(shared_langs)
        score += w
        reasons.append({
            "kind": "shared_stack",
            "label": "overlapping stack: " + ", ".join(shared_langs),
            "items": shared_langs,
            "weight": round(w, 3),
        })

    # Complementary stack only counts once there is some common ground (a shared dep or
    # language) — otherwise unrelated projects would surface on novelty alone.
    if (shared_deps or shared_langs):
        complement = sorted(other_langs - self_langs)[:_COMPLEMENT_CAP]
        if complement:
            w = _W_COMPLEMENT * len(complement)
            score += w
            reasons.append({
                "kind": "complementary_stack",
                "label": "works in " + ", ".join(complement)
                         + " — lessons may transfer",
                "items": complement,
                "weight": round(w, 3),
            })

    return {"score": round(score, 3), "reasons": reasons}


def rank_affinity(self_meta: dict, others: list[dict]) -> list[dict]:
    """Rank `others` by affinity to `self_meta`. Pure: no I/O.

    Returns a list of suggestions, highest affinity first, each:
        {id, label, score, reasons}
    Candidates with no overlap (score 0) are excluded. Ties break on id for stable order.
    """
    self_id = self_meta.get("id") or self_meta.get("project")
    suggestions: list[dict] = []
    for other in others:
        oid = other.get("id") or other.get("project")
        if not oid or oid == self_id:
            continue
        scored = score_pair(self_meta, other)
        if scored["score"] <= 0:
            continue
        suggestions.append({
            "id": oid,
            "label": other.get("label") or oid,
            "score": scored["score"],
            "reasons": scored["reasons"],
        })
    suggestions.sort(key=lambda s: (-s["score"], s["id"]))
    return suggestions


def _load_metadata(store_path: Optional[Path] = None) -> list[dict]:
    """Read every ingested project's CanonicalInput into a thin metadata dict.

    Mirrors the established ingest-store read pattern (topology/family metrics): the
    project-ingestion roots are the CanonicalInputs that carry a `project` name. Bridge
    request chains can also land in this store, so we skip anything without one.
    """
    path = Path(store_path) if store_path is not None else _INGEST_STORE
    metas: list[dict] = []
    seen: set[str] = set()
    if not path.exists():
        return metas
    store = ArtifactStore.from_log(path)
    for a in store.by_kind("CanonicalInput"):
        proj = a.payload.get("project")
        if not proj or proj in seen:
            continue
        seen.add(proj)
        metas.append({
            "id": proj,
            "languages": list(a.payload.get("languages") or []),
            "dependencies": list(a.payload.get("dependencies") or []),
            "code": a.payload.get("code") or {},
        })
    return metas


def conversation_suggestions(project_id: str,
                             store_path: Optional[Path] = None) -> list[dict]:
    """Top cross-project conversation suggestions for `project_id`, from real ingest state.

    Loads all ingested projects' metadata, finds the focus project, and ranks the rest by
    affinity. Returns [] if the project isn't ingested or nothing overlaps.
    """
    metas = _load_metadata(store_path)
    self_meta = next((m for m in metas if m["id"] == project_id), None)
    if self_meta is None:
        return []
    return rank_affinity(self_meta, metas)
