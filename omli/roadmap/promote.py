"""Recommend EXPLORE→CORE backlog promotions — a propose-only, gated reviewer.

The phi-split (``phi-split`` skill) splits backlog bets into **core** (must-fund, stability)
and **explore** (capped, proof-before-scale). A bet stays ``explore`` until the condition
that kept it capped is satisfied — but nothing periodically checks whether that has happened,
so a graduated bet sits at ``phi: explore`` until someone hand-flips it. This module closes
that loop the same way :mod:`omli.roadmap.reconcile` closes the roadmap-status loop — a hybrid
gate, evidence-grounded, never a guess.

It is the sibling of ``reconcile``, on a different axis:

  * ``reconcile`` asks *"did this requirement get delivered?"* → can auto-flip ``todo`` → ``done``.
  * ``promote``   asks *"has this EXPLORE bet earned CORE?"* → **never auto-flips.**

Why never auto-flip: a phi-class change is a **resource-allocation judgement**, not a hard fact
like "a branch merged = done." Under Primitive 5 (no auto-tuning; the Reflector suggests, humans
approve) a promotion is exactly the kind of behaviour-shaping change that must stay human-gated.
So every recommendation — at every confidence — is written to a review proposal
(``context/projects/<project>.phi-promote.proposed.yaml``); a human flips ``phi:`` in the
plan-of-record backlog. Nothing here self-promotes.

The gate is two-stage, mirroring the user's design (tokens gate → RAG ranks; Primitive 2):

  1. **Token gate (deterministic — decides ELIGIBILITY).** An explore item is eligible only if
     it *names* a concrete artifact (a file path or branch) that has actually **landed** in the
     project's git history — reusing reconcile's token extraction and git grounding. The reading:
     if a capped bet's groundwork is committed or its branch is merged, the bet has drawn real
     investment and is a candidate to graduate. An item that names no artifact is never inferred
     from prose — it costs no git call and is simply left alone (the same conservative bias
     reconcile takes with fuzzy requirements).

  2. **RAG rank (retrieval — ranks WHY + drafts the rationale).** For each eligible item, lexical
     RAG over the hub corpus (:func:`omli.mindmap.retrieve.retrieve` — stdlib TF-IDF, offline)
     surfaces how strongly OMLi's own artifacts/docs/notes already lean on the bet's subject. That
     evidence ranks the candidates and writes a human-readable rationale + citations into the
     proposal. It never gates: an eligible item with no corpus support still surfaces, just lower.

No pack/schema change: the backlog YAML is a Layer-B context file, ``phi`` already exists on
items, and the promotion trigger is *inferred* from landed artifacts rather than stored. (A future
author-declared ``promote_when:`` field would make triggers first-class — an additive, human-
approved change, deferred until inference proves too blunt.)
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

import yaml

from omli.beacon import beat
from omli.context.composer import hub_root
from omli.intake_backlog.store import load_backlog
from omli.mindmap.retrieve import retrieve as _default_retrieve
from omli.roadmap.collect import registered_projects
from omli.roadmap.propose import proposal_dir
from omli.roadmap.reconcile import (
    _branch_merged,
    _path_delivered,
    extract_tokens,
)
from omli.roadmap.staleness import _is_git_repo

# The phi-class this reviewer graduates from, and the one it recommends.
_FROM_PHI = "explore"
_TO_PHI = "core"

# Backlog statuses whose items are worth reviewing. A dropped item is dead; a still-clarifying
# item hasn't earned a phi class yet — only settled bets are promotion candidates.
_PROMOTABLE_STATUSES = ("ready", "promoted")

# Post-gate: retrieval hits below this TF-IDF score are noise, not evidence of corpus reliance.
_MIN_CORPUS_SCORE = 0.05

# A retriever is (query, k, *, root) -> list[{source,title,snippet,score}] — injected for tests.
Retriever = Callable[..., list[dict[str, Any]]]


@dataclass
class Recommendation:
    """One EXPLORE→CORE promotion candidate, with the evidence that surfaced it."""

    item_id: str
    title: str
    status: str
    confidence: float                 # 0..1, for ranking/display — never an auto-apply trigger
    band: str                         # strong | moderate | weak
    landed_paths: list[str] = field(default_factory=list)
    landed_branches: list[str] = field(default_factory=list)
    evidence: list[dict[str, Any]] = field(default_factory=list)  # retrieved corpus snippets
    rationale: str = ""


# --------------------------------------------------------------------------- #
# Pure scoring (unit-tested without git or a corpus).
# --------------------------------------------------------------------------- #

def promotion_confidence(*, branch_landed: bool, path_landed: bool,
                         corpus_hits: int, top_score: float) -> tuple[float, str]:
    """Combine the token signal with corpus support into a 0..1 confidence + band.

    Token base (the deterministic gate already guarantees at least one landed token, so the
    base is never zero): a merged branch is a stronger "the bet paid off" signal than a single
    committed file. Corpus support is a bonus, capped, and only counts above the noise floor.
    Pure — callers supply the grounded evidence.
    """
    base = 0.0
    if branch_landed and path_landed:
        base = 0.70
    elif branch_landed:
        base = 0.60
    elif path_landed:
        base = 0.40
    bonus = min(0.30, 0.10 * corpus_hits) if top_score >= _MIN_CORPUS_SCORE else 0.0
    conf = round(min(1.0, base + bonus), 3)
    band = "strong" if conf >= 0.6 else "moderate" if conf >= 0.4 else "weak"
    return conf, band


def _item_query(item: dict) -> str:
    """The searchable text of a backlog item — title + goal (the human intent), not history."""
    parts = [str(item.get("title", "")), str(item.get("goal", ""))]
    return " ".join(p for p in parts if p).strip()


def _item_token_text(item: dict) -> str:
    """Where artifact tokens may hide: the title, the goal, and the free text."""
    return " ".join(str(item.get(k, "")) for k in ("title", "goal", "text")).strip()


def _draft_rationale(rec_title: str, landed_branches: list[str], landed_paths: list[str],
                     evidence: list[dict[str, Any]]) -> str:
    """A one-line, human-readable why — the landed groundwork plus top corpus citations."""
    landed = []
    if landed_branches:
        landed.append("merged " + ", ".join(landed_branches))
    if landed_paths:
        landed.append("committed " + ", ".join(landed_paths))
    ground = "; ".join(landed) or "named groundwork landed"
    if evidence:
        cites = ", ".join(str(e.get("source", "?")) for e in evidence[:3])
        return (f"Groundwork landed ({ground}) and OMLi's corpus already leans on this "
                f"subject ({len(evidence)} hit(s): {cites}). Candidate to graduate to core.")
    return (f"Groundwork landed ({ground}); no strong corpus reliance yet. "
            f"Graduate only if the bet is now load-bearing.")


# --------------------------------------------------------------------------- #
# Gather recommendations for one project.
# --------------------------------------------------------------------------- #

def gather_promotions(project: str, proj_dir: Optional[str | Path],
                      hub: Optional[Path] = None, *,
                      retriever: Optional[Retriever] = None,
                      corpus_root: Optional[Path] = None) -> list[Recommendation]:
    """Every ``phi: explore`` item whose named groundwork has landed, ranked by corpus support.

    Deterministic eligibility (Stage 1): an item must name an artifact token that is grounded in
    the project's git history. Retrieval (Stage 2) only ranks and explains — never gates. Makes no
    git call for a token-less item. Returns [] for a non-repo project (nothing to ground).
    """
    hub = hub or hub_root()
    retrieve = retriever or _default_retrieve
    root = corpus_root or hub
    if not proj_dir or not _is_git_repo(proj_dir):
        return []

    already = _proposed_item_ids(project, hub)
    recs: list[Recommendation] = []
    for item in load_backlog(project, hub).get("items", []):
        if not isinstance(item, dict):
            continue
        if str(item.get("phi", "")).strip().lower() != _FROM_PHI:
            continue
        if str(item.get("status", "")).strip().lower() not in _PROMOTABLE_STATUSES:
            continue
        iid = str(item.get("id", ""))
        if iid in already:
            continue

        tok = extract_tokens(_item_token_text(item))
        if not tok["paths"] and not tok["branches"]:
            continue  # Stage 1: no artifact to ground — never inferred from prose

        landed_paths = [p for p in tok["paths"] if _path_delivered(proj_dir, p)]
        landed_branches = [b for b in tok["branches"] if _branch_merged(proj_dir, b)]
        if not landed_paths and not landed_branches:
            continue  # named artifacts, none landed — the bet's groundwork isn't in yet

        # Stage 2: rank + explain via lexical RAG over the hub corpus. Best-effort — a retrieval
        # failure must not drop an otherwise-eligible (token-grounded) candidate.
        try:
            hits = retrieve(_item_query(item), 5, root=root)
        except Exception:  # noqa: BLE001 - retrieval is the ranker, not the gate
            hits = []
        evidence = [h for h in hits if float(h.get("score", 0.0)) >= _MIN_CORPUS_SCORE]
        top = max((float(h.get("score", 0.0)) for h in evidence), default=0.0)

        conf, band = promotion_confidence(
            branch_landed=bool(landed_branches), path_landed=bool(landed_paths),
            corpus_hits=len(evidence), top_score=top)
        recs.append(Recommendation(
            item_id=iid, title=str(item.get("title", "")),
            status=str(item.get("status", "")), confidence=conf, band=band,
            landed_paths=landed_paths, landed_branches=landed_branches, evidence=evidence,
            rationale=_draft_rationale(str(item.get("title", "")), landed_branches,
                                       landed_paths, evidence)))

    recs.sort(key=lambda r: r.confidence, reverse=True)
    return recs


# --------------------------------------------------------------------------- #
# Propose — never touches the plan-of-record backlog.
# --------------------------------------------------------------------------- #

def phi_promote_proposal_path(project: str, hub: Optional[Path] = None) -> Path:
    """A dedicated proposal slot, distinct from the reconcile/roadmap slots so no wake clobbers it."""
    return proposal_dir(hub) / f"{project}.phi-promote.proposed.yaml"


def _proposed_item_ids(project: str, hub: Optional[Path] = None) -> set[str]:
    """Item ids already sitting in an open promotion proposal — so a re-run doesn't duplicate."""
    path = phi_promote_proposal_path(project, hub)
    if not path.exists():
        return set()
    try:
        doc = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError:
        return set()
    return {str(c.get("item_id", "")) for c in doc.get("candidates", []) if isinstance(c, dict)}


