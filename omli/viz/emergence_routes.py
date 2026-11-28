"""Routes for /emergence — read-only view of recorded system-level patterns.

Serves ``warehouse/emergence.html`` and a JSON API over the append-only observatory
log (``var/emergence.jsonl``). The page never runs the observatory and never files
lessons — observation stays opt-in at ``python -m omli.emergence --record``. Kept
out of ``server.py`` as an ``APIRouter`` (recall/lessons precedent); the server's
auth-gate middleware covers every route here.
"""

from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter
from fastapi.responses import FileResponse

from omli.emergence.engine import EMERGENCE_LOG, ObservatoryStore

_REPO = Path(__file__).resolve().parents[2]
_EMERGENCE_PAGE = _REPO / "warehouse" / "emergence.html"

# Test seam: tests monkeypatch this to a tmp file. Default = the hub's durable log.
REPORTS_PATH = _REPO / EMERGENCE_LOG

router = APIRouter()


@router.get("/emergence")
def emergence_page():
    return FileResponse(_EMERGENCE_PAGE)


@router.get("/api/emergence")
def emergence_report():
    store = ObservatoryStore(REPORTS_PATH)
    reports = store.all()
    latest = store.latest()
    return {
        "count": len(reports),
        "latest": latest.to_dict() if latest else None,
        "history": [
            {"id": r.id, "created_at": r.created_at, "policy_ref": r.policy_ref,
             "motifs": (r.summary or {}).get("motifs", 0)}
            for r in reports[-12:]
        ],
    }
