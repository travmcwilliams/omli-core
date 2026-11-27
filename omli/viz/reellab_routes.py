"""Studio Reel Lab — storyboard a clip library into a reel, and render it.

Thin surface over omli.reellab. The clip library, output roots, looks, formats
and caption styling all come from packs/reellab.yaml; this module names no
subject vocabulary of its own.

Two gates, both deliberate:

* **path gate** — media and reels are served only from roots the pack
  allow-lists, so a crafted ``path`` cannot read the rest of the disk.
* **human gate** — ``POST /render`` refuses without ``confirm=true``. A render
  is minutes of CPU and writes a file; it is not something a page poll should
  be able to start.
"""
from __future__ import annotations

import datetime as _dt
import json
from pathlib import Path
from typing import Any, Optional

import yaml
from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, JSONResponse

from omli.reellab import analyze as _ana
from omli.reellab import library as _lib
from omli.reellab import looks as _looks
from omli.reellab import render as _render
from omli.reellab import storyboard as _sb

_REPO = Path(__file__).resolve().parents[2]
PAGE_PATH: Path = _REPO / "warehouse" / "reellab.html"
PACK_PATH: Path = _REPO / "packs" / "reellab.yaml"

router = APIRouter()


def _load_pack() -> dict:
    with open(PACK_PATH, "r", encoding="utf-8") as handle:
        data = yaml.safe_load(handle) or {}
    if not isinstance(data, dict):
        raise ValueError("reellab pack must be a mapping")
    return data


def _roots(pack: dict) -> list[Path]:
    cfg = pack.get("library") or {}
    out = pack.get("output") or {}
    raw = [
        Path(str(cfg.get("manifest") or "")).parent if cfg.get("manifest") else None,
        out.get("reel_dir"),
        out.get("storyboard_dir"),
        *(cfg.get("extra_roots") or []),
    ]
    roots: list[Path] = []
    for item in raw:
        if not item:
            continue
        try:
            roots.append(Path(str(item)).expanduser().resolve())
        except (OSError, ValueError):
            continue
    return roots


def _under(path: Path, roots: list[Path]) -> bool:
    try:
        resolved = path.expanduser().resolve()
    except (OSError, ValueError):
        return False
    for root in roots:
        try:
            if resolved.is_relative_to(root):
                return True
        except (OSError, ValueError):
            continue
    return False


def _append_ledger(pack: dict, row: dict) -> None:
    path = Path(str((pack.get("output") or {}).get("ledger") or "var/reellab/runs.jsonl"))
    if not path.is_absolute():
        path = _REPO / path
    path.parent.mkdir(parents=True, exist_ok=True)
    row = dict(row)
    row.setdefault("ts", _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds"))
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row, ensure_ascii=False) + "\n")


def _fields(pack: dict) -> tuple[str, str, str]:
    cfg = pack.get("library") or {}
    group = str(cfg.get("group_field") or "subject")
    facet = str(cfg.get("facet_field") or "subject")
    return group, facet, str(cfg.get("caption_field") or facet)


def _open_library(pack: dict) -> list[_lib.Clip]:
    cfg = pack.get("library") or {}
    manifest = Path(str(cfg.get("manifest") or ""))
    if not manifest.exists():
        return []
    return _lib.load_library(
        manifest,
        id_field=str(cfg.get("id_field") or "clip_id"),
        path_field=str(cfg.get("path_field") or "path"),
        duration_field=str(cfg.get("duration_field") or "duration_s"),
        label_field=str(cfg.get("label_field") or "title"),
    )


def _storyboard_dir(pack: dict) -> Path:
    return Path(str((pack.get("output") or {}).get("storyboard_dir")
                    or (_REPO / "reels" / "storyboards")))


def _storyboard_path(pack: dict, name: str) -> Optional[Path]:
    """Resolve a storyboard by name, refusing anything outside its directory."""
    safe = Path(str(name or "")).name  # strips any directory component
    if not safe:
        return None
    root = _storyboard_dir(pack)
    path = root / f"{safe}.json"
    try:
        if not path.resolve().parent == root.resolve():
            return None
    except (OSError, ValueError):
        return None
    return path