def load_promotion_candidates(project: str, hub: Optional[Path] = None) -> list[dict]:
    """The open promotion candidates for a project (empty when no proposal exists).

    Read side for the GUI: returns each candidate dict as written by
    :func:`write_promotion_proposal` (item_id, title, confidence, band, rationale, evidence).
    """
    path = phi_promote_proposal_path(project, hub)
    if not path.exists():
        return []
    try:
        doc = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError:
        return []
    cands = doc.get("candidates", [])
    return [c for c in cands if isinstance(c, dict)]


def resolve_candidate(project: str, item_id: str, hub: Optional[Path] = None) -> bool:
    """Remove one candidate from the open proposal (after a human approves or dismisses it).

    Rewrites the proposal file without the resolved item; deletes the file once empty so a
    consumed proposal leaves no stale surface. Returns True if a candidate was removed. This is
    the ONLY mutation the promote module makes to the proposal — the phi flip itself is a human
    act via ``store.set_item_phi`` (Primitive 5), never done here.
    """
    path = phi_promote_proposal_path(project, hub)
    if not path.exists():
        return False
    try:
        doc = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError:
        return False
    cands = [c for c in doc.get("candidates", []) if isinstance(c, dict)]
    kept = [c for c in cands if str(c.get("item_id")) != str(item_id)]
    if len(kept) == len(cands):
        return False
    if not kept:
        path.unlink()
        return True
    doc["candidates"] = kept
    header = (
        f"# PROPOSED phi promotions (explore -> core) for {project} — NOT auto-applied.\n"
        f"# A phi class is a resource-allocation judgement (Primitive 5: no auto-tuning), so\n"
        f"# nothing here self-promotes. Review each candidate's evidence, then flip phi: in\n"
        f"# context/projects/{project}.backlog.yaml by hand.\n"
    )
    path.write_text(header + yaml.safe_dump(doc, sort_keys=False, allow_unicode=True),
                    encoding="utf-8")
    return True


