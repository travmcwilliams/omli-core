"""Routes for the /lessons review page — the Reflector's queue, human-decidable.

Loop 1 of the Close-the-Loops program: lessons are captured unapproved
(``omli/agents/reflector.py``, the sole memory writer); this surface lets a reviewer
work the queue. Decisions are append-only markers stamped with the deciding actor —
the lesson lines themselves are never rewritten, and this surface records decisions
only: promotion of an approved lesson into config is a separate, versioned act.

Kept out of ``server.py`` as an ``APIRouter`` (procs/admin precedent). The server's
auth-gate middleware covers every route here, so the actor stamp is a real signed-in
user (or the program's explicit autonomous actor when it calls the store directly).
"""

from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, JSONResponse

from omli.agents.consolidation import load_policy, run_compaction
from omli.agents.reflector import MemoryStore
from omli.emergence.engine import LESSONS_LOG

_REPO = Path(__file__).resolve().parents[2]
_LESSONS_PAGE = _REPO / "warehouse" / "lessons.html"

# Test seam: tests monkeypatch this to a tmp file. Default = the hub's durable log.
LESSONS_PATH = _REPO / LESSONS_LOG

router = APIRouter()


def _actor(request: Request) -> str:
    user = getattr(request.state, "user", None)
    return getattr(user, "username", "") or "human"


def _store() -> MemoryStore:
    return MemoryStore(LESSONS_PATH)


def _counts(mem: MemoryStore) -> dict:
    all_lessons = mem.all()
    pending = mem.pending()
    approved = mem.approved()
    return {
        "total": len(all_lessons),
        "pending": len(pending),
        "approved": len(approved),
        "rejected": len(all_lessons) - len(pending) - len(approved),
        "superseded": len(mem.superseded_ids()),
        "active": len(mem.active()),
        "consolidations": len(mem.consolidations()),
    }


def _consolidation_rows(mem: MemoryStore) -> list[dict]:
    live = {c.id for c in mem.live_consolidations()}
    return [
        {**c.to_dict(), "revoked": mem.is_revoked(c.id), "live": c.id in live}
        for c in mem.consolidations()
    ]


@router.get("/lessons")
def lessons_page():
    return FileResponse(_LESSONS_PAGE)


@router.get("/api/lessons")
def list_lessons():
    mem = _store()
    return {
        "pending": [l.to_dict() for l in mem.pending()],
        "consolidations": _consolidation_rows(mem),
        "counts": _counts(mem),
    }


@router.post("/api/lessons/consolidate")
def consolidate_lessons(request: Request):
    """Run deterministic memory compaction (policy from packs/compaction.yaml).

    Auto-supersedes on write — but only ever re-renders already-approved lesson text
    (deterministic mode), stays vetoable below, and stamps the triggering user."""
    mem = _store()
    created = run_compaction(mem, actor=_actor(request), policy=load_policy())
    return {"ok": True, "created": [c.to_dict() for c in created],
            "counts": _counts(mem)}


@router.post("/api/lessons/consolidations/{consolidation_id}/revoke")
async def revoke_consolidation(consolidation_id: str, request: Request):
    try:
        body = await request.json()
    except Exception:
        body = {}
    reason = str((body or {}).get("reason", ""))
    mem = _store()
    if not mem.revoke(consolidation_id, actor=_actor(request), reason=reason):
        return JSONResponse({"error": "unknown consolidation"}, status_code=404)
    return {"ok": True, "counts": _counts(mem)}


@router.post("/api/lessons/{lesson_id}/approve")
def approve_lesson(lesson_id: str, request: Request):
    mem = _store()
    if not mem.approve(lesson_id, actor=_actor(request)):
        return JSONResponse({"error": "unknown lesson"}, status_code=404)
    return {"ok": True, "counts": _counts(mem)}


@router.post("/api/lessons/{lesson_id}/reject")
async def reject_lesson(lesson_id: str, request: Request):
    try:
        body = await request.json()
    except Exception:
        body = {}
    reason = str((body or {}).get("reason", ""))
    mem = _store()
    if not mem.reject(lesson_id, actor=_actor(request), reason=reason):
        return JSONResponse({"error": "unknown lesson"}, status_code=404)
    return {"ok": True, "counts": _counts(mem)}
