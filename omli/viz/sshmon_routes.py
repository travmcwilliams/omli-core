"""Routes for the /sshmon page — live SSH access monitor (read-only).

Kept out of ``server.py`` (which has grown monolithic) as an ``APIRouter``,
following the procs-routes precedent. The server's auth-gate middleware already
covers every route here; everything below is read-only host telemetry.
"""

from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter
from fastapi.responses import FileResponse, JSONResponse

_REPO = Path(__file__).resolve().parents[2]
_SSHMON_PAGE = _REPO / "warehouse" / "sshmon.html"

router = APIRouter()


@router.get("/sshmon")
def sshmon_page() -> FileResponse:
    return FileResponse(_SSHMON_PAGE)


@router.get("/api/sshmon")
def sshmon_read() -> JSONResponse:
    """One live sample. Sync def on purpose: the probe blocks (subprocess +
    psutil), so Starlette runs it in the threadpool (same as /api/perf)."""
    from omli.viz import sshmon
    return JSONResponse(sshmon.read_sshmon())
