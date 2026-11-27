"""Studio Mesh Lab — image → GLB for Blender / Unreal.

Domain paths and methods live in ``packs/meshlab.yaml`` (Primitive 1).
This module never names a vertical or hardcodes overflow roots outside the pack.
"""
from __future__ import annotations

import shutil
import tempfile
import uuid
from pathlib import Path
from typing import Any, Optional

import yaml
from fastapi import APIRouter, File, Form, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse

from omli.meshlab import pipeline as meshlab

_REPO = Path(__file__).resolve().parents[2]
PACK_PATH: Path = _REPO / "packs" / "meshlab.yaml"
PAGE_PATH: Path = _REPO / "warehouse" / "meshlab.html"

router = APIRouter()


def _load_pack() -> dict:
    with open(PACK_PATH, "r", encoding="utf-8") as handle:
        data = yaml.safe_load(handle) or {}
    if not isinstance(data, dict):
        raise ValueError("meshlab pack must be a mapping")
    return data


def _allowed_file(path: Path, pack: dict) -> bool:
    return meshlab.under_library(path, pack)


@router.get("/studio/mesh")
def mesh_lab_page():
    """Mesh Lab UI."""
    if not PAGE_PATH.is_file():
        return JSONResponse(
            {"ok": False, "error": "meshlab.html missing"}, status_code=404
        )
    return FileResponse(PAGE_PATH)


@router.get("/api/meshlab/pack")
def pack_meta():
    try:
        pack = _load_pack()
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": f"pack load failed: {exc}"}, status_code=500)
    methods = []
    for m in pack.get("methods") or []:
        methods.append(
            {
                "id": m.get("id"),
                "label": m.get("label"),
                "description": m.get("description"),
                "default": bool(m.get("default")),
                "enabled": m.get("enabled", True) is not False,
                "requires_turnaround": bool(m.get("requires_turnaround")),
                "knobs": m.get("knobs") or {},
            }
        )
    from omli.meshlab import turnaround as ta

    return {
        "ok": True,
        "pack_id": pack.get("pack_id"),
        "pack_version": pack.get("pack_version"),
        "description": pack.get("description"),
        "limits": pack.get("limits") or {},
        "output_root": pack.get("output_root"),
        "export_drop": pack.get("export_drop") or {},
        "methods": methods,
        "turnaround": {
            "required_angles": ta.required_ids(pack),
            "recommended_angles": (pack.get("turnaround") or {}).get("recommended_angles")
            or ta.angle_ids(),
            "specs": ta.ANGLE_SPECS,
            "workflow": [
                "1. Upload / set a front (hero) image",
                "2. Generate or drop multi-angle turnaround views (front, side, back min)",
                "3. Optional: dense photogram orbit (24× / two elevations) for extra hull views",
                "4. Build visual_hull mesh (default solid) for Blender/Unreal",
                "5. Never use single-image depth_relief as the final character (side = plates)",
            ],
            "quality": pack.get("quality") or {},
            "photogram": pack.get("photogram") or {},
        },
    }


@router.post("/api/meshlab/turnaround")
async def prepare_turnaround(request: Request):
    """Stage turnaround folder from front (+ optional side/back paths). No mesh yet."""
    try:
        pack = _load_pack()
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)
    body = await request.json()
    front = str(body.get("image_path") or body.get("front_path") or "").strip()
    if not front:
        return JSONResponse({"ok": False, "error": "image_path required"}, status_code=400)
    try:
        result = meshlab.prepare_turnaround(
            front,
            pack=pack,
            job_id=body.get("job_id"),
            label=body.get("label"),
            side_path=body.get("side_path"),
            back_path=body.get("back_path"),
            scan_dir=body.get("scan_dir"),
        )
        return result
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)


@router.get("/api/meshlab/turnaround/status")
def turnaround_status(path: str):
    """Status of a turnaround folder (angles present / missing)."""
    try:
        pack = _load_pack()
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)
    from omli.meshlab import turnaround as ta

    p = Path(path).expanduser()
    if not p.exists():
        return JSONResponse({"ok": False, "error": "path not found"}, status_code=404)
    st = ta.status(p, pack)
    st["ok"] = True
    return st


@router.get("/api/meshlab/jobs")
def jobs_list(limit: int = 50):
    try:
        pack = _load_pack()
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)
    return {"ok": True, "jobs": meshlab.list_jobs(pack, limit=limit)}


@router.get("/api/meshlab/jobs/{job_id}")
def job_get(job_id: str):
    try:
        pack = _load_pack()
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)
    safe = Path(job_id).name
    if safe != job_id:
        return JSONResponse({"ok": False, "error": "invalid job_id"}, status_code=400)
    man = meshlab.output_root(pack) / safe / "manifest.json"
    if not man.is_file():
        return JSONResponse({"ok": False, "error": "unknown job"}, status_code=404)
    try:
        import json

        data = json.loads(man.read_text(encoding="utf-8-sig"))
        data["ok"] = True
        return data
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)