def _loudness(pack: dict) -> dict[str, float]:
    """clip_id -> measured LUFS, so each shot can be levelled by flat gain."""
    configured = str((pack.get("output") or {}).get("analysis") or "").strip()
    if configured:
        path = Path(configured)
    else:
        manifest = Path(str((pack.get("library") or {}).get("manifest") or "."))
        path = manifest.parent / "analysis.jsonl"
    return {cid: rec["loudness_lufs"]
            for cid, rec in _ana.load_analysis(path).items()
            if rec.get("loudness_lufs") is not None}


@router.get("/studio/reel")
def reel_lab_page():
    if not PAGE_PATH.is_file():
        return JSONResponse({"ok": False, "error": "reellab.html missing"}, status_code=404)
    return FileResponse(PAGE_PATH)


@router.get("/api/studio/reel/config")
def config():
    pack = _load_pack()
    group, facet, caption = _fields(pack)
    formats = pack.get("formats") or _looks.FORMATS
    looks = pack.get("looks") or _looks.LOOKS
    return {
        "ok": True,
        "pack_version": pack.get("pack_version"),
        "formats": sorted(formats.keys()),
        "looks": sorted(looks.keys()),
        "default_format": pack.get("default_format") or "vertical",
        "default_look": pack.get("default_look") or "punch",
        "group_field": group,
        "facet_field": facet,
        "caption_field": caption,
        "shot": pack.get("shot") or {},
        "publish": bool((pack.get("provenance") or {}).get("publish")),
    }


@router.get("/api/studio/reel/library")
def library():
    pack = _load_pack()
    clips = _open_library(pack)
    group, facet, _ = _fields(pack)
    gone = set(_lib.missing(clips))
    rows = []
    for c in clips:
        rows.append({
            "clip_id": c.clip_id,
            "title": c.label,
            "duration_s": c.duration_s,
            "group": str(c.meta.get(group) or ""),
            "facet": str(c.meta.get(facet) or ""),
            "channel": str(c.meta.get("channel") or ""),
            "url": str(c.meta.get("url") or ""),
            "missing": c.clip_id in gone,
        })
    return {"ok": True, "count": len(rows), "missing": len(gone), "clips": rows}


@router.get("/api/studio/reel/media")
def media(path: str):
    """Serve one media file, only from an allow-listed root."""
    pack = _load_pack()
    target = Path(str(path))
    if not _under(target, _roots(pack)):
        return JSONResponse({"ok": False, "error": "path is outside the allow-listed roots"},
                            status_code=403)
    if not target.is_file():
        return JSONResponse({"ok": False, "error": "not found"}, status_code=404)
    return FileResponse(target)


@router.get("/api/studio/reel/storyboards")
def storyboards():
    pack = _load_pack()
    root = _storyboard_dir(pack)
    rows = []
    if root.is_dir():
        for path in sorted(root.glob("*.json")):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                continue
            rows.append({
                "name": data.get("name") or path.stem,
                "shots": len(data.get("shots") or []),
                "format": data.get("format") or "",
                "look": data.get("look") or "",
            })
    return {"ok": True, "storyboards": rows}


@router.get("/api/studio/reel/storyboard")
def get_storyboard(name: str):
    pack = _load_pack()
    path = _storyboard_path(pack, name)
    if path is None or not path.is_file():
        return JSONResponse({"ok": False, "error": "no such storyboard"}, status_code=404)
    board = _sb.Storyboard.from_dict(json.loads(path.read_text(encoding="utf-8")))
    index = _lib.index(_open_library(pack))
    return {
        "ok": True,
        "storyboard": board.to_dict(),
        "problems": _sb.validate(board, index),
        "timeline": _sb.build_timeline(board, index),
    }


