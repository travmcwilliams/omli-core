"""Routes for /recall — visualize a model recalling memories during a task.

Serves ``warehouse/recall.html`` and a JSON API over the RECORDED recall events the
durable sink appends to ``var/events/*.jsonl`` (see ``omli/viz/recall.py``). Kept out
of ``server.py`` as an ``APIRouter`` (lessons/procs precedent); the server's auth-gate
middleware covers every route here. Read-only.
"""

from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter
from fastapi.responses import FileResponse

from omli.viz.recall import load_recall_events

_REPO = Path(__file__).resolve().parents[2]
_RECALL_PAGE = _REPO / "warehouse" / "recall.html"

# Test seam: tests monkeypatch this to a tmp dir. Default = the hub's durable sink dir.
EVENTS_DIR = _REPO / "var" / "events"

router = APIRouter()


@router.get("/recall")
def recall_page():
    return FileResponse(_RECALL_PAGE)


@router.get("/api/recall")
def recall_events(days: int = 7):
    return load_recall_events(EVENTS_DIR, days=max(1, min(int(days), 90)))
