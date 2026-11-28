"""Routes for the /processes page — live process + running-work view and control.

Kept out of ``server.py`` (which has grown monolithic) as an ``APIRouter``, following
the admin-routes precedent. The server's auth-gate middleware already covers every
route here; the kill endpoint additionally requires the admin role, and every control
action is appended to the activity log before the response returns.
"""

from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, JSONResponse

_REPO = Path(__file__).resolve().parents[2]
_PROCESSES_PAGE = _REPO / "warehouse" / "processes.html"

router = APIRouter()


def _actor(request: Request) -> str:
    user = getattr(request.state, "user", None)
    return getattr(user, "username", "") or ""


def _is_admin(request: Request) -> bool:
    user = getattr(request.state, "user", None)
    return getattr(user, "role", "") == "admin"


@router.get("/processes")
def processes_page() -> FileResponse:
    return FileResponse(_PROCESSES_PAGE)


@router.get("/api/procs")
def procs_list(q: str = "", omli: int = 0, limit: int = 0) -> JSONResponse:
    """The local process table. Sync def on purpose: psutil blocks, so Starlette
    runs it in the threadpool and the event loop stays free (same as /api/perf)."""
    from omli.viz import procs
    return JSONResponse(procs.list_processes(query=q, omli_only=bool(omli), limit=limit))


@router.post("/api/procs/kill")
async def procs_kill(request: Request) -> JSONResponse:
    """Terminate one OS process. Admin-only, deny-listed, audited (append-only)."""
    from omli.viz import procs
    if not _is_admin(request):
        return JSONResponse({"ok": False, "error": "admin only"}, status_code=403)
    try:
        body = await request.json()
    except Exception:
        body = {}
    try:
        pid = int((body or {}).get("pid"))
    except (TypeError, ValueError):
        return JSONResponse({"ok": False, "error": "pid required"}, status_code=400)
    force = bool((body or {}).get("force"))

    result = procs.kill_process(pid, force=force)
    detail = f"pid={pid} name={result.get('name')}" + (" (forced)" if force else "")
    procs.audit("kill-process", detail,
                status="done" if result.get("ok") else "error", actor=_actor(request))
    return JSONResponse(result, status_code=200 if result.get("ok") else 409)


@router.get("/api/work")
def work_snapshot() -> JSONResponse:
    """Aggregate of OMLi's running work: orchestrator, pool, beacons, bridge, cloud."""
    from omli.viz import procs
    return JSONResponse(procs.work_snapshot())


@router.post("/api/work/pool/{item_id}/status")
async def pool_set_status(item_id: str, request: Request) -> JSONResponse:
    """Hand-set a pool item's status (e.g. clear a stuck ``running`` to ``failed``).

    The pool file is deliberately mutable UI state (see ``omli.viz.pool``); the
    status change is still audited so the hand-edit leaves a trace."""
    from omli.viz import pool, procs
    try:
        body = await request.json()
    except Exception:
        body = {}
    status = str((body or {}).get("status") or "")
    if status not in pool.STATUSES:
        return JSONResponse({"ok": False, "error": f"status must be one of {pool.STATUSES}"},
                            status_code=400)
    item = pool.set_status(item_id, status)
    if item is None:
        return JSONResponse({"ok": False, "error": "no such item"}, status_code=404)
    procs.audit("pool-status", f"{item_id} -> {status} ({item.get('title', '')[:60]})",
                actor=_actor(request))
    return JSONResponse({"ok": True, "item": item})