@router.post("/api/studio/reel/storyboard")
async def put_storyboard(request: Request):
    """Save a storyboard. Validation is reported, never enforced on save.

    An editor mid-edit is routinely invalid - refusing to save it would lose
    work. Render is where invalid stops being allowed.
    """
    pack = _load_pack()
    body = await request.json()
    board = _sb.Storyboard.from_dict(body or {})
    if not board.name:
        return JSONResponse({"ok": False, "error": "storyboard needs a name"}, status_code=400)
    path = _storyboard_path(pack, board.name)
    if path is None:
        return JSONResponse({"ok": False, "error": "invalid storyboard name"}, status_code=400)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(board.to_dict(), indent=1), encoding="utf-8")

    index = _lib.index(_open_library(pack))
    return {
        "ok": True,
        "saved": str(path),
        "problems": _sb.validate(board, index),
        "timeline": _sb.build_timeline(board, index),
    }


@router.post("/api/studio/reel/render")
async def render(request: Request):
    """Render a storyboard. Human-gated: refuses without confirm=true."""
    pack = _load_pack()
    body = await request.json()
    name = str((body or {}).get("name") or "")
    if not bool((body or {}).get("confirm")):
        return JSONResponse(
            {"ok": False, "error": "render is human-gated - pass confirm=true"},
            status_code=400)

    path = _storyboard_path(pack, name)
    if path is None or not path.is_file():
        return JSONResponse({"ok": False, "error": "no such storyboard"}, status_code=404)
    board = _sb.Storyboard.from_dict(json.loads(path.read_text(encoding="utf-8")))

    index = _lib.index(_open_library(pack))
    problems = _sb.validate(board, index)
    if problems:
        return JSONResponse({"ok": False, "error": "storyboard does not validate",
                             "problems": problems}, status_code=400)

    timeline = _sb.build_timeline(board, index)
    out_dir = Path(str((pack.get("output") or {}).get("reel_dir") or (_REPO / "reels")))
    work_dir = Path(str((pack.get("output") or {}).get("work_dir") or (out_dir / "_work")))
    out_path = out_dir / f"{board.name}.mp4"

    try:
        result = _render.render_reel(
            timeline, index, out_path,
            work_dir=work_dir,
            pack_looks=pack.get("looks"),
            pack_formats=pack.get("formats"),
            caption_style=pack.get("captions"),
            target_lufs=(pack.get("audio") or {}).get(
                "target_lufs", _render.DEFAULT_TARGET_LUFS),
            loudness=_loudness(pack),
        )
    except _render.RenderError as exc:
        _append_ledger(pack, {"name": board.name, "ok": False, "error": str(exc)})
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)

    _append_ledger(pack, {
        "name": board.name,
        "storyboard": str(path),
        "format": board.format,
        "shots": timeline["shot_count"],
        "planned_s": timeline["duration_s"],
        "ok": result.ok,
        "output": result.output if result.ok else "",
        "seconds": result.seconds,
        "bytes": result.bytes,
        "joined_by": result.joined_by,
        "elapsed_s": result.elapsed_s,
        "error": result.error,
        "actor": "ui:reellab",
        "sources": [
            {"clip_id": s["clip_id"],
             "channel": str(getattr(index.get(s["clip_id"]), "meta", {}).get("channel") or ""),
             "url": str(getattr(index.get(s["clip_id"]), "meta", {}).get("url") or "")}
            for s in timeline["shots"]
        ],
    })

    if not result.ok:
        return JSONResponse({"ok": False, "error": result.error}, status_code=500)
    return {
        "ok": True,
        "output": result.output,
        "seconds": result.seconds,
        "bytes": result.bytes,
        "joined_by": result.joined_by,
        "elapsed_s": result.elapsed_s,
    }


@router.get("/api/studio/reel/runs")
def runs(limit: int = 25):
    pack = _load_pack()
    path = Path(str((pack.get("output") or {}).get("ledger") or "var/reellab/runs.jsonl"))
    if not path.is_absolute():
        path = _REPO / path
    rows: list[dict[str, Any]] = []
    if path.is_file():
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return {"ok": True, "runs": rows[-int(limit):][::-1]}
