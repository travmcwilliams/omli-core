"""Studio Asset Lab — texture (S1) and creature (S2) testing over governed imagegen.

Domain subjects and style locks live in ``packs/assetlab.yaml`` (Primitive 1). This module
never names a material, creature, or vertical. Generation reuses the existing imagegen CLI
routes/jobs; the Lab only adds recipes, library browsing, promote-to-overflow, and tile QC.

Access control for files:
  - Ledger paths (same provenance ACL as /api/images/file), OR
  - Paths that resolve under a pack ``library_roots`` entry (overflow library).

Nothing outside those two sets is listable or servable.
"""
from __future__ import annotations

import json
import shutil
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import yaml
from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, JSONResponse

from omli.imagegen import ledger

_REPO = Path(__file__).resolve().parents[2]

# Test seams.
PACK_PATH: Path = _REPO / "packs" / "assetlab.yaml"
IMAGEGEN_PACK_PATH: Path = _REPO / "packs" / "imagegen.yaml"

router = APIRouter()

_IMAGE_MEDIA = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
}


def _load_pack() -> dict:
    with open(PACK_PATH, "r", encoding="utf-8") as handle:
        data = yaml.safe_load(handle) or {}
    if not isinstance(data, dict):
        raise ValueError("assetlab pack must be a mapping")
    return data


def _imagegen_ledger_path() -> str:
    with open(IMAGEGEN_PACK_PATH, "r", encoding="utf-8") as handle:
        pack = yaml.safe_load(handle) or {}
    return (pack.get("ledger") or {}).get("path", "var/imagegen/spend.jsonl")


def _roots(pack: dict) -> list[Path]:
    out: list[Path] = []
    for raw in pack.get("library_roots") or []:
        p = Path(str(raw)).expanduser().resolve()
        out.append(p)
    return out


def _exts(pack: dict) -> set[str]:
    raw = pack.get("library_extensions") or [".png", ".jpg", ".jpeg", ".webp"]
    return {str(e).lower() if str(e).startswith(".") else f".{e}".lower() for e in raw}


def _ledger_paths() -> set[str]:
    """Absolute path strings recorded on the imagegen spend ledger."""
    try:
        rows = list(ledger.read(_imagegen_ledger_path()))
    except Exception:  # noqa: BLE001 — missing ledger is empty, not fatal
        return set()
    paths: set[str] = set()
    for row in rows:
        for f in row.get("files") or []:
            try:
                paths.add(str(Path(f).resolve()))
            except OSError:
                paths.add(str(f))
    return paths


def _under_root(path: Path, roots: list[Path]) -> Optional[Path]:
    """Return the root that contains path, or None. Resolves path first."""
    try:
        resolved = path.resolve()
    except OSError:
        return None
    for root in roots:
        try:
            resolved.relative_to(root)
            return root
        except ValueError:
            continue
    return None


def _allowed(path: Path, pack: dict) -> bool:
    """True if path is ledger-recorded or under a library root."""
    try:
        resolved = path.resolve()
    except OSError:
        return False
    if str(resolved) in _ledger_paths():
        return True
    return _under_root(resolved, _roots(pack)) is not None


def _safe_segment(value: str, fallback: str = "untitled") -> str:
    """Filesystem-safe single path segment — no separators, no traversal."""
    cleaned = "".join(c if c.isalnum() or c in "-_." else "_" for c in (value or "").strip())
    cleaned = cleaned.strip("._") or fallback
    return cleaned[:80]


@router.get("/api/assetlab/pack")
def pack_meta():
    """Pack version + limits (no secrets)."""
    try:
        pack = _load_pack()
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": f"pack load failed: {exc}"}, status_code=500)
    from omli.assetlab.patterns import default_count, mosaic_size, offsets, rotate_enabled

    return {
        "ok": True,
        "pack_id": pack.get("pack_id"),
        "pack_version": pack.get("pack_version"),
        "limits": pack.get("limits") or {},
        "library_roots": [str(p) for p in _roots(pack)],
        "tile_patterns": {
            "default_count": default_count(pack),
            "mosaic": mosaic_size(pack),
            "rotate": rotate_enabled(pack),
            "offsets": offsets(pack),
        },
    }


@router.get("/api/assetlab/recipes")
def list_recipes(kind: str = "all"):
    """Recipes + style locks from the pack. kind=texture|creature|all."""
    try:
        pack = _load_pack()
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": f"pack load failed: {exc}"}, status_code=500)
    recipes = list(pack.get("recipes") or [])
    if kind in ("texture", "creature"):
        recipes = [r for r in recipes if (r.get("kind") or "") == kind]
    return {
        "ok": True,
        "pack_version": pack.get("pack_version"),
        "recipes": recipes,
        "style_locks": pack.get("style_locks") or [],
    }


