"""Routes for the /backlog page — list, answer, comment, drop, done, archive, assign,
build-roadmap: per-project idea backlogs from the dump promote step.

The dump board stages ideas as immutable intake artifacts; ``omli.intake_backlog``
routes the backlog-pool ones into ``context/projects/<name>.backlog.yaml``. This surface
lets a human work that backlog: answer the clarify checklist, comment on items, drop or
archive them, assign the project-less strays, and trigger a roadmap build — which only
ever writes a PROPOSAL (``context/projects/proposals/``); promotion into the
plan-of-record stays a human act.

Three ways to say "not this, not now", deliberately distinct — collapsing them would
lose the difference between a decision and a preference:

* **priority** — the filer's urgency call. A pack-defined clarify answer
  (``packs/backlog_intake.yaml``), so it rides the normal answer route and is
  optional: an unprioritized item is still plannable.
* **dropped** — a decision ("this should not be done"), an attributable, append-only
  history event in the store. Terminal and immutable.
* **archived** — a view preference ("stop showing me this"), mutable UI state in
  ``var/`` (``omli.viz.backlog_archive``). Never enters the artifact chain, and so
  works on the promoted/dropped items the store treats as immutable.

Kept out of ``server.py`` as an ``APIRouter`` (lessons/procs precedent). The server's
auth-gate middleware covers every route here, so actor stamps are real signed-in users.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Optional

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, JSONResponse

from omli.intake_backlog.clarify import load_checklist, open_questions, question_dicts
from omli.intake_backlog.store import (
    all_item_ids,
    answer_item,
    backlog_projects,
    comment_item,
    comments_of,
    drop_item,
    item_id,
    load_backlog,
    mark_done,
    ready_items,
    set_item_phi,
    upsert_items,
)
from omli.viz.backlog_archive import archived_ids, set_archived
from omli.viz.task_prompt import task_prompt

MAX_COMMENT = 2000   # a comment rides into a seeded prompt; keep it a note, not a payload

_REPO = Path(__file__).resolve().parents[2]
_BACKLOG_PAGE = _REPO / "warehouse" / "backlog.html"

# Test seams: tests monkeypatch these to tmp paths.
HUB_PATH: Path = _REPO
STORE_PATH: Path = _REPO / "var" / "artifacts.jsonl"

router = APIRouter()


def _actor(request: Request) -> str:
    user = getattr(request.state, "user", None)
    return getattr(user, "username", "") or "human"


def _unassigned() -> list[dict]:
    """Queued backlog-pool intake artifacts that carry no project and sit in no backlog."""
    from omli.artifacts import SqliteArtifactIndex
    from omli.dump.sort import load_pools
    if not Path(STORE_PATH).exists():
        return []
    backlog_pools = set(load_pools().backlog_ids)
    placed = all_item_ids(HUB_PATH)
    out: list[dict] = []
    # Indexed read path: reconciles only the appended tail instead of re-parsing the whole
    # log on every request (the linear-scan gap this closes).
    index = SqliteArtifactIndex.for_log(STORE_PATH)
    try:
        canonical_inputs = index.by_kind("CanonicalInput")
    finally:
        index.close()
    for a in canonical_inputs:
        p = a.payload
        if p.get("kind") != "intake_item" or p.get("status") != "queued":
            continue
        if p.get("pool") not in backlog_pools or p.get("project"):
            continue
        ref = str(p.get("source_ref", ""))
        if not ref or item_id(ref) in placed:
            continue
        # `id` is the item's would-be backlog id (stable hash of source_ref) — it is what
        # the /dump needs-input queue anchors to (`/backlog#<id>`), so strays that never
        # reached a backlog YAML still make a landable deep link.
        out.append({"id": item_id(ref), "source_ref": ref, "label": p.get("label", ""),
                    "text": p.get("text", ""), "pool": p.get("pool", ""),
                    "phi": p.get("phi", ""), "tags": p.get("tags", []),
                    "answers": p.get("answers", {})})
    return out


def _projects_union() -> list[dict]:
    """Every project a dropdown should offer: backlog files UNION the full registry.

    ``backlog_projects`` only sees ``context/projects/*.backlog.yaml``, so a registered
    project that never received a dumped idea (blg-22efa2c22699) would be unselectable —
    exactly the project a stray most needs assigning to. Registry-only entries carry
    ``empty: True`` (zero counts) so the UI can still distinguish them. Sorted by name.
    """
    from omli.roadmap.collect import registered_projects
    by_name = {p["project"]: p for p in backlog_projects(HUB_PATH)}
    for reg in registered_projects(HUB_PATH):
        by_name.setdefault(reg["id"], {"project": reg["id"], "counts": {}, "empty": True})
    return [by_name[name] for name in sorted(by_name)]


def _checklist_config(checklist) -> dict:
    return {"scope_levels": [dict(lv) for lv in checklist.scope_levels],
            "questions": question_dicts(list(checklist.questions))}


@router.get("/backlog")
def backlog_page():
    return FileResponse(_BACKLOG_PAGE)


# Sentinel for the backlog dropdown's "all projects" category. Not a project id
# (packs/projects.yaml never uses this name) — the list handler expands it.
ALL_PROJECTS = "__all__"


def _decorate_items(project: str, checklist) -> list[dict[str, Any]]:
    archived = archived_ids()
    out: list[dict[str, Any]] = []
    for e in load_backlog(project, HUB_PATH)["items"]:
        if isinstance(e, dict):
            out.append({**e,
                        "project": e.get("project") or project,
                        "open_questions":
                            question_dicts(open_questions(e, checklist)),
                        "comments": comments_of(e),
                        "archived": str(e.get("id")) in archived})
    return out


@router.get("/api/backlog")
def list_backlog(project: str = ""):
    checklist = load_checklist()
    items: list[dict[str, Any]] = []
    promotions: list[dict[str, Any]] = []
    if project == ALL_PROJECTS:
        for row in _projects_union():
            pid = str(row.get("project") or "")
            if pid:
                items.extend(_decorate_items(pid, checklist))
    elif project:
        items = _decorate_items(project, checklist)
        from omli.roadmap.promote import load_promotion_candidates
        promotions = load_promotion_candidates(project, HUB_PATH)
    return {
        "ok": True,
        "project": project,
        "projects": _projects_union(),
        "items": items,
        "promotions": promotions,
        "checklist": _checklist_config(checklist),
        "unassigned": _unassigned(),
    }


@router.post("/api/backlog/work")
async def work(request: Request):
    """Seed a Claude terminal with one backlog item and hand off to the project page.

    Read-only by design: the item's ``history`` is not stamped. Promoted/dropped items are
    structurally immutable in the store, so a launch stamp would be writable for some
    statuses and not others — and opening a terminal is not a decision about the item.

    Operator comments ride into the seeded prompt (oldest first). That is the point of
    them: the task text is written once at file time and drifts, so a note saying "the
    code landed, only the key ceremony remains" is what stops the next session from
    re-implementing work that is already done.
    """
    body = await request.json()
    project = str(body.get("project", "")).strip()
    iid = str(body.get("id", "")).strip()
    if not project or not iid:
        return JSONResponse({"ok": False, "error": "project and id required"},
                            status_code=400)
    entry = next((e for e in load_backlog(project, HUB_PATH)["items"]
                  if isinstance(e, dict) and e.get("id") == iid), None)
    if entry is None:
        return JSONResponse({"ok": False, "error": "unknown item"}, status_code=404)
    if entry.get("status") == "dropped":
        return JSONResponse({"ok": False, "error": "item is dropped"}, status_code=409)
    title = str(entry.get("title", "")).strip()
    notes = [f"{c.get('detail', '')}  ({c.get('actor', '?')}, {c.get('ts', '')[:10]})"
             for c in comments_of(entry)]
    return {"ok": True, "project": project, "item_id": iid, "title": title,
            "prompt": task_prompt({"project": project, "title": title,
                                   "detail": entry.get("text", ""),
                                   "why": entry.get("goal", ""),
                                   "ref": entry.get("source_ref", ""),
                                   "notes": notes})}


@router.post("/api/backlog/answer")
async def answer(request: Request):
    body = await request.json()
    project = str(body.get("project", "")).strip()
    iid = str(body.get("id", "")).strip()
    answers = body.get("answers") if isinstance(body.get("answers"), dict) else {}
    if not project or not iid:
        return JSONResponse({"ok": False, "error": "project and id required"},
                            status_code=400)
    entry = answer_item(project, iid, answers, hub=HUB_PATH, actor=_actor(request))
    if entry is None:
        return JSONResponse({"ok": False, "error": "unknown or immutable item"},
                            status_code=404)
    checklist = load_checklist()
    return {"ok": True, "item": {**entry, "open_questions":
                                 question_dicts(open_questions(entry, checklist))}}


@router.post("/api/backlog/drop")
async def drop(request: Request):
    body = await request.json()
    project = str(body.get("project", "")).strip()
    iid = str(body.get("id", "")).strip()
    if not project or not iid:
        return JSONResponse({"ok": False, "error": "project and id required"},
                            status_code=400)
    entry = drop_item(project, iid, reason=str(body.get("reason", "")),
                      hub=HUB_PATH, actor=_actor(request))
    if entry is None:
        return JSONResponse({"ok": False, "error": "unknown or immutable item"},
                            status_code=404)
    return {"ok": True, "item": entry}


@router.post("/api/backlog/done")
async def done(request: Request):
    """Mark an item "done already" — a human decision, recorded append-only.

    Same contract as ``/drop`` (its model): actor-stamped terminal transition on a
    clarifying/ready item; 404 for unknown ids and for items already immutable. The
    optional ``note`` ("where/when this was done") lands in the history event.
    """
    body = await request.json()
    project = str(body.get("project", "")).strip()
    iid = str(body.get("id", "")).strip()
    if not project or not iid:
        return JSONResponse({"ok": False, "error": "project and id required"},
                            status_code=400)
    entry = mark_done(project, iid, note=str(body.get("note", "")),
                      hub=HUB_PATH, actor=_actor(request))
    if entry is None:
        return JSONResponse({"ok": False, "error": "unknown or immutable item"},
                            status_code=404)
    return {"ok": True, "item": entry}


@router.post("/api/backlog/promote")
async def promote(request: Request):
    """Human decision on a phi-promotion recommendation (Primitive 5: humans approve, not the tool).

    ``decision=approve`` flips the item's phi to ``core`` (stamped with the operator) and consumes
    the candidate; ``decision=dismiss`` just consumes it, leaving phi unchanged. The recommender
    (omli.roadmap.promote) only ever proposed — this endpoint is where a person makes the call.
    """
    from omli.roadmap.promote import resolve_candidate

    body = await request.json()
    project = str(body.get("project", "")).strip()
    iid = str(body.get("id", "")).strip()
    decision = str(body.get("decision", "")).strip().lower()
    if not project or not iid:
        return JSONResponse({"ok": False, "error": "project and id required"}, status_code=400)
    if decision not in ("approve", "dismiss"):
        return JSONResponse({"ok": False, "error": "decision must be approve|dismiss"},
                            status_code=400)
    entry: Optional[dict] = None
    if decision == "approve":
        entry = set_item_phi(project, iid, "core", hub=HUB_PATH, actor=_actor(request))
        if entry is None:
            return JSONResponse({"ok": False, "error": "unknown item"}, status_code=404)
    resolve_candidate(project, iid, HUB_PATH)
    return {"ok": True, "decision": decision, "item": entry}


@router.post("/api/backlog/comment")
async def comment(request: Request):
    """Append an operator note to one item — allowed on ANY status, unlike /answer.

    404 only for an unknown id or empty text: a promoted or dropped item is precisely
    what most needs a note (see ``store.comment_item``).
    """
    body = await request.json()
    project = str(body.get("project", "")).strip()
    iid = str(body.get("id", "")).strip()
    text = str(body.get("text", "")).strip()[:MAX_COMMENT]
    if not project or not iid:
        return JSONResponse({"ok": False, "error": "project and id required"},
                            status_code=400)
    if not text:
        return JSONResponse({"ok": False, "error": "text required"}, status_code=400)
    entry = comment_item(project, iid, text, hub=HUB_PATH, actor=_actor(request))
    if entry is None:
        return JSONResponse({"ok": False, "error": "unknown item"}, status_code=404)
    return {"ok": True, "item": {**entry, "comments": comments_of(entry)}}


@router.post("/api/backlog/archive")
async def archive(request: Request):
    """Hide/unhide one item on this page. Mutable UI state — never touches the store.

    Works on every status by design: a promoted item whose work is finished or parked is
    the main thing worth hiding, and the store rightly refuses to let it be rewritten.
    """
    body = await request.json()
    iid = str(body.get("id", "")).strip()
    if not iid:
        return JSONResponse({"ok": False, "error": "id required"}, status_code=400)
    archived = set_archived(iid, bool(body.get("archived", True)))
    return {"ok": True, "id": iid, "archived": archived}


@router.post("/api/backlog/assign")
async def assign(request: Request):
    """Move a project-less staged dump item into a project's backlog."""
    from omli.artifacts import SqliteArtifactIndex
    body = await request.json()
    project = str(body.get("project", "")).strip()
    ref = str(body.get("source_ref", "")).strip()
    if not project or not ref:
        return JSONResponse({"ok": False, "error": "project and source_ref required"},
                            status_code=400)
    payload: Optional[dict] = None
    if Path(STORE_PATH).exists():
        # Indexed read path: reconcile the appended tail, not the whole log, per request.
        index = SqliteArtifactIndex.for_log(STORE_PATH)
        try:
            canonical_inputs = index.by_kind("CanonicalInput")
        finally:
            index.close()
        for a in canonical_inputs:
            if a.payload.get("kind") == "intake_item" and \
                    str(a.payload.get("source_ref", "")) == ref:
                payload = a.payload
                break
    if payload is None:
        return JSONResponse({"ok": False, "error": "unknown source_ref"}, status_code=404)
    item = {**payload, "project": project}
    result = upsert_items(project, [item], hub=HUB_PATH, actor=_actor(request))
    return {"ok": True, **result}


@router.post("/api/backlog/build-roadmap")
async def build_roadmap(request: Request):
    """Turn ready backlog items into a roadmap PROPOSAL (full project or one sub-scope)."""
    from omli.intake_backlog.build import build_backlog_proposal
    from omli.roadmap.engine import ENGINES, resolve_generate
    body = await request.json()
    project = str(body.get("project", "")).strip()
    sub = str(body.get("sub", "")).strip() or None
    engine = str(body.get("engine", "offline")).strip() or "offline"
    if not project:
        return JSONResponse({"ok": False, "error": "project required"}, status_code=400)
    if engine not in ENGINES:
        return JSONResponse({"ok": False, "error": f"engine must be one of {ENGINES}"},
                            status_code=400)
    generate, label = resolve_generate(
        engine, f"plan backlog items into a roadmap proposal for {project}")
    result = build_backlog_proposal(project, sub=sub, hub=HUB_PATH,
                                    generate=generate, engine_label=label,
                                    actor=_actor(request))
    if not result.get("ok"):
        return JSONResponse(result, status_code=400)
    return result


@router.get("/api/intake/clarify-options")
def clarify_options_route(text: str = "", project: str = ""):
    """Grounded suggestion options for one dumped note (read-only, deterministic).

    Sub-scope vocabulary, goal drafts from the project's roadmap (DoD lines first), a
    "related — is this already planned?" strip, and registry tag suggestions. First call
    per project root builds the TF-IDF corpus (~1-2s on a big repo); warm calls are ms.
    """
    from omli.intake_backlog.options import clarify_options
    if not project.strip():
        return JSONResponse({"ok": False, "error": "project required"}, status_code=400)
    return {"ok": True, **clarify_options(text[:2000], project.strip(), hub=HUB_PATH)}


@router.get("/api/backlog/subs")
def sub_scopes(project: str = ""):
    """Distinct sub-scopes among a project's ready items (the build dropdown)."""
    if not project:
        return {"ok": True, "subs": []}
    subs = sorted({str((e.get("scope") or {}).get("sub", ""))
                   for e in ready_items(project, hub=HUB_PATH)} - {""})
    return {"ok": True, "subs": subs}
