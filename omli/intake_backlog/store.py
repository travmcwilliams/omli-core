"""Per-project backlog store — canonical, git-tracked YAML beside the roadmap plan-of-record.

``context/projects/<name>.backlog.yaml`` is the human-visible backlog a project's dumped
ideas land in (same "context file" class as ``<name>.roadmap.yaml``). Dump-staged artifacts
(CanonicalInput ``kind=intake_item``) remain the immutable provenance roots; every backlog
item references its root via ``source_ref`` and keeps an append-only ``history`` trail, so
the artifact chain is never mutated and every status change is attributable.

Statuses: ``clarifying`` (required questions open) -> ``ready`` (roadmap-buildable) ->
``promoted`` (fed into a roadmap proposal; ``proposal_path`` records where) | ``dropped``
| ``done`` (the human says the work already happened — no proposal needed).
``upsert_items`` is idempotent by item id (a stable hash of the dump ``source_ref``), so
re-staging the same note never duplicates and never resurrects promoted/dropped/done items.
"""

from __future__ import annotations

import hashlib
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional

import yaml

from omli.context.composer import hub_root
from omli.dump.sort import PoolTaxonomy, item_source_ref, load_pools
from omli.intake_backlog.clarify import Checklist, answer_of, is_ready, load_checklist
from omli.tags import load_tag_registry

BACKLOG_STATUSES = ("clarifying", "ready", "promoted", "dropped", "done")
_MUTABLE = ("clarifying", "ready")


def backlog_path(project: str, hub: Optional[Path] = None) -> Path:
    return (hub or hub_root()) / "context" / "projects" / f"{project}.backlog.yaml"


def item_id(source_ref: str) -> str:
    """Stable backlog id for a dump item: 'blg-' + sha256(source_ref)[:12]."""
    return "blg-" + hashlib.sha256(str(source_ref).encode("utf-8")).hexdigest()[:12]


def _now_iso(now: Optional[datetime]) -> str:
    return (now or datetime.now(timezone.utc)).isoformat()


def _slug(text: str) -> str:
    """A short, url-safe slug for synthesizing a manual provenance ref."""
    import re
    s = re.sub(r"[^a-z0-9]+", "-", str(text).strip().lower()).strip("-")
    return (s or "item")[:48]


def load_backlog(project: str, hub: Optional[Path] = None) -> dict:
    """The project's backlog dict ({'project', 'items': [...]}); empty when no file yet."""
    path = backlog_path(project, hub)
    if not path.exists():
        return {"project": project, "items": []}
    data: Any = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        return {"project": project, "items": []}
    items = data.get("items")
    return {"project": str(data.get("project", project)),
            "items": items if isinstance(items, list) else []}


def save_backlog(project: str, data: dict, hub: Optional[Path] = None) -> Path:
    """Atomically write the backlog YAML (tmp + os.replace) with an explanatory header."""
    path = backlog_path(project, hub)
    path.parent.mkdir(parents=True, exist_ok=True)
    header = (
        f"# Backlog for {project} — dumped ideas awaiting clarification / roadmap builds.\n"
        f"# Maintained by omli.intake_backlog (dump promote step). Statuses: clarifying ->\n"
        f"# ready -> promoted (into a roadmap PROPOSAL; promotion to the plan-of-record\n"
        f"# stays human) | dropped. Items reference their immutable dump artifact roots.\n"
    )
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(header + yaml.safe_dump(data, sort_keys=False, allow_unicode=True),
                   encoding="utf-8")
    os.replace(tmp, path)
    return path


def _history(entry: dict, *, actor: str, event: str, detail: str, now: Optional[datetime]) -> None:
    entry.setdefault("history", []).append(
        {"ts": _now_iso(now), "actor": actor or "unknown", "event": event, "detail": detail})


def _project_scope_goal(entry: dict, checklist: Checklist) -> None:
    """Re-project scope/goal/status from the raw answers (one writer, no drift)."""
    level = answer_of(entry, "scope_level")
    sub = answer_of(entry, "scope_sub") if level == "subproject" else ""
    entry["scope"] = {"level": level, "sub": sub}
    entry["goal"] = answer_of(entry, "goal")
    entry["status"] = "ready" if is_ready(entry, checklist) else "clarifying"