def write_promotion_proposal(project: str, recs: list[Recommendation],
                             hub: Optional[Path] = None,
                             *, now: Optional[datetime] = None) -> Path:
    """Write the EXPLORE→CORE candidates to a review proposal (never auto-applied)."""
    now = now or datetime.now(timezone.utc)
    path = phi_promote_proposal_path(project, hub)
    path.parent.mkdir(parents=True, exist_ok=True)
    doc = {
        "project": project,
        "kind": "phi-promotion-proposal",
        "generated_at": now.isoformat(),
        "candidates": [
            {"item_id": r.item_id, "title": r.title, "current_phi": _FROM_PHI,
             "proposed_phi": _TO_PHI, "current_status": r.status,
             "confidence": r.confidence, "band": r.band, "rationale": r.rationale,
             "evidence": {
                 "landed_paths": r.landed_paths, "landed_branches": r.landed_branches,
                 "corpus": [{"source": e.get("source"), "title": e.get("title"),
                             "score": e.get("score")} for e in r.evidence]}}
            for r in recs
        ],
    }
    header = (
        f"# PROPOSED phi promotions (explore -> core) for {project} — NOT auto-applied.\n"
        f"# A phi class is a resource-allocation judgement (Primitive 5: no auto-tuning), so\n"
        f"# nothing here self-promotes. Review each candidate's evidence, then flip phi: in\n"
        f"# context/projects/{project}.backlog.yaml by hand.\n"
    )
    path.write_text(header + yaml.safe_dump(doc, sort_keys=False, allow_unicode=True),
                    encoding="utf-8")
    return path