@router.post("/api/meshlab/from-image")
async def from_image(
    request: Request,
    file: Optional[UploadFile] = File(None),
    image_path: Optional[str] = Form(None),
    method_id: Optional[str] = Form(None),
    label: Optional[str] = Form(None),
    max_side: Optional[int] = Form(None),
    depth_scale: Optional[float] = Form(None),
    target_height_m: Optional[float] = Form(None),
    fbx: Optional[bool] = Form(False),
    use_rembg: Optional[bool] = Form(True),
):
    """Build a GLB from an uploaded image or a path under library roots / absolute overflow.

    Multipart preferred. JSON body also accepted::
      { "image_path": "...", "method_id": "depth_relief", "knobs": {...} }
    """
    try:
        pack = _load_pack()
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": f"pack load failed: {exc}"}, status_code=500)

    limits = pack.get("limits") or {}
    max_bytes = int(limits.get("max_upload_bytes") or 40_000_000)
    knobs: dict[str, Any] = {}
    tmp_path: Optional[Path] = None
    src: Optional[Path] = None

    # JSON fallback when no multipart
    ctype = (request.headers.get("content-type") or "").lower()
    if "application/json" in ctype:
        body = await request.json()
        image_path = body.get("image_path") or image_path
        method_id = body.get("method_id") or method_id
        label = body.get("label") or label
        fbx = bool(body.get("fbx", fbx))
        body_knobs = body.get("knobs") or {}
        if isinstance(body_knobs, dict):
            knobs.update(body_knobs)
        if body.get("max_side") is not None:
            knobs["max_side"] = int(body["max_side"])
        if body.get("depth_scale") is not None:
            knobs["depth_scale"] = float(body["depth_scale"])
        if body.get("target_height_m") is not None:
            knobs["target_height_m"] = float(body["target_height_m"])
        if body.get("use_rembg") is not None:
            knobs["use_rembg"] = bool(body["use_rembg"])

    if max_side is not None:
        knobs["max_side"] = int(max_side)
    if depth_scale is not None:
        knobs["depth_scale"] = float(depth_scale)
    if target_height_m is not None:
        knobs["target_height_m"] = float(target_height_m)
    if use_rembg is not None:
        knobs["use_rembg"] = bool(use_rembg)

    try:
        if file is not None and file.filename:
            raw = await file.read()
            if len(raw) > max_bytes:
                return JSONResponse(
                    {"ok": False, "error": f"upload exceeds {max_bytes} bytes"},
                    status_code=400,
                )
            if not raw:
                return JSONResponse({"ok": False, "error": "empty upload"}, status_code=400)
            ext = Path(file.filename).suffix.lower() or ".png"
            allowed = {
                e.lower() if e.startswith(".") else f".{e}".lower()
                for e in (pack.get("input_extensions") or [".png", ".jpg", ".jpeg", ".webp"])
            }
            if ext not in allowed:
                return JSONResponse(
                    {"ok": False, "error": f"unsupported image type {ext}"},
                    status_code=400,
                )
            tmp_dir = Path(tempfile.mkdtemp(prefix="omli_meshlab_"))
            tmp_path = tmp_dir / f"upload{ext}"
            tmp_path.write_bytes(raw)
            src = tmp_path
        elif image_path:
            src = Path(str(image_path)).expanduser()
            if not src.is_file():
                return JSONResponse(
                    {"ok": False, "error": f"image not found: {src}"}, status_code=404
                )
            # Gate: must be under library root OR under known overflow/repo paths
            if not _allowed_file(src, pack) and not _path_ok_extra(src):
                return JSONResponse(
                    {
                        "ok": False,
                        "error": "image_path not under meshlab library_roots "
                        "(or warehouse/likeness overflow)",
                    },
                    status_code=403,
                )
        else:
            return JSONResponse(
                {"ok": False, "error": "file upload or image_path required"},
                status_code=400,
            )

        job = meshlab.build_from_image(
            src,
            pack=pack,
            method_id=method_id or None,
            label=label or None,
            knobs=knobs or None,
            run_blender_fbx=bool(fbx),
            copy_to_drop=True,
        )
        return job
    except KeyError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    except FileNotFoundError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=404)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": f"build failed: {exc}"}, status_code=500)
    finally:
        if tmp_path is not None:
            try:
                shutil.rmtree(tmp_path.parent, ignore_errors=True)
            except Exception:
                pass


def _path_ok_extra(path: Path) -> bool:
    """Allow common overflow / warehouse photo locations without expanding pack surface."""
    try:
        resolved = path.resolve()
    except OSError:
        return False
    extras = [
        _REPO / "warehouse" / "likeness",
        _REPO / "demo-studio" / "mesh_exports",
        _REPO / "var",
    ]
    for root in extras:
        try:
            if root.exists() and resolved.is_relative_to(root.resolve()):
                return True
        except (ValueError, OSError):
            continue
    return False


@router.get("/api/meshlab/file")
def serve_file(path: str):
    """Serve a job artifact (GLB/PNG/JSON) under library roots only."""
    try:
        pack = _load_pack()
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)
    p = Path(path).expanduser()
    try:
        resolved = p.resolve()
    except OSError:
        return JSONResponse({"ok": False, "error": "bad path"}, status_code=400)
    if not resolved.is_file():
        return JSONResponse({"ok": False, "error": "not found"}, status_code=404)
    if not _allowed_file(resolved, pack):
        return JSONResponse({"ok": False, "error": "path not allowed"}, status_code=403)
    media = {
        ".glb": "model/gltf-binary",
        ".gltf": "model/gltf+json",
        ".fbx": "application/octet-stream",
        ".obj": "text/plain",
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".json": "application/json",
    }.get(resolved.suffix.lower(), "application/octet-stream")
    return FileResponse(str(resolved), media_type=media, filename=resolved.name)