def upsert_items(
    project: str,
    items: Iterable[Mapping[str, Any]],
    *,
    checklist: Optional[Checklist] = None,
    hub: Optional[Path] = None,
    actor: str = "",
    now: Optional[datetime] = None,
) -> dict:
    """Add/merge dump items into the project backlog; idempotent by item id.

    New items enter as ``ready`` or ``clarifying`` (checklist decides). Existing
    clarifying/ready items merge any new non-empty answers and recompute status;
    promoted/dropped items are left untouched (a re-dump never resurrects them).
    """
    checklist = checklist or load_checklist()
    data = load_backlog(project, hub)
    by_id = {str(e.get("id")): e for e in data["items"] if isinstance(e, dict)}
    added = updated = 0
    ids: list[str] = []

    for it in items:
        text = str(it.get("text", "")).strip()
        pool = str(it.get("pool", "")).strip()
        if not text or not pool:
            continue
        ref = str(it.get("source_ref") or item_source_ref(pool, text))
        iid = item_id(ref)
        ids.append(iid)
        answers = {str(k): str(v).strip() for k, v in (it.get("answers") or {}).items()
                   if str(v).strip()} if isinstance(it.get("answers"), Mapping) else {}

        entry = by_id.get(iid)
        if entry is None:
            entry = {
                "id": iid,
                "title": str(it.get("label", "")) or text[:80],
                "text": text,
                "scope": {"level": "", "sub": ""},
                "goal": "",
                "tags": [str(t) for t in (it.get("tags") or [])],
                "attachments": [str(a) for a in (it.get("attachments") or []) if str(a).strip()],
                "phi": str(it.get("phi", "")),
                "status": "clarifying",
                "source_ref": ref,
                "project": project,           # lets answer_of treat 'project' as answered
                "answers": answers,
                "proposal_path": "",
                "created": _now_iso(now),
                "updated": _now_iso(now),
                "history": [],
            }
            _project_scope_goal(entry, checklist)
            _history(entry, actor=actor, event="staged", detail=entry["status"], now=now)
            data["items"].append(entry)
            by_id[iid] = entry
            added += 1
            continue

        if entry.get("status") not in _MUTABLE:
            continue                          # promoted/dropped stay as-is (idempotent)
        merged = {k: v for k, v in answers.items() if v and not answer_of(entry, k)}
        if not merged:
            continue
        entry.setdefault("answers", {}).update(merged)
        _project_scope_goal(entry, checklist)
        entry["updated"] = _now_iso(now)
        _history(entry, actor=actor, event="answered",
                 detail=f"{', '.join(sorted(merged))} -> {entry['status']}", now=now)
        updated += 1

    save_backlog(project, data, hub)
    batch = _counts([by_id[i] for i in ids if i in by_id])
    return {"added": added, "updated": updated, "ids": ids,
            "ready": batch.get("ready", 0), "clarifying": batch.get("clarifying", 0)}


def add_item(
    project: str,
    *,
    title: str = "",
    text: str = "",
    answers: Optional[Mapping[str, str]] = None,
    phi: str = "",
    source_ref: str = "",
    checklist: Optional[Checklist] = None,
    hub: Optional[Path] = None,
    actor: str = "",
    now: Optional[datetime] = None,
) -> dict:
    """File a NEW backlog item directly (human/CLI-authored, not dump-staged).

    Routes through :func:`upsert_items` so status (``ready`` vs ``clarifying``) is
    computed by the SAME deterministic clarify checklist as dump-staged items — no
    second code path decides readiness. Provenance stays honest: when no
    ``source_ref`` is given we synthesize a ``cli://<project>/<slug>`` ref (never a
    ``dump://`` one, which would imply a dump artifact that does not exist).
    Idempotent by that ref: re-filing the same title/text updates in place rather
    than duplicating. Returns the resulting entry.
    """
    text = str(text).strip()
    if not text:
        raise ValueError("backlog item text required")
    ref = str(source_ref).strip() or f"cli://{project}/{_slug(title or text)}"
    item = {
        "label": str(title).strip() or text[:80],
        "text": text,
        "pool": "manual",          # not persisted on the entry; satisfies upsert's guard
        "source_ref": ref,
        "phi": str(phi or ""),
        "answers": {str(k): str(v) for k, v in (answers or {}).items()},
    }
    upsert_items(project, [item], checklist=checklist, hub=hub, actor=actor, now=now)
    data = load_backlog(project, hub)
    entry = _find(data, item_id(ref))
    if entry is None:  # pragma: no cover - upsert just wrote it
        raise RuntimeError(f"add_item: {ref} did not persist")
    return entry