def _compose_prompt(recipe: dict, subject: str, style_suffix: str) -> str:
    prefix = (recipe.get("prompt_prefix") or "").strip()
    subject = (subject or "").strip()
    suffix = (style_suffix or "").strip()
    parts = [p for p in (prefix, subject, suffix) if p]
    return " ".join(parts).strip()


@router.post("/api/assetlab/compose")
async def compose_prompt(request: Request):
    """Build the full prompt from recipe + subject + style lock (no generation)."""
    body = await request.json()
    recipe_id = str(body.get("recipe_id", "")).strip()
    subject = str(body.get("subject", "")).strip()
    style_id = str(body.get("style_lock_id", "")).strip()
    if not recipe_id or not subject:
        return JSONResponse(
            {"ok": False, "error": "recipe_id and subject required"}, status_code=400
        )
    try:
        pack = _load_pack()
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": f"pack load failed: {exc}"}, status_code=500)
    recipe = next((r for r in (pack.get("recipes") or []) if r.get("id") == recipe_id), None)
    if recipe is None:
        return JSONResponse({"ok": False, "error": "unknown recipe_id"}, status_code=404)
    style = next(
        (s for s in (pack.get("style_locks") or []) if s.get("id") == style_id), None
    )
    suffix = (style or {}).get("prompt_suffix") or ""
    from omli.assetlab.patterns import offset_at, offset_by_id, offsets as pattern_offsets

    pattern_id = str(body.get("pattern_id") or "").strip()
    pattern_index = body.get("pattern_index")
    offset = offset_by_id(pack, pattern_id) if pattern_id else None
    if offset is None and pattern_index is not None:
        try:
            offset = offset_at(pack, int(pattern_index))
        except (TypeError, ValueError):
            offset = None
    extra = (offset or {}).get("suffix") or ""
    prompt = _compose_prompt(recipe, subject, " ".join(p for p in (suffix, extra) if p))
    return {
        "ok": True,
        "prompt": prompt,
        "recipe_id": recipe_id,
        "kind": recipe.get("kind"),
        "role": recipe.get("role"),
        "defaults": recipe.get("defaults") or {},
        "tags": recipe.get("tags") or [],
        "tile_set": bool(recipe.get("tile_set") or "tileable" in (recipe.get("tags") or [])),
        "pattern_id": (offset or {}).get("id"),
        "pattern_offsets": pattern_offsets(pack),
    }


@router.post("/api/assetlab/compose-set")
async def compose_set(request: Request):
    """One prompt per pack pattern offset. Generation is a separate step."""
    body = await request.json()
    recipe_id = str(body.get("recipe_id", "")).strip()
    subject = str(body.get("subject", "")).strip()
    style_id = str(body.get("style_lock_id", "")).strip()
    if not recipe_id or not subject:
        return JSONResponse(
            {"ok": False, "error": "recipe_id and subject required"}, status_code=400
        )
    try:
        pack = _load_pack()
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": f"pack load failed: {exc}"}, status_code=500)
    recipe = next((r for r in (pack.get("recipes") or []) if r.get("id") == recipe_id), None)
    if recipe is None:
        return JSONResponse({"ok": False, "error": "unknown recipe_id"}, status_code=404)
    style = next(
        (s for s in (pack.get("style_locks") or []) if s.get("id") == style_id), None
    )
    suffix = (style or {}).get("prompt_suffix") or ""
    from omli.assetlab.patterns import default_count, offsets as pattern_offsets

    rows = pattern_offsets(pack)
    count = default_count(pack)
    if rows:
        count = min(count, len(rows))
    stride = int((pack.get("tile_patterns") or {}).get("seed_stride") or 17)
    patterns = []
    for i in range(count):
        row = rows[i] if i < len(rows) else {}
        extra = (row or {}).get("suffix") or ""
        patterns.append({
            "id": (row or {}).get("id") or f"p{i}",
            "label": (row or {}).get("label") or f"patch {i + 1}",
            "prompt": _compose_prompt(recipe, subject, " ".join(p for p in (suffix, extra) if p)),
            "seed_offset": i * stride,
            "index": i,
        })
    return {
        "ok": True,
        "recipe_id": recipe_id,
        "count": len(patterns),
        "patterns": patterns,
        "tile_set": bool(recipe.get("tile_set") or "tileable" in (recipe.get("tags") or [])),
    }


