"""Studio Cut Lab — eyedropper band samples + smart cutout.

Human samples define the line. This router never names a fashion color;
thresholds come from the posted samples (Primitive 2: human last).
"""
from __future__ import annotations

import base64
import json
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, JSONResponse

from omli.meshlab import cutlab
from omli.meshlab import pipeline as meshlab
from omli.viz import meshlab_routes

_REPO = Path(__file__).resolve().parents[2]
PAGE_PATH: Path = _REPO / "warehouse" / "cutlab.html"

router = APIRouter()


def _pack() -> dict:
    return meshlab_routes._load_pack()


def _path_allowed(path: Path, pack: dict) -> bool:
    if meshlab.under_library(path, pack):
        return True
    if meshlab_routes._path_ok_extra(path):
        return True
    for raw in (pack.get("cutlab") or {}).get("extra_roots") or []:
        try:
            root = Path(str(raw)).expanduser().resolve()
            if path.resolve().is_relative_to(root):
                return True
        except (OSError, ValueError):
            continue
    return False


@router.get("/studio/cut")
def cut_lab_page():
    if not PAGE_PATH.is_file():
        return JSONResponse({"ok": False, "error": "cutlab.html missing"}, status_code=404)
    return FileResponse(PAGE_PATH)


@router.get("/api/studio/cut/config")
def cut_config():
    pack = _pack()
    cl = pack.get("cutlab") or {}
    return {
        "ok": True,
        "roles": list(cutlab.ROLES),
        "defaults": {
            "line_chroma": cutlab.DEFAULT_LINE_CHROMA,
            "line_rb": cutlab.DEFAULT_LINE_RB,
            "close_radius": cutlab.DEFAULT_CLOSE_RADIUS,
            "tolerance": cutlab.DEFAULT_TOLERANCE,
            "mode": "exact",
        },
        "extra_roots": list(cl.get("extra_roots") or []),
        "workflow": [
            "Drop a turnaround plate (or open a path under allowed roots).",
            "Eyedrop THIS COLOR on the studio grey. Cut deletes those pixels.",
            "Tolerance 0 = exact RGB. Raise it only if JPEG grey isn't one value.",
            "Optional: LINE / KEEP / BG for the older band cut.",
            "Save cut_*.png + sil_*.json for Mesh Lab / Blender.",
        ],
    }


@router.get("/api/studio/cut/open")
def open_image(p: str):
    pack = _pack()
    path = Path(p).expanduser()
    try:
        resolved = path.resolve()
    except OSError:
        return JSONResponse({"ok": False, "error": "bad path"}, status_code=400)
    if not resolved.is_file():
        return JSONResponse({"ok": False, "error": "not found"}, status_code=404)
    if not _path_allowed(resolved, pack):
        return JSONResponse({"ok": False, "error": "path not allowed"}, status_code=403)
    if resolved.suffix.lower() not in {".png", ".jpg", ".jpeg", ".webp"}:
        return JSONResponse({"ok": False, "error": "not an image"}, status_code=400)
    media = {
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".webp": "image/webp",
    }[resolved.suffix.lower()]
    return FileResponse(str(resolved), media_type=media, filename=resolved.name)


