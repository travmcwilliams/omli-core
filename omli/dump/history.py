"""Dump history — read back everything the dump board ever staged, and flag what still
needs a human answer.

The board's sort step is a SUGGESTION and writes nothing (Primitive 5), so an unstaged
sort lives only in the browser. ``stage_items`` is the one write: a CanonicalInput per
confirmed item. This module is the mirror of that write — a pure read over the artifact
store, so "what did I dump, and what is still waiting on me?" is answerable from the
chain alone (Primitive 3) after a refresh, a restart, or a week away.

Read-only by construction: nothing here writes, so history can never mutate a queued
item or resurrect a dropped one (Primitive 4). Where an item *is* comes from two places,
deliberately:

* the **artifact** — the immutable record of what was staged, and the only source for
  items that never reached a project backlog;
* the **project backlog YAML** — fresher, because a human may have answered clarifying
  questions on /backlog after staging. When both exist the backlog entry wins for
  answers and status; the artifact still owns text, pool, and provenance.

"Needs input" is derived from the packs — backlog-flagged pools (``intake_pools.yaml``)
and the clarify checklist (``backlog_intake.yaml``) — never from a pool id written here
(Primitive 1).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping, Optional

from omli.intake_backlog.clarify import Checklist, load_checklist, open_questions
from omli.intake_backlog.store import item_id, load_backlog

_ROOT = Path(__file__).resolve().parents[2]

# Test seams: tests monkeypatch these to tmp paths (backlog_routes precedent).
STORE_PATH: Path = _ROOT / "var" / "artifacts.jsonl"
HUB_PATH: Path = _ROOT

_DEFAULT_LIMIT = 200
# Backlog statuses that have moved past needing an answer. A dropped item is a decision,
# a promoted one fed a proposal, and a done one already happened — none should keep
# asking. Read from the entry, not inferred, so /backlog stays the single place those
# transitions happen.
_SETTLED = ("promoted", "dropped", "done")


def _rows(store_path: Path) -> list[tuple[int, Any]]:
    """Every staged intake artifact, paired with its position in the append-only log."""
    from omli.artifacts import SqliteArtifactIndex
    if not Path(store_path).exists():
        return []
    index = SqliteArtifactIndex.for_log(store_path)
    try:
        canonical = index.by_kind("CanonicalInput")
    finally:
        index.close()
    return [(i, a) for i, a in enumerate(canonical)
            if (a.payload or {}).get("kind") == "intake_item"]


def _backlogs(projects: set[str], hub: Path) -> dict[str, dict]:
    """Backlog entries by item id, for the projects actually represented in the history.

    Loaded once per call rather than per item: a long history is mostly a handful of
    projects, and a missing backlog file is an empty dict, not an error.
    """
    out: dict[str, dict] = {}
    for project in projects:
        if not project:
            continue
        for entry in load_backlog(project, hub)["items"]:
            if isinstance(entry, dict) and entry.get("id"):
                out[str(entry["id"])] = entry
    return out


def _needs_input(
    payload: Mapping[str, Any],
    entry: Optional[Mapping[str, Any]],
    *,
    backlog_pools: frozenset[str],
    checklist: Checklist,
) -> tuple[str, tuple[str, ...]]:
    """('' | 'no-project' | 'clarifying', open question fields) for one staged item.

    Only backlog-destined pools can need input — an item sorted to a non-backlog pool is
    filed context, with nothing to plan and nothing to ask.
    """
    if payload.get("pool") not in backlog_pools:
        return "", ()
    if entry is not None and str(entry.get("status", "")) in _SETTLED:
        return "", ()
    if not str(payload.get("project", "") or "").strip():
        # No project means it never reached a backlog: it surfaces as Unassigned on
        # /backlog and cannot be planned until someone says whose it is.
        return "no-project", ("project",)
    source: Mapping[str, Any] = entry if entry is not None else payload
    still_open = [q.field for q in open_questions(source, checklist) if q.required_for_ready]
    return ("clarifying", tuple(still_open)) if still_open else ("", ())


def staged_items(
    *,
    store_path: Optional[str | Path] = None,
    hub: Optional[str | Path] = None,
    pool: str = "",
    project: str = "",
    query: str = "",
    limit: int = _DEFAULT_LIMIT,
) -> list[dict[str, Any]]:
    """Everything /dump has staged, newest first. Pure read — no writes, no model call.

    ``query`` is a plain case-insensitive substring over the note and its label; the
    filters compose (pool AND project AND query). ``limit`` keeps the newest N, so the
    default view of a long history is the recent tail, not a truncated head.
    """
    from omli.dump.sort import load_pools

    store = Path(store_path) if store_path else STORE_PATH
    hub_path = Path(hub) if hub else HUB_PATH
    rows = _rows(store)
    if not rows:
        return []

    backlog_pools = frozenset(load_pools().backlog_ids)
    checklist = load_checklist()
    entries = _backlogs({str((a.payload or {}).get("project", "")) for _, a in rows}, hub_path)
    needle = query.strip().lower()

    out: list[dict[str, Any]] = []
    for pos, art in rows:
        p = art.payload
        if pool and p.get("pool") != pool:
            continue
        if project and str(p.get("project", "")) != project:
            continue
        if needle and needle not in f"{p.get('text', '')}\n{p.get('label', '')}".lower():
            continue
        ref = str(p.get("source_ref", ""))
        entry = entries.get(item_id(ref)) if ref else None
        flag, open_fields = _needs_input(p, entry, backlog_pools=backlog_pools,
                                         checklist=checklist)
        out.append({
            "artifact_id": art.id,
            "created_at": art.created_at,
            "text": str(p.get("text", "")),
            "label": str(p.get("label", "")),
            "pool": str(p.get("pool", "")),
            "phi": str(p.get("phi", "")),
            "project": str(p.get("project", "")),
            "tags": [str(t) for t in (p.get("tags") or [])],
            "answers": dict(entry.get("answers") or {}) if entry else dict(p.get("answers") or {}),
            "source_ref": ref,
            "backlog_id": item_id(ref) if ref else "",
            # Where it actually is: in a project backlog (with that entry's status), or
            # still artifact-only in the review queue.
            "landed": "backlog" if entry else "queue",
            "backlog_status": str(entry.get("status", "")) if entry else "",
            "needs_input": flag,
            "open_questions": list(open_fields),
            "_pos": pos,
        })

    # Newest first. created_at is the primary key; log position breaks ties, so items
    # staged inside the same clock tick keep the order they were written in.
    out.sort(key=lambda d: (d["created_at"], d["_pos"]), reverse=True)
    for d in out:
        d.pop("_pos")
    return out[:limit] if limit and limit > 0 else out


def needs_input_items(**kwargs: Any) -> list[dict[str, Any]]:
    """The staged items still waiting on a human — the dump backlog.

    Same filters as :func:`staged_items`; this is the subset a person can act on.
    """
    return [i for i in staged_items(**kwargs) if i["needs_input"]]


def counts(items: list[dict[str, Any]]) -> dict[str, int]:
    """Headline numbers for the history panel (total, and each needs-input reason)."""
    out = {"total": len(items), "no_project": 0, "clarifying": 0, "settled": 0}
    for i in items:
        if i["needs_input"] == "no-project":
            out["no_project"] += 1
        elif i["needs_input"] == "clarifying":
            out["clarifying"] += 1
        else:
            out["settled"] += 1
    return out