@router.get("/api/assetlab/library")
def library_list(limit: int = 0):
    """List images under pack library_roots (newest first by mtime)."""
    try:
        pack = _load_pack()
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": f"pack load failed: {exc}"}, status_code=500)
    caps = pack.get("limits") or {}
    max_list = int(caps.get("max_library_list") or 200)
    if limit and limit > 0:
        max_list = min(max_list, limit)
    exts = _exts(pack)
    items: list[dict[str, Any]] = []
    for root in _roots(pack):
        if not root.is_dir():
            continue
        for path in root.rglob("*"):
            if not path.is_file():
                continue
            if path.suffix.lower() not in exts:
                continue
            # Skip QC composites by default naming convention unless user wants them —
            # still list them so promote/QC results are visible, but tag them.
            try:
                st = path.stat()
                rel = str(path.relative_to(root)).replace("\\", "/")
            except (OSError, ValueError):
                continue
            name = path.name
            items.append({
                "path": str(path.resolve()),
                "name": name,
                "rel": rel,
                "root": str(root),
                "bytes": st.st_size,
                "mtime": datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).isoformat(),
                "is_qc": "_tile2x2_qc" in name.lower() or "_tile_organic_qc" in name.lower(),
            })
    items.sort(key=lambda x: x["mtime"], reverse=True)
    return {"ok": True, "images": items[:max_list], "total_matched": len(items)}


@router.get("/api/assetlab/file")
def library_file(p: str = ""):
    """Serve an image if it is under a library root or recorded in the imagegen ledger."""
    if not p:
        return JSONResponse({"ok": False, "error": "p required"}, status_code=400)
    try:
        pack = _load_pack()
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": f"pack load failed: {exc}"}, status_code=500)
    path = Path(p)
    if not _allowed(path, pack):
        return JSONResponse({"ok": False, "error": "not a library or ledger image"}, status_code=404)
    if not path.is_file():
        return JSONResponse({"ok": False, "error": "file missing on disk"}, status_code=404)
    media = _IMAGE_MEDIA.get(path.suffix.lower(), "application/octet-stream")
    return FileResponse(path, media_type=media)


@router.post("/api/assetlab/tile-qc")
async def tile_qc(request: Request):
    """Build a tile mosaic for seam / organic QC.

    ``layout=repeat`` (default for one path) is the old 2×2 stamp.
    ``layout=organic`` hashes a set of patches onto a larger grid so the field
    does not read as one wallpaper. One path + organic uses rotations as the
    pattern set.

    Writes ``{stem}_tile2x2_qc`` or ``{stem}_tile_organic_qc`` next to the first
    source when it lives under a library root; otherwise under
    ``{promote_default_root}/_qc/``.
    """
    body = await request.json()
    raw_paths = [str(p).strip() for p in (body.get("paths") or []) if str(p).strip()]
    single = str(body.get("path", "")).strip()
    if single and single not in raw_paths:
        raw_paths.insert(0, single)
    if not raw_paths:
        return JSONResponse({"ok": False, "error": "path required"}, status_code=400)
    try:
        pack = _load_pack()
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": f"pack load failed: {exc}"}, status_code=500)

    from omli.assetlab.patterns import (
        build_mosaic,
        mosaic_size,
        repeat_grid,
        rotate_enabled,
    )

    layout = str(body.get("layout") or "").strip().lower()
    if layout not in ("repeat", "organic"):
        layout = "organic" if len(raw_paths) > 1 else "repeat"

    srcs: list[Path] = []
    for raw in raw_paths:
        src = Path(raw)
        if not _allowed(src, pack):
            return JSONResponse(
                {"ok": False, "error": "path not in ledger or library roots"}, status_code=403
            )
        if not src.is_file():
            return JSONResponse({"ok": False, "error": "file missing on disk"}, status_code=404)
        srcs.append(src)

    try:
        from PIL import Image
    except ImportError:
        return JSONResponse(
            {"ok": False, "error": "Pillow required for tile QC (pip install pillow)"},
            status_code=500,
        )

    caps = pack.get("limits") or {}
    max_edge = int(caps.get("tile_qc_max_edge_px") or 2048)
    if layout == "organic":
        max_edge = min(max_edge, int(caps.get("tile_organic_max_edge_px") or 1024))

    opened: list[Any] = []
    try:
        for src in srcs:
            im = Image.open(src).convert("RGB")
            w, h = im.size
            if max(w, h) > max_edge:
                scale = max_edge / float(max(w, h))
                im = im.resize(
                    (max(1, int(w * scale)), max(1, int(h * scale))),
                    Image.Resampling.LANCZOS,
                )
            opened.append(im)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": f"cannot open image: {exc}"}, status_code=400)

    grid = body.get("grid")
    rotate = body.get("rotate")
    seed = body.get("seed")
    if layout == "organic":
        out = build_mosaic(
            opened,
            grid=int(grid) if grid else mosaic_size(pack),
            rotate=bool(rotate) if rotate is not None else rotate_enabled(pack),
            seed=int(seed) if seed is not None else 7,
        )
        tag = "tile_organic_qc"
    else:
        out = repeat_grid(opened[0], grid=int(grid) if grid else 2)
        tag = "tile2x2_qc"

    roots = _roots(pack)
    first = srcs[0]
    under = _under_root(first.resolve(), roots)
    if under is not None:
        dest = first.with_name(f"{first.stem}_{tag}{first.suffix}")
    else:
        default_root = Path(
            str(pack.get("promote_default_root") or (roots[0] if roots else ""))
        ).expanduser()
        if not roots or _under_root(default_root.resolve(), roots) is None:
            return JSONResponse(
                {"ok": False, "error": "promote_default_root not under library_roots"},
                status_code=500,
            )
        dest_dir = default_root.resolve() / "_qc"
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_dir / f"{first.stem}_{tag}{first.suffix or '.jpg'}"

    save_kwargs: dict[str, Any] = {}
    if dest.suffix.lower() in (".jpg", ".jpeg"):
        save_kwargs["quality"] = 92
    try:
        out.save(dest, **save_kwargs)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": f"write failed: {exc}"}, status_code=500)

    return {
        "ok": True,
        "source": str(first.resolve()),
        "sources": [str(p.resolve()) for p in srcs],
        "qc_path": str(dest.resolve()),
        "size": list(out.size),
        "layout": layout,
        "variants": len(opened),
    }