# --------------------------------------------------------------------------- #
# Run one project / the whole registry.
# --------------------------------------------------------------------------- #

def run_project(project: str, proj_dir: Optional[str | Path],
                hub: Optional[Path] = None, *,
                retriever: Optional[Retriever] = None) -> dict:
    """Review one project's explore backlog; write a proposal if anything is eligible."""
    recs = gather_promotions(project, proj_dir, hub, retriever=retriever)
    proposal = None
    if recs:
        proposal = str(write_promotion_proposal(project, recs, hub))
        beat(project, "phi-promote", "done",
             detail=f"{len(recs)} explore->core recommended", proposed=len(recs))
    return {
        "project": project,
        "proposed": len(recs),
        "proposal_path": proposal,
        "titles": [r.title for r in recs],
    }


def run_due(hub: Optional[Path] = None, *,
            projects: Optional[list[dict]] = None,
            retriever: Optional[Retriever] = None) -> list[dict]:
    """Review every registered project. One bad repo never aborts the sweep."""
    results: list[dict] = []
    for proj in (projects if projects is not None else registered_projects(hub)):
        try:
            r = run_project(proj["id"], proj.get("path"), hub, retriever=retriever)
        except Exception:  # noqa: BLE001 - one project must not break the sweep
            continue
        if r["proposed"]:
            results.append(r)
    return results


def main(argv: Optional[list[str]] = None) -> int:
    import argparse
    ap = argparse.ArgumentParser(
        prog="python -m omli.roadmap.promote",
        description="Recommend EXPLORE->CORE backlog promotions (propose-only, gated).")
    ap.add_argument("--project", default=None, help="only this project id (default: all)")
    args = ap.parse_args(argv)

    projects = None
    if args.project:
        projects = [p for p in registered_projects() if p["id"] == args.project] or \
                   [{"id": args.project, "path": None}]
    results = run_due(projects=projects)
    if not results:
        print("promote: nothing to recommend — no explore bet has landed groundwork awaiting review")
        return 0
    for r in results:
        print(f"promote: {r['project']} — {r['proposed']} explore->core recommended"
              + (f"  (proposal: {r['proposal_path']})" if r["proposal_path"] else ""))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
