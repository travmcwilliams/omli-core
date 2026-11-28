"""Routes for the /sessions page — Claude terminal status board (read-only, launch, focus).

Kept out of ``server.py`` as an ``APIRouter`` (the sshmon-routes precedent). The server's
auth-gate middleware already covers every route here, so the board and its history are
only visible to a logged-in user, and the launch action runs on the host under that same
session — the same footing as the existing task/sprint terminal launchers.
"""

from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, JSONResponse

_REPO = Path(__file__).resolve().parents[2]
_SESSIONS_PAGE = _REPO / "warehouse" / "sessions.html"

router = APIRouter()


@router.get("/sessions")
def sessions_page() -> FileResponse:
    return FileResponse(_SESSIONS_PAGE)


@router.post("/api/sessions/merge")
async def sessions_merge(request: Request) -> JSONResponse:
    """Append-only merge record for two session ids. Transcripts are never rewritten."""
    try:
        body = await request.json()
    except Exception:
        body = {}
    a = str((body or {}).get("a") or "").strip()
    b = str((body or {}).get("b") or "").strip()
    if not a or not b or a == b:
        return JSONResponse({"ok": False, "error": "need two distinct session ids"},
                            status_code=400)
    from omli.viz import sessions as S
    rec = S.merge_sessions(a, b)
    return JSONResponse({"ok": True, "merge": rec})


@router.get("/api/work_mode")
def work_mode_get() -> JSONResponse:
    from omli.viz import sessions as S
    return JSONResponse(S.get_work_mode())


@router.post("/api/work_mode")
async def work_mode_set(request: Request) -> JSONResponse:
    try:
        body = await request.json()
    except Exception:
        body = {}
    from omli.viz import sessions as S
    try:
        return JSONResponse(S.set_work_mode(str((body or {}).get("mode") or "")))
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)


@router.get("/api/sessions")
def sessions_read() -> JSONResponse:
    """One live sample. Sync def on purpose: it spawns git + reads files, so Starlette
    runs it in the threadpool (same as /api/sshmon and /api/perf)."""
    from omli.viz import sessions
    return JSONResponse(sessions.read_sessions())


@router.post("/api/sessions/open")
async def sessions_open(request: Request) -> JSONResponse:
    """Reopen a session in a real terminal via ``claude --resume <id>`` in its cwd.

    Body: ``{"session": "<uuid>", "cwd": "<path>"}``. The cwd must be an existing
    directory; the session id is re-validated inside ``_open_claude_terminal`` before it
    can reach a command line. Lazy import of the server helper avoids a circular import
    at module load (this router is included while ``server`` is still constructing)."""
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {}
    session = str(body.get("session") or "").strip()
    cwd = str(body.get("cwd") or "").strip()
    engine = str(body.get("engine") or "").strip()
    if not cwd or not Path(cwd).is_dir():
        return JSONResponse({"ok": False, "error": "unknown or missing cwd"}, status_code=400)
    from omli.viz.server import _open_claude_terminal
    ok = _open_claude_terminal(Path(cwd), resume=session, engine=engine or None)
    return JSONResponse({"ok": bool(ok)}, status_code=200 if ok else 500)


@router.post("/api/sessions/focus")
async def sessions_focus(request: Request) -> JSONResponse:
    """Raise the terminal window already hosting a live session — switch to it, don't
    spawn a second one.

    Body: ``{"session": "<uuid>"}``. The pid is looked up from the live index rather
    than taken from the client, so this can only ever raise a window belonging to a
    session the board itself is showing (a client-supplied pid would let any request
    foreground an arbitrary process's window)."""
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {}
    session = str(body.get("session") or "").strip()
    from omli.viz import sessions, winfocus
    live = sessions.read_live_index()
    pids = [int(d["pid"]) for d in live if str(d.get("pid") or "").isdigit()]
    match = next((d for d in live if str(d.get("sessionId")) == session), None)
    if not session or match is None:
        return JSONResponse({"ok": False, "error": "no live session with that id"},
                            status_code=404)
    result = winfocus.focus_pid(int(match["pid"]), siblings=pids)
    return JSONResponse(result, status_code=200 if result.get("ok") else 409)
