"""Routes for /radiator — compressed topology template (prototype).

Sibling of gittree/repos3d. Read-only Layer B surface. Orbit stays the home
floor; this page is linked from it. Pack data in ``packs/radiator.yaml``.
"""

from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter
from fastapi.responses import FileResponse, JSONResponse

from omli.viz.radiator import RadiatorError, load_radiator_pack, snapshot

_REPO = Path(__file__).resolve().parents[2]
PAGE_PATH = _REPO / "warehouse" / "radiator.html"
PACK_PATH = _REPO / "packs" / "radiator.yaml"

router = APIRouter()


@router.get("/radiator")
def radiator_page() -> FileResponse:
    """Compressed topology prototype. Does not replace /."""
    return FileResponse(PAGE_PATH)


@router.get("/api/radiator")
def radiator_snapshot() -> JSONResponse:
    """Working-set tiles + pack channels. Fail-closed if the pack is unusable."""
    try:
        view = snapshot(pack_path=PACK_PATH)
    except RadiatorError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)
    return JSONResponse({"ok": True, **view})


@router.get("/api/radiator/pack")
def radiator_pack() -> JSONResponse:
    try:
        pack = load_radiator_pack(PACK_PATH)
    except RadiatorError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)
    from omli.viz.radiator import pack_public
    return JSONResponse({"ok": True, "pack": pack_public(pack)})