def _find(data: dict, iid: str) -> Optional[dict]:
    for e in data["items"]:
        if isinstance(e, dict) and str(e.get("id")) == iid:
            return e
    return None


def answer_item(
    project: str,
    iid: str,
    answers: Mapping[str, str],
    *,
    checklist: Optional[Checklist] = None,
    hub: Optional[Path] = None,
    actor: str = "",
    now: Optional[datetime] = None,
) -> Optional[dict]:
    """Merge answers into one item (clarifying/ready only) and recompute its status.

    Returns the updated entry, or None when the id is unknown or the item immutable.
    """
    checklist = checklist or load_checklist()
    data = load_backlog(project, hub)
    entry = _find(data, iid)
    if entry is None or entry.get("status") not in _MUTABLE:
        return None
    incoming = {str(k): str(v).strip() for k, v in answers.items() if str(v).strip()}
    if incoming:
        entry.setdefault("answers", {}).update(incoming)
    _project_scope_goal(entry, checklist)
    entry["updated"] = _now_iso(now)
    _history(entry, actor=actor, event="answered",
             detail=f"{', '.join(sorted(incoming)) or '(none)'} -> {entry['status']}", now=now)
    save_backlog(project, data, hub)
    return entry


def drop_item(
    project: str,
    iid: str,
    *,
    reason: str = "",
    hub: Optional[Path] = None,
    actor: str = "",
    now: Optional[datetime] = None,
) -> Optional[dict]:
    """Mark one clarifying/ready item dropped. Returns the entry, or None if not droppable."""
    data = load_backlog(project, hub)
    entry = _find(data, iid)
    if entry is None or entry.get("status") not in _MUTABLE:
        return None
    entry["status"] = "dropped"
    entry["updated"] = _now_iso(now)
    _history(entry, actor=actor, event="dropped", detail=reason or "no reason given", now=now)
    save_backlog(project, data, hub)
    return entry


def mark_done(
    project: str,
    iid: str,
    *,
    note: str = "",
    hub: Optional[Path] = None,
    actor: str = "",
    now: Optional[datetime] = None,
) -> Optional[dict]:
    """Mark one clarifying/ready item done — the human's "this already happened" call.

    Modeled on :func:`drop_item`: a terminal decision recorded as one appended,
    attributable history event (actor + timestamp + note); no prior event is touched
    (Primitive 4 — append, never mutate). Distinct from ``dropped`` ("should not be
    done") and ``promoted`` ("fed a roadmap proposal"): ``done`` says the work exists
    already, so the item stops asking for input without pretending a decision it
    didn't make. Returns the entry, or None when unknown or already immutable.
    """
    data = load_backlog(project, hub)
    entry = _find(data, iid)
    if entry is None or entry.get("status") not in _MUTABLE:
        return None
    entry["status"] = "done"
    entry["updated"] = _now_iso(now)
    _history(entry, actor=actor, event="done",
             detail=note or "marked done already", now=now)
    save_backlog(project, data, hub)
    return entry


def tag_item(
    project: str,
    iid: str,
    tag_ids: Iterable[str],
    *,
    hub: Optional[Path] = None,
    actor: str = "",
    now: Optional[datetime] = None,
) -> Optional[dict]:
    """Add controlled tags to one item. Allowed on ANY status; additive only.

    Humans tag; the vocabulary is data. Every id must already exist as an ``active`` tag in
    the Tag Registry (``packs/tag_registry.example.yaml``) — an unknown or deprecated id
    raises rather than quietly inventing vocabulary, because a registry that grows by
    side effect is not a controlled vocabulary (Primitive 1, and the registry's own rule
    that the catalog only grows by human sign-off in a new ``registry_version``).

    Additive by construction: tags are unioned with what is already there and the field is
    re-sorted, so this can never drop a tag someone else applied. Untagging is deliberately
    absent — it is a different, rarer decision and would need its own reviewed path.

    Returns the updated entry, None when the id is unknown or nothing new was added, and
    raises ``ValueError`` when a tag id is not in the registry.
    """
    wanted = sorted({str(t).strip() for t in tag_ids if str(t).strip()})
    if not wanted:
        return None
    _require_known_tags(wanted, hub)

    data = load_backlog(project, hub)
    entry = _find(data, iid)
    if entry is None:
        return None
    current = [str(t) for t in (entry.get("tags") or [])]
    merged = sorted(set(current) | set(wanted))
    if merged == sorted(current):
        return None                       # already carries them; no empty history event
    entry["tags"] = merged
    entry["updated"] = _now_iso(now)
    _history(entry, actor=actor, event="tagged",
             detail=", ".join(t for t in wanted if t not in current), now=now)
    save_backlog(project, data, hub)
    return entry