@router.post("/api/assetlab/promote")
async def promote(request: Request):
    """Copy an allowed image into the library tree: {root}/{project}/{material}/{name}.

    Source must be ledger-recorded or already under a library root. Does not delete the
    source. Writes a small sidecar JSON next to the copy with provenance fields.
    """
    body = await request.json()
    raw = str(body.get("path", "")).strip()
    project = _safe_segment(str(body.get("project", "")).strip(), "project")
    material = _safe_segment(str(body.get("material", "")).strip(), "material")
    name = str(body.get("name", "")).strip()
    role = _safe_segment(str(body.get("role", "surface")).strip(), "surface")
    recipe_id = str(body.get("recipe_id", "")).strip()
    if not raw:
        return JSONResponse({"ok": False, "error": "path required"}, status_code=400)
    try:
        pack = _load_pack()
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": f"pack load failed: {exc}"}, status_code=500)

    src = Path(raw)
    if not _allowed(src, pack):
        return JSONResponse(
            {"ok": False, "error": "path not in ledger or library roots"}, status_code=403
        )
    if not src.is_file():
        return JSONResponse({"ok": False, "error": "file missing on disk"}, status_code=404)

    caps = pack.get("limits") or {}
    max_bytes = int(caps.get("max_promote_bytes") or 25_000_000)
    size = src.stat().st_size
    if size > max_bytes:
        return JSONResponse(
            {"ok": False, "error": f"file exceeds max_promote_bytes ({max_bytes})"},
            status_code=400,
        )

    roots = _roots(pack)
    default_root = Path(
        str(pack.get("promote_default_root") or (roots[0] if roots else ""))
    ).expanduser().resolve()
    if not roots or _under_root(default_root, roots) is None:
        return JSONResponse(
            {"ok": False, "error": "promote_default_root not under library_roots"},
            status_code=500,
        )

    ext = src.suffix.lower() if src.suffix else ".png"
    if name:
        dest_name = _safe_segment(Path(name).stem, "asset") + ext
    else:
        dest_name = f"{_safe_segment(src.stem, 'asset')}_{uuid.uuid4().hex[:6]}{ext}"

    dest_dir = default_root / project / material
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / dest_name
    if dest.exists():
        dest = dest_dir / f"{dest.stem}_{uuid.uuid4().hex[:4]}{dest.suffix}"

    shutil.copy2(src, dest)
    sidecar = {
        "promoted_at": datetime.now(timezone.utc).isoformat(),
        "source": str(src.resolve()),
        "dest": str(dest.resolve()),
        "project": project,
        "material": material,
        "role": role,
        "recipe_id": recipe_id or None,
        "pack_id": pack.get("pack_id"),
        "pack_version": pack.get("pack_version"),
        "produced_by": "omli.viz.assetlab",
    }
    sidecar_path = dest.with_suffix(dest.suffix + ".meta.json")
    sidecar_path.write_text(json.dumps(sidecar, indent=2) + "\n", encoding="utf-8")

    return {
        "ok": True,
        "dest": str(dest.resolve()),
        "sidecar": str(sidecar_path.resolve()),
        "bytes": dest.stat().st_size,
    }
