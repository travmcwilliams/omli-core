"""Routes for inline form RAG — the generic surface every OMLi form can attach to.

* ``GET /api/rag/suggest`` — deterministic retrieval list, called on the fast
  as-you-type debounce. Cheap by design; no model.
* ``POST /api/rag/summarize`` — retrieval + one gated grounded summary
  (:mod:`omli.viz.rag_inline`). Opt-in per form, fired on an idle debounce with the
  client aborting superseded calls, so keystrokes never queue model calls.
* ``GET /rag-demo`` — a standalone page demonstrating the widget end-to-end.

Kept out of ``server.py`` as an ``APIRouter`` (lessons/procs/backlog precedent). The
server's auth-gate middleware covers every route here. Both API routes are read-only:
nothing is written to the artifact chain.
"""

from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, JSONResponse

from omli.viz.rag_inline import MAX_K, summarize, suggest

_REPO = Path(__file__).resolve().parents[2]
_RAG_DEMO_PAGE = _REPO / "warehouse" / "rag-demo.html"

router = APIRouter()


@router.get("/rag-demo")
def rag_demo_page():
    return FileResponse(_RAG_DEMO_PAGE)


@router.get("/api/rag/suggest")
def suggest_route(q: str = "", k: int = 5):
    """Live retrieval list for one (possibly multi-field) query. Deterministic, no model."""
    return suggest(q, k)


@router.post("/api/rag/summarize")
async def summarize_route(request: Request):
    """Gated grounded summary of what OMLi already knows relevant to the field input."""
    body = await request.json()
    q = str(body.get("q", "") or body.get("query", ""))
    try:
        k = int(body.get("k", 5))
    except (TypeError, ValueError):
        k = 5
    if not q.strip():
        return JSONResponse({"ok": False, "error": "q required"}, status_code=400)
    k = max(1, min(k, MAX_K))
    return summarize(q, k)