def _require_known_tags(tag_ids: Iterable[str], hub: Optional[Path] = None) -> None:
    """Fail closed on any tag id the Tag Registry does not already carry as active."""
    path = (hub or hub_root()) / "packs" / "tag_registry.example.yaml"
    if not path.exists():
        raise ValueError(
            f"no Tag Registry at {path}: refusing to apply an unverifiable tag")
    registry = load_tag_registry(path)
    for tag_id in tag_ids:
        tag = registry.tags.get(tag_id)
        if tag is None:
            raise ValueError(
                f"unknown tag {tag_id!r}: not in the Tag Registry "
                f"({registry.registry_version}). Adopt it in a NEW registry_version "
                f"with human sign-off before applying it.")
        if tag.status != "active":
            raise ValueError(f"tag {tag_id!r} is {tag.status!r}, not active")


def comment_item(
    project: str,
    iid: str,
    text: str,
    *,
    hub: Optional[Path] = None,
    actor: str = "",
    now: Optional[datetime] = None,
) -> Optional[dict]:
    """Append an operator comment to one item's history. Allowed on ANY status.

    The one write path deliberately NOT gated by ``_MUTABLE``, because the primitive it
    answers to says append: P4 forbids *mutating* an item, and a ``commented`` event
    mutates nothing — scope, answers, and status are untouched, and the note is
    attributable and ordered like every other event.

    Immutable items are exactly the case that needs this. A ``promoted`` item whose work
    drifted (done elsewhere, superseded, or parked on a human step) cannot be corrected
    through ``answer_item``, so the next session that opens it re-derives the drift from
    scratch. The comment is what tells it — ``work()`` feeds these into the seeded prompt.

    Returns the updated entry, or None when the id is unknown or the text is empty.
    """
    text = str(text).strip()
    if not text:
        return None
    data = load_backlog(project, hub)
    entry = _find(data, iid)
    if entry is None:
        return None
    # `updated` tracks last activity on the record, and a comment IS activity — a stale
    # stamp beside a fresh note would be the dishonest half of this write.
    entry["updated"] = _now_iso(now)
    _history(entry, actor=actor, event="commented", detail=text, now=now)
    save_backlog(project, data, hub)
    return entry


_PHI_CLASSES = ("", "core", "explore")


def set_item_phi(
    project: str,
    iid: str,
    phi: str,
    *,
    hub: Optional[Path] = None,
    actor: str = "",
    now: Optional[datetime] = None,
) -> Optional[dict]:
    """Set one item's phi class (core/explore) — a HUMAN-approved decision, allowed on ANY status.

    This is the write the phi-promotion recommender (``omli.roadmap.promote``) deliberately does
    NOT own: the recommender only proposes, and Primitive 5 requires a human to approve a
    resource-allocation change. So this path exists for that human act — invoked from the backlog
    GUI's Approve button, stamped with the operator as ``actor``. The change is recorded as an
    append-only ``phi-set`` history event (old -> new); nothing else on the item is touched.

    Returns the updated entry, or None for an unknown id or an invalid phi class.
    """
    phi = str(phi).strip().lower()
    if phi not in _PHI_CLASSES:
        return None
    data = load_backlog(project, hub)
    entry = _find(data, iid)
    if entry is None:
        return None
    old = str(entry.get("phi", ""))
    entry["phi"] = phi
    entry["updated"] = _now_iso(now)
    _history(entry, actor=actor, event="phi-set", detail=f"{old or 'unset'} -> {phi or 'unset'}",
             now=now)
    save_backlog(project, data, hub)
    return entry


