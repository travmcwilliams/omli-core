"""Routes for the /program page — a named program's sprints as live tree nodes.

Loop 5 requirement 1: program sprints render as first-class nodes whose status is
read LIVE from the plan-of-record roadmap YAML (the same file the project bar's
momentum/completion derive from) — no second state store, no cache (Primitive 3 in
spirit: the roadmap file answers the state question). Per-node actions call the same
endpoint the project Board's Start button uses (``/api/project/{id}/start_step``),
so working a node opens the same seeded terminal path.

Which sprints belong to which program is DATA, not code: ``packs/programs.yaml`` maps a
program id to its sprint-name prefixes (Primitive 1). One code path serves every program —
``/program/loops``, ``/program/ttmc``, ``/program/sentli``. The bare ``/program`` remains
and serves the registry's ``default_program``.

APIRouter pattern (procs/admin/lessons precedent); auth middleware covers all routes.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml
from fastapi import APIRouter
from fastapi.responses import FileResponse, JSONResponse

from omli.roadmap import programs

_REPO = Path(__file__).resolve().parents[2]
_PAGE = _REPO / "warehouse" / "program.html"

# Test seam: which roadmap file the program tree reads. Passed through to
# omli.roadmap.programs.tree() rather than duplicating the read here.
ROADMAP_PATH = _REPO / "context" / "projects" / "omli.roadmap.yaml"

router = APIRouter()


def program_tree(roadmap_path: Path | None = None,
                 program_id: str | None = None) -> dict[str, Any]:
    """The program's sprints/requirements + rollup, read fresh from the YAML."""
    pid = program_id or programs.load_registry().default_program
    return programs.tree(pid, roadmap_path=roadmap_path or ROADMAP_PATH)


@router.get("/program")
def program_page():
    return FileResponse(_PAGE)


@router.get("/program/{program_id}")
def program_page_for(program_id: str):
    return FileResponse(_PAGE)


@router.get("/api/program/list")
def api_program_list():
    """Every program in the registry with its live rollup — powers the page switcher."""
    try:
        registry = programs.load_registry()
        out = []
        for p in registry.programs:
            t = programs.tree(p.id, roadmap_path=ROADMAP_PATH)
            out.append({"id": p.id, "title": p.title, "doc": p.doc,
                        "done": t["done"], "total": t["total"], "pct": t["pct"]})
        return {"programs": out, "default": registry.default_program}
    except (OSError, yaml.YAMLError, ValueError) as exc:
        return JSONResponse({"error": f"registry unreadable: {exc}"}, status_code=500)


@router.get("/api/program/tree")
def api_program_tree():
    try:
        return program_tree()
    except (OSError, yaml.YAMLError, ValueError) as exc:
        return JSONResponse({"error": f"roadmap unreadable: {exc}"}, status_code=500)


@router.get("/api/program/{program_id}/tree")
def api_program_tree_for(program_id: str):
    try:
        return program_tree(program_id=program_id)
    except KeyError as exc:
        return JSONResponse({"error": str(exc)}, status_code=404)
    except (OSError, yaml.YAMLError, ValueError) as exc:
        return JSONResponse({"error": f"roadmap unreadable: {exc}"}, status_code=500)
