"""Feed ready backlog items to the roadmap builder — always as a PROPOSAL.

The gate sandwich (Primitive 2), with the deterministic path as the floor:

  pre  : select the project's ready items (optionally one sub-scope) and build a
         deterministic proposal from them — one all-todo sprint per sub-scope group.
  call : optionally hand the items to the RAG author (`omli.roadmap.author`) as extra
         grounding for a full model-drafted plan.
  post : `ensure_items_present` — every ready item must appear as a requirement in
         whatever came back (missing ones are appended to a catch-all sprint); any
         model failure ships the deterministic proposal. The model is never the last
         decision-maker on what enters the proposal.

Sub-project roadmaps are the approved convention: sprints prefixed "<sub> — " inside
the project's single proposal file, promotable by hand into the existing
``context/projects/<name>.roadmap.yaml``. After writing the proposal, the items that
fed it flip to ``promoted`` with the proposal path recorded.

Every requirement built from a backlog item carries ``ref: <backlog id>``. A backlog title
is a user's suggestion sentence and names no file or branch, so without a ref such a
requirement can never be grounded by ``omli.roadmap.reconcile`` and sits at ``todo`` forever
after the work ships. The ref is the stable token the delivering commit asserts::

    Roadmap: <project>/<ref>
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

from omli.intake_backlog.store import mark_promoted, ready_items
from omli.roadmap.author import _norm_title, author_proposal
from omli.roadmap.collect import project_dir
from omli.roadmap.propose import write_proposal
from omli.viz.roadmap import _stats

Generate = Callable[[str], str]

_GOAL_CLAMP = 300
DEFAULT_GROUP = "Backlog intake"     # the un-scoped sprint group (also used by options.py)
_DEFAULT_GROUP = DEFAULT_GROUP       # back-compat alias for internal callers


def backlog_grounding(items: list[dict]) -> list[str]:
    """One must-plan line per ready item, for the author prompt."""
    lines = []
    for e in items:
        scope = (e.get("scope") or {}).get("sub") or "whole project"
        goal = str(e.get("goal", "")).strip()
        line = f"- [{e.get('phi', '?')}] {e.get('title', '')} (scope: {scope})"
        if goal:
            line += f" — goal: {goal}"
        lines.append(line)
    return lines


def _requirement(item: dict) -> dict:
    """One requirement from one backlog item, carrying the ref that makes it reconcilable."""
    req = {"title": str(item.get("title", "")), "status": "todo"}
    ref = str(item.get("id", "") or "").strip()
    if ref:
        req["ref"] = ref
    return req


def deterministic_proposal(project: str, items: list[dict], *,
                           sub: Optional[str] = None,
                           now: Optional[datetime] = None) -> dict:
    """The no-model proposal: ready items grouped by sub-scope into all-todo sprints."""
    now = now or datetime.now(timezone.utc)
    groups: dict[str, list[dict]] = {}
    for e in items:
        key = str((e.get("scope") or {}).get("sub", "")).strip()
        groups.setdefault(key, []).append(e)

    sprints = []
    for key in sorted(groups, key=lambda k: (k != "", k)):   # whole-project group first
        batch = groups[key]
        name = f"{key} — {_DEFAULT_GROUP}" if key else _DEFAULT_GROUP
        goal = "; ".join(g for g in (str(e.get("goal", "")).strip() for e in batch) if g)
        sprints.append({
            "name": name,
            "status": "todo",
            "goal": goal[:_GOAL_CLAMP],
            "requirements": [_requirement(e) for e in batch],
        })
    return {
        "project": project,
        "sprints": sprints,
        "_meta": {
            "kind": "roadmap-proposal",
            "generated_at": now.isoformat(),
            "generated_from": "backlog-deterministic",
            "proposed_stats": _stats(sprints),
        },
    }


def ensure_items_present(proposal: dict, items: list[dict]) -> tuple[dict, int]:
    """Deterministic post-gate: append any ready item missing from the proposal.

    Matching is by normalized title against every requirement. Missing items land in a
    final catch-all sprint so a model draft can never silently drop backlog work.
    Returns (proposal, n_appended).
    """
    sprints = proposal.get("sprints") or []
    have = {_norm_title(r.get("title", ""))
            for sp in sprints for r in (sp.get("requirements") or [])}
    missing = [e for e in items if _norm_title(str(e.get("title", ""))) not in have]
    if missing:
        sprints = list(sprints) + [{
            "name": f"{_DEFAULT_GROUP} — unplaced items",
            "status": "todo",
            "goal": "Backlog items the draft did not place; slot them where they belong.",
            "requirements": [_requirement(e) for e in missing],
        }]
        proposal = {**proposal, "sprints": sprints}
    return proposal, len(missing)


def stamp_refs(proposal: dict, items: list[dict]) -> dict:
    """Deterministic post-gate: every requirement matching a fed item carries that item's ref.

    The deterministic floor stamps refs as it builds. A model-authored draft writes its own
    titles, so its requirements arrive bare — this backfills them by normalized title, which
    is the same matching ``ensure_items_present`` uses. Without it, taking the model path
    would silently cost the reconciler its only handle on prose requirements.
    """
    by_title = {}
    for e in items:
        ref = str(e.get("id", "") or "").strip()
        if ref:
            by_title.setdefault(_norm_title(str(e.get("title", ""))), ref)
    if not by_title:
        return proposal
    sprints = []
    for sp in proposal.get("sprints") or []:
        reqs = []
        for r in sp.get("requirements") or []:
            if isinstance(r, dict) and not r.get("ref"):
                ref = by_title.get(_norm_title(str(r.get("title", ""))))
                r = {**r, "ref": ref} if ref else r
            reqs.append(r)
        sprints.append({**sp, "requirements": reqs})
    return {**proposal, "sprints": sprints}


def prefix_sprints(proposal: dict, sub: str) -> dict:
    """Sub-scope builds: every sprint name carries the sub-scope prefix."""
    prefix = f"{sub} — "
    sprints = [
        sp if str(sp.get("name", "")).startswith(prefix)
        else {**sp, "name": f"{prefix}{sp.get('name', '')}"}
        for sp in (proposal.get("sprints") or [])
    ]
    return {**proposal, "sprints": sprints}


def build_backlog_proposal(
    project: str,
    *,
    sub: Optional[str] = None,
    hub: Optional[Path] = None,
    generate: Optional[Generate] = None,
    engine_label: str = "offline",
    actor: str = "",
    now: Optional[datetime] = None,
) -> dict:
    """Turn the project's ready backlog items into a roadmap proposal file.

    ``sub=None`` builds full-project scope (all ready items); ``sub="X"`` builds only
    that sub-scope, with every sprint prefixed "X — ". Returns a result dict; on
    success the fed items are marked ``promoted`` with the proposal path.
    """
    items = ready_items(project, sub=sub, hub=hub)
    if not items:
        scope = f"sub-scope {sub!r}" if sub else "project scope"
        return {"ok": False, "error": f"no ready backlog items for {project} ({scope})"}

    proposal = deterministic_proposal(project, items, sub=sub, now=now)
    if generate is not None:
        authored = author_proposal(
            project, project_dir(project, hub), hub,
            generate=generate, engine_label=engine_label, now=now,
            extra_grounding=backlog_grounding(items),
            extra_grounding_title="BACKLOG ITEMS TO PLAN (each must appear as a requirement)",
        )
        if authored.get("_meta", {}).get("generated_from") == "rag-claude":
            proposal = authored      # model draft accepted; post-gate still runs below

    proposal, appended = ensure_items_present(proposal, items)
    proposal = stamp_refs(proposal, items)
    if sub:
        proposal = prefix_sprints(proposal, sub)

    ids = [str(e.get("id")) for e in items]
    meta = proposal.setdefault("_meta", {})
    meta.update({
        "generated_from_backlog": True,
        "backlog_scope": sub or "project",
        "backlog_item_ids": ids,
        "backlog_items_appended_by_gate": appended,
        "engine": engine_label,
        "proposed_stats": _stats(proposal.get("sprints") or []),
    })

    path = write_proposal(project, proposal, hub)
    promoted = mark_promoted(project, ids, str(path), hub=hub, actor=actor, now=now)
    stats = meta["proposed_stats"]
    return {
        "ok": True,
        "proposal_path": str(path),
        "promoted": promoted,
        "generated_from": meta.get("generated_from", ""),
        "sprints": stats.get("sprints", len(proposal.get("sprints") or [])),
        "requirements": stats.get("total", 0),
        "appended_by_gate": appended,
    }