@router.post("/api/studio/cut")
async def run_cut(request: Request):
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "invalid json"}, status_code=400)
    body = body or {}
    try:
        samples = cutlab.parse_samples(body.get("samples") or [])
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

    rgb = None
    src_path = str(body.get("image_path") or "").strip()
    b64 = body.get("image_b64") or body.get("data") or ""
    if src_path:
        pack = _pack()
        path = Path(src_path).expanduser()
        try:
            resolved = path.resolve()
        except OSError:
            return JSONResponse({"ok": False, "error": "bad path"}, status_code=400)
        if not resolved.is_file():
            return JSONResponse({"ok": False, "error": "not found"}, status_code=404)
        if not _path_allowed(resolved, pack):
            return JSONResponse({"ok": False, "error": "path not allowed"}, status_code=403)
        rgb = cutlab.load_image(resolved)
        src_path = str(resolved)
    elif b64:
        try:
            raw = base64.b64decode(str(b64).split(",", 1)[-1])
        except Exception:
            return JSONResponse({"ok": False, "error": "bad image_b64"}, status_code=400)
        if len(raw) > 40_000_000:
            return JSONResponse({"ok": False, "error": "image too large"}, status_code=413)
        rgb = cutlab.decode_image(raw)
    else:
        return JSONResponse({"ok": False, "error": "image_path or image_b64 required"}, status_code=400)

    close_radius = int(body.get("close_radius") if body.get("close_radius") is not None else cutlab.DEFAULT_CLOSE_RADIUS)
    close_radius = max(0, min(close_radius, 40))
    try:
        tolerance = float(body.get("tolerance") if body.get("tolerance") is not None else cutlab.DEFAULT_TOLERANCE)
    except (TypeError, ValueError):
        tolerance = cutlab.DEFAULT_TOLERANCE
    tolerance = max(0.0, min(tolerance, 80.0))
    mode = str(body.get("mode") or "auto").strip().lower()
    if mode not in {"auto", "exact", "band"}:
        return JSONResponse({"ok": False, "error": "mode must be auto, exact, or band"}, status_code=400)
    result = cutlab.cut_rgb(
        rgb, samples, close_radius=close_radius, mode=mode, tolerance=tolerance
    )
    cut_png = cutlab.encode_png(cutlab.cut_rgba(rgb, result.keep))
    hl_png = cutlab.encode_png(cutlab.highlight_rgb(rgb, result.keep))

    save_info = None
    dest = str(body.get("save_dir") or "").strip()
    view = str(body.get("view") or "").strip()
    if dest and view:
        pack = _pack()
        dest_path = Path(dest).expanduser()
        try:
            dest_path.mkdir(parents=True, exist_ok=True)
            resolved = dest_path.resolve()
        except OSError as exc:
            return JSONResponse({"ok": False, "error": f"save_dir: {exc}"}, status_code=400)
        if not _path_allowed(resolved, pack):
            return JSONResponse({"ok": False, "error": "save_dir not allowed"}, status_code=403)
        save_info = cutlab.save_cut(resolved, view, rgb, result.keep, result.sil_uv, result.thresholds)

    return JSONResponse(
        {
            "ok": True,
            "width": result.width,
            "height": result.height,
            "kept_frac": result.kept_frac,
            "thresholds": result.thresholds.as_dict(),
            "sil": result.sil_uv,
            "cut_png": "data:image/png;base64," + base64.b64encode(cut_png).decode("ascii"),
            "highlight_png": "data:image/png;base64," + base64.b64encode(hl_png).decode("ascii"),
            "saved": save_info,
            "source": src_path,
        }
    )


@router.post("/api/studio/cut/save")
async def save_only(request: Request):
    """Write already-computed PNG/JSON bytes to an allowed folder."""
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "invalid json"}, status_code=400)
    dest = str((body or {}).get("save_dir") or "").strip()
    view = str((body or {}).get("view") or "").strip()
    if not dest or not view:
        return JSONResponse({"ok": False, "error": "save_dir and view required"}, status_code=400)
    pack = _pack()
    dest_path = Path(dest).expanduser()
    try:
        dest_path.mkdir(parents=True, exist_ok=True)
        resolved = dest_path.resolve()
    except OSError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    if not _path_allowed(resolved, pack):
        return JSONResponse({"ok": False, "error": "save_dir not allowed"}, status_code=403)
    view = "".join(c for c in view if c.isalnum() or c in ("-", "_")) or "view"
    written = {}
    for key, name in (("cut_b64", f"cut_{view}.png"), ("highlight_b64", f"highlight_{view}.png")):
        b64 = (body or {}).get(key) or ""
        if not b64:
            continue
        raw = base64.b64decode(str(b64).split(",", 1)[-1])
        out = resolved / name
        out.write_bytes(raw)
        written[key.replace("_b64", "")] = str(out)
    sil = (body or {}).get("sil")
    if sil is not None:
        sil_path = resolved / f"sil_{view}.json"
        sil_path.write_text(json.dumps(sil), encoding="utf-8")
        written["sil"] = str(sil_path)
    return {"ok": True, "written": written}