def comments_of(entry: Mapping[str, Any]) -> list[dict]:
    """The item's comments, oldest first — the ``commented`` slice of its history."""
    return [dict(h) for h in (entry.get("history") or [])
            if isinstance(h, Mapping) and h.get("event") == "commented"]


def mark_promoted(
    project: str,
    ids: Iterable[str],
    proposal_path: str,
    *,
    hub: Optional[Path] = None,
    actor: str = "",
    now: Optional[datetime] = None,
) -> int:
    """Flip the given ready items to promoted, recording the proposal they fed. Returns n."""
    data = load_backlog(project, hub)
    want = set(ids)
    n = 0
    for entry in data["items"]:
        if not isinstance(entry, dict) or str(entry.get("id")) not in want:
            continue
        if entry.get("status") != "ready":
            continue
        entry["status"] = "promoted"
        entry["proposal_path"] = str(proposal_path)
        entry["updated"] = _now_iso(now)
        _history(entry, actor=actor, event="promoted", detail=str(proposal_path), now=now)
        n += 1
    if n:
        save_backlog(project, data, hub)
    return n


def ready_items(project: str, *, sub: Optional[str] = None,
                hub: Optional[Path] = None) -> list[dict]:
    """The project's ready items, optionally filtered to one sub-scope (exact match)."""
    out = []
    for e in load_backlog(project, hub)["items"]:
        if not isinstance(e, dict) or e.get("status") != "ready":
            continue
        if sub is not None and str((e.get("scope") or {}).get("sub", "")) != sub:
            continue
        out.append(e)
    return out


def _counts(items: list) -> dict[str, int]:
    counts: dict[str, int] = {}
    for e in items:
        if isinstance(e, dict):
            s = str(e.get("status", ""))
            counts[s] = counts.get(s, 0) + 1
    return counts


def all_item_ids(hub: Optional[Path] = None) -> set[str]:
    """Every backlog item id across all projects — for 'is this dump item placed yet?'."""
    root = (hub or hub_root()) / "context" / "projects"
    ids: set[str] = set()
    if not root.is_dir():
        return ids
    for path in root.glob("*.backlog.yaml"):
        project = path.name[: -len(".backlog.yaml")]
        for e in load_backlog(project, hub)["items"]:
            if isinstance(e, dict) and e.get("id"):
                ids.add(str(e["id"]))
    return ids


def backlog_projects(hub: Optional[Path] = None) -> list[dict]:
    """Every project with a backlog file -> [{'project', 'counts': {status: n}}], sorted."""
    root = (hub or hub_root()) / "context" / "projects"
    out: list[dict] = []
    if not root.is_dir():
        return out
    for path in sorted(root.glob("*.backlog.yaml")):
        project = path.name[: -len(".backlog.yaml")]
        out.append({"project": project, "counts": _counts(load_backlog(project, hub)["items"])})
    return out


def stage_to_backlog(
    items: Iterable[Mapping[str, Any]],
    *,
    tax: Optional[PoolTaxonomy] = None,
    checklist: Optional[Checklist] = None,
    hub: Optional[Path] = None,
    actor: str = "",
    now: Optional[datetime] = None,
) -> dict:
    """Route staged dump items into per-project backlogs (the promote step's first half).

    Pure pipeline hook (no FastAPI): only items in pack-flagged backlog pools count;
    items without a project stay artifact-only (they surface as "Unassigned" for later
    assignment) and are tallied as ``skipped_no_project``.
    """
    tax = tax or load_pools()
    checklist = checklist or load_checklist()
    backlog_pools = set(tax.backlog_ids)
    per_project: dict[str, list[Mapping[str, Any]]] = {}
    skipped = 0
    for it in items:
        if str(it.get("pool", "")).strip() not in backlog_pools:
            continue
        project = str(it.get("project", "")).strip()
        if not project:
            skipped += 1
            continue
        per_project.setdefault(project, []).append(it)

    projects: dict[str, dict] = {}
    upserted = ready = clarifying = 0
    for project, batch in per_project.items():
        result = upsert_items(project, batch, checklist=checklist, hub=hub,
                              actor=actor, now=now)
        projects[project] = result
        upserted += result["added"] + result["updated"]
        ready += result["ready"]
        clarifying += result["clarifying"]

    return {"upserted": upserted, "ready": ready, "clarifying": clarifying,
            "skipped_no_project": skipped, "projects": projects}
