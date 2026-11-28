"""Studio Edit Lab — the timeline editor surface.

Thin over omli.editlab. The clip library, storage roots, formats, presets and
caption styling come from packs/editlab.yaml; this module names no subject
vocabulary of its own.

Three gates, and each exists for a measured reason:

* **path gate** — media and reels serve only from pack-allow-listed roots.
* **human gate** — render, transcribe and matte all refuse without
  ``confirm=true``. Matting one 3.5s clip took 32 seconds; transcription runs
  for minutes. None of that should start from an idle click or a page poll.
* **save is never gated** — an editor mid-edit is routinely invalid, and
  refusing to save it loses work. Validation is reported; render is where
  invalid stops being allowed.

The preview frame endpoint runs the **same compositor the render uses**, at
half resolution (~590 ms/frame). That is the point: what you see on pause is
what will render, rather than a second approximation that drifts from it.
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import json
import os
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Optional

import yaml
from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, JSONResponse, Response

from omli.editlab import audio as _aud
from omli.editlab import document as _doc
from omli.editlab import effects as _fx
from omli.editlab import engine as _eng
from omli.editlab import matte as _mtt
from omli.editlab import router as _rt
from omli.editlab import template as _tpl
from omli.editlab import text as _txt
from omli.editlab import transcribe as _asr
from omli.editlab.document import Project

_REPO = Path(__file__).resolve().parents[2]
PAGE_PATH: Path = _REPO / "warehouse" / "editlab.html"
PACK_PATH: Path = _REPO / "packs" / "editlab.yaml"
ARRANGE_PAGE_PATH: Path = _REPO / "warehouse" / "editlab_arrange.html"

#: Media roots that are always allow-listed in addition to the pack's (absolute paths only).
#: Empty by default: list your media folders in the pack's ``library.extra_roots``.
_EXTRA_ROOTS: tuple[str, ...] = ()

router = APIRouter()


def _load_pack() -> dict:
    with open(PACK_PATH, "r", encoding="utf-8") as handle:
        data = yaml.safe_load(handle) or {}
    if not isinstance(data, dict):
        raise ValueError("editlab pack must be a mapping")
    return data


def _store(pack: dict, key: str, default: str) -> Path:
    p = Path(str((pack.get("storage") or {}).get(key) or default))
    p.mkdir(parents=True, exist_ok=True)
    return p


def _raw_abs(path: Path) -> Path:
    """Absolute with ``..`` collapsed, but junctions/symlinks NOT followed.

    A media folder may be an NTFS junction or a symlink into another folder. ``resolve()`` follows them, so a guard that
    only compares resolved forms rejects a raw path whose root is listed by
    its old name, and vice versa. Both forms are compared instead.
    """
    return Path(os.path.normpath(os.path.abspath(str(Path(str(path)).expanduser()))))


def _forms(path: Path) -> list[Path]:
    out: list[Path] = []
    try:
        out.append(_raw_abs(path))
    except (OSError, ValueError):
        pass
    try:
        res = Path(str(path)).expanduser().resolve()
        if res not in out:
            out.append(res)
    except (OSError, ValueError, RuntimeError):
        pass
    return out


def _roots(pack: dict) -> list[Path]:
    cfg = pack.get("library") or {}
    st = pack.get("storage") or {}
    raw = [Path(str(cfg.get("manifest") or "")).parent if cfg.get("manifest") else None,
           st.get("reels"), st.get("projects"), st.get("snapshots"),
           *(cfg.get("extra_roots") or []),
           *[r for r in _EXTRA_ROOTS if Path(r).is_absolute()]]
    out: list[Path] = []
    for item in raw:
        if not item:
            continue
        for form in _forms(Path(str(item))):
            if form not in out:
                out.append(form)
    return out


def _under(path: Path, roots: list[Path]) -> bool:
    """True when the raw OR the resolved form of ``path`` sits under a root."""
    for cand in _forms(path):
        for root in roots:
            try:
                if cand == root or cand.is_relative_to(root):
                    return True
            except (OSError, ValueError):
                continue
    return False


def _project_path(pack: dict, name: str) -> Optional[Path]:
    safe = Path(str(name or "")).name
    if not safe:
        return None
    root = _store(pack, "projects", "projects")
    path = root / f"{safe}.json"
    try:
        if path.resolve().parent != root.resolve():
            return None
    except (OSError, ValueError):
        return None
    return path


def _library(pack: dict):
    from omli.reellab import library as lib
    cfg = pack.get("library") or {}
    manifest = Path(str(cfg.get("manifest") or ""))
    if not manifest.exists():
        return {}
    return lib.index(lib.load_library(
        manifest,
        id_field=str(cfg.get("id_field") or "clip_id"),
        path_field=str(cfg.get("path_field") or "path"),
        duration_field=str(cfg.get("duration_field") or "duration_s"),
        label_field=str(cfg.get("label_field") or "title")))


def _fmt(pack: dict, name: str) -> dict:
    formats = pack.get("formats") or {}
    key = name or str(pack.get("default_format") or "vertical")
    return dict(formats.get(key) or {"w": 1080, "h": 1920, "fit": "blur", "fps": 30})


def _ledger(pack: dict) -> Path:
    p = Path(str((pack.get("storage") or {}).get("ledger") or "var/editlab/runs.jsonl"))
    return p if p.is_absolute() else _REPO / p


def _cues(proj: Project, pack: dict) -> list:
    """Clip captions plus any cached transcript, chronological."""
    style = dict(pack.get("captions") or {})
    cues = _txt.cues_from_clips(proj) + _txt.cues_from_script(proj)
    root = _store(pack, "transcripts", "transcripts")
    model = str((pack.get("asr") or {}).get("model") or "base")
    for c in proj.clips:
        words = _asr.load_cached(root, c.clip_id, model)
        if not words:
            continue
        local = _asr.window(words, float(c.src_in), float(c.src_in) + c.src_span)
        rate = c.speed if c.speed and c.speed > 0 else 1.0
        if rate != 1.0:
            local = [_txt.Word(w.text, w.t0 / rate, w.t1 / rate) for w in local]
        cues += _txt.words_to_cues(_asr.shift(local, float(c.t0)), style=style)
    return _txt.order(cues)


# --------------------------------------------------------------------------

@router.get("/studio/edit")
def edit_lab_page():
    if not PAGE_PATH.is_file():
        return JSONResponse({"ok": False, "error": "editlab.html missing"},
                            status_code=404)
    return FileResponse(PAGE_PATH)


@router.get("/api/studio/edit/config")
def config():
    pack = _load_pack()
    effects = []
    for name in _fx.names():
        e = _fx.get(name)
        effects.append({
            "name": name, "category": e.category, "doc": e.doc,
            "cv2_only": e.cv2_only,
            "params": [{"name": p.name, "kind": p.kind, "default": p.default,
                        "lo": p.lo, "hi": p.hi} for p in e.params],
        })
    return {
        "ok": True,
        "pack_version": pack.get("pack_version"),
        "formats": pack.get("formats") or {},
        "default_format": pack.get("default_format") or "vertical",
        "presets": sorted((pack.get("presets") or {}).keys()),
        "effects": effects,
        "blend_modes": sorted(__import__(
            "omli.editlab.compositor", fromlist=["BLEND_MODES"]).BLEND_MODES),
        "mask_kinds": sorted(list(__import__(
            "omli.editlab.masks", fromlist=["BUILDERS"]).BUILDERS) + ["chroma", "matte"]),
        "layers": pack.get("layers") or [],
        "captions": pack.get("captions") or {},
        "group_field": (pack.get("library") or {}).get("group_field", "subject"),
        "facet_field": (pack.get("library") or {}).get("facet_field", "subject"),
        "asr_available": _asr.available()[0],
        "matte_available": _mtt.available()[0],
        "publish": bool((pack.get("provenance") or {}).get("publish")),
    }


@router.get("/api/studio/edit/library")
def library():
    pack = _load_pack()
    from omli.reellab import library as lib
    clips = list(_library(pack).values())
    cfg = pack.get("library") or {}
    group = str(cfg.get("group_field") or "subject")
    facet = str(cfg.get("facet_field") or "subject")
    gone = set(lib.missing(clips))
    rows = [{
        "clip_id": c.clip_id, "title": c.label, "duration_s": c.duration_s,
        "group": str(c.meta.get(group) or ""), "facet": str(c.meta.get(facet) or ""),
        "channel": str(c.meta.get("channel") or ""), "url": str(c.meta.get("url") or ""),
        "missing": c.clip_id in gone,
    } for c in clips]
    return {"ok": True, "count": len(rows), "missing": len(gone), "clips": rows}


@router.get("/api/studio/edit/projects")
def projects():
    pack = _load_pack()
    root = _store(pack, "projects", "projects")
    rows = []
    for path in sorted(root.glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue
        clips = data.get("clips") or []
        rows.append({
            "name": data.get("name") or path.stem,
            "clips": len(clips),
            "duration_s": round(max([float(c.get("t1") or 0) for c in clips] or [0]), 2),
            "format": data.get("format") or "",
            "parent": data.get("parent") or "",
            "slots": len(data.get("slots") or []),
        })
    return {"ok": True, "projects": rows}


@router.get("/api/studio/edit/project")
def get_project(name: str):
    pack = _load_pack()
    path = _project_path(pack, name)
    if path is None or not path.is_file():
        return JSONResponse({"ok": False, "error": "no such project"}, status_code=404)
    proj = Project.load(path)
    lib = _library(pack)
    decision = _rt.route(proj)
    return {
        "ok": True,
        "project": proj.to_dict(),
        "problems": _doc.validate(proj, lib, _fx.names()),
        "lane": decision.lane,
        "reasons": decision.reasons,
        "duration_s": round(proj.duration, 3),
        "slots": _tpl.describe(proj),
    }


@router.post("/api/studio/edit/project")
async def put_project(request: Request):
    """Save. Validation is reported, never enforced - a mid-edit document is
    routinely invalid and refusing to save it would lose work."""
    pack = _load_pack()
    body = await request.json()
    try:
        proj = Project.from_dict(body or {})
    except _doc.DocumentError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    if not proj.name:
        return JSONResponse({"ok": False, "error": "a project needs a name"},
                            status_code=400)
    path = _project_path(pack, proj.name)
    if path is None:
        return JSONResponse({"ok": False, "error": "invalid project name"},
                            status_code=400)
    proj.save(path)
    lib = _library(pack)
    decision = _rt.route(proj)
    return {"ok": True, "saved": str(path),
            "problems": _doc.validate(proj, lib, _fx.names()),
            "lane": decision.lane, "reasons": decision.reasons,
            "duration_s": round(proj.duration, 3)}


@router.get("/api/studio/edit/frame")
def frame(name: str, t: float = 0.0, scale: float = 0.5, captions: int = 1):
    """The truthful preview: the same compositor the render uses, half size."""
    pack = _load_pack()
    path = _project_path(pack, name)
    if path is None or not path.is_file():
        return JSONResponse({"ok": False, "error": "no such project"}, status_code=404)
    proj = Project.load(path)
    spec = _fmt(pack, proj.format)
    try:
        img = _eng.preview_frame(
            proj, _library(pack), max(0.0, float(t)),
            scale=max(0.1, min(1.0, float(scale))),
            matte_root=_store(pack, "mattes", "mattes"),
            fit_mode=str(spec.get("fit") or "blur"),
            cues=_cues(proj, pack) if captions else None,
            caption_style=pack.get("captions"))
        body = _eng.encode_jpeg(img)
    except Exception as exc:  # noqa: BLE001 - a preview must never 500 the editor
        return JSONResponse({"ok": False, "error": str(exc)[:300]}, status_code=500)
    return Response(content=body, media_type="image/jpeg",
                    headers={"Cache-Control": "no-store"})


@router.get("/api/studio/edit/media")
def media(path: str, request: Request):
    pack = _load_pack()
    target = Path(str(path))
    if not _under(target, _roots(pack)):
        return JSONResponse({"ok": False, "error": "path is outside the allow-listed roots"},
                            status_code=403)
    if not target.is_file():
        return JSONResponse({"ok": False, "error": "not found"}, status_code=404)
    return _file_with_ranges(target, request)


@router.post("/api/studio/edit/render")
async def render(request: Request):
    pack = _load_pack()
    body = await request.json()
    if not bool((body or {}).get("confirm")):
        return JSONResponse(
            {"ok": False, "error": "render is human-gated - pass confirm=true"},
            status_code=400)
    path = _project_path(pack, str((body or {}).get("name") or ""))
    if path is None or not path.is_file():
        return JSONResponse({"ok": False, "error": "no such project"}, status_code=404)
    proj = Project.load(path)
    lib = _library(pack)

    problems = _doc.validate(proj, lib, _fx.names())
    if problems:
        return JSONResponse({"ok": False, "error": "project does not validate",
                             "problems": problems}, status_code=400)

    spec = _fmt(pack, proj.format)
    audio_cfg = pack.get("audio") or {}
    out = _store(pack, "reels", "reels") / f"{proj.name}.mp4"
    cues = _cues(proj, pack)
    res = _eng.render(
        proj, lib, out,
        work_dir=_store(pack, "work", "_work"),
        matte_root=_store(pack, "mattes", "mattes"),
        fit_mode=str(spec.get("fit") or "blur"),
        force_lane=str((body or {}).get("lane") or ""),
        cues=cues, caption_style=pack.get("captions"),
        target_lufs=audio_cfg.get("target_lufs", _aud.TARGET_LUFS),
        ceiling_dbfs=float(audio_cfg.get("peak_ceiling_dbfs", _aud.PEAK_CEILING_DBFS)))

    _eng.append_ledger(_ledger(pack), {
        "name": proj.name, "lane": res.lane, "reasons": res.reasons,
        "ok": res.ok, "output": res.output if res.ok else "",
        "frames": res.frames, "seconds": res.seconds, "bytes": res.bytes,
        "elapsed_s": res.elapsed_s, "fps": res.fps,
        "has_audio": res.has_audio, "cues": res.cues,
        "error": res.error, "actor": "ui:editlab",
        "sources": [{"clip_id": c.clip_id,
                     "channel": str(getattr(lib.get(c.clip_id), "meta", {}).get("channel") or ""),
                     "url": str(getattr(lib.get(c.clip_id), "meta", {}).get("url") or "")}
                    for c in proj.clips if c.clip_id],
    })

    if not res.ok:
        return JSONResponse({"ok": False, "error": res.error}, status_code=500)
    if cues:
        Path(res.output).with_suffix(".srt").write_text(
            _txt.to_srt(cues), encoding="utf-8")
    if proj.credits:
        # a licence CONDITION, not a courtesy - see Project.credits
        Path(res.output).with_suffix(".credits.txt").write_text(
            "\n".join(proj.credits) + "\n", encoding="utf-8")
    return {"ok": True, "output": res.output, "lane": res.lane,
            "seconds": res.seconds, "bytes": res.bytes, "fps": res.fps,
            "elapsed_s": res.elapsed_s, "has_audio": res.has_audio,
            "cues": res.cues}


@router.post("/api/studio/edit/transcribe")
async def transcribe(request: Request):
    pack = _load_pack()
    body = await request.json()
    ok, why = _asr.available()
    if not ok:
        return JSONResponse({"ok": False, "error": why}, status_code=400)
    if not bool((body or {}).get("confirm")):
        return JSONResponse(
            {"ok": False, "error": "transcription runs for minutes - pass confirm=true"},
            status_code=400)
    path = _project_path(pack, str((body or {}).get("name") or ""))
    if path is None or not path.is_file():
        return JSONResponse({"ok": False, "error": "no such project"}, status_code=404)
    proj = Project.load(path)
    lib = _library(pack)
    root = _store(pack, "transcripts", "transcripts")
    model = str((pack.get("asr") or {}).get("model") or "base")

    done, seen = [], set()
    for c in proj.clips:
        if not c.clip_id or c.clip_id in seen:
            continue
        seen.add(c.clip_id)
        src = lib.get(c.clip_id)
        media_path = Path(getattr(src, "path", "") or c.source)
        if not media_path.exists():
            continue
        try:
            words, cached = _asr.for_clip(root, c.clip_id, media_path, model=model)
        except _asr.TranscribeError as exc:
            return JSONResponse({"ok": False, "error": str(exc)[:300]}, status_code=500)
        done.append({"clip_id": c.clip_id, "words": len(words), "cached": cached})
    return {"ok": True, "clips": done, "model": model}


@router.post("/api/studio/edit/matte")
async def matte(request: Request):
    pack = _load_pack()
    body = await request.json()
    ok, why = _mtt.available()
    if not ok:
        return JSONResponse({"ok": False, "error": why}, status_code=400)
    path = _project_path(pack, str((body or {}).get("name") or ""))
    if path is None or not path.is_file():
        return JSONResponse({"ok": False, "error": "no such project"}, status_code=404)
    proj = Project.load(path)
    want = str((body or {}).get("clip") or "")
    targets = [c for c in proj.clips if not want or c.id == want]
    est = sum(_mtt.estimate(c.duration, proj.fps) for c in targets)

    if not bool((body or {}).get("confirm")):
        return JSONResponse(
            {"ok": False, "error": "matting is expensive - pass confirm=true",
             "estimate_s": round(est, 1), "clips": len(targets)}, status_code=400)

    lib = _library(pack)
    root = _store(pack, "mattes", "mattes")
    model = str((body or {}).get("model") or _mtt.DEFAULT_MODEL)
    made = []
    for c in targets:
        src = lib.get(c.clip_id)
        media_path = Path(getattr(src, "path", "") or c.source)
        mid = _mtt.matte_id_for(c.clip_id, float(c.src_in), c.src_span, model)
        res = _mtt.generate(media_path, root, mid, src_in=float(c.src_in),
                            duration=c.src_span, fps=proj.fps, model=model)
        made.append({"clip": c.id, "matte_id": mid, "frames": res.frames,
                     "ok": res.ok, "cached": res.cached, "error": res.error})
        if res.ok and bool((body or {}).get("attach")):
            c.masks.append(_doc.Mask(kind="matte", params={"matte_id": mid},
                                     feather=float((body or {}).get("feather") or 6)))
    if bool((body or {}).get("attach")):
        proj.save(path)
    return {"ok": True, "mattes": made, "estimate_s": round(est, 1)}


@router.post("/api/studio/edit/template")
async def template(request: Request):
    pack = _load_pack()
    body = await request.json()
    path = _project_path(pack, str((body or {}).get("name") or ""))
    if path is None or not path.is_file():
        return JSONResponse({"ok": False, "error": "no such project"}, status_code=404)
    proj = Project.load(path)

    marks = (body or {}).get("mark")
    if marks:
        try:
            _tpl.mark(proj, list(marks), (body or {}).get("wants") or {})
        except _tpl.TemplateError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        proj.save(path)

    problems: list[str] = []
    if bool((body or {}).get("fill")):
        from omli.reellab import analyze as ana
        apath = Path(str((pack.get("library") or {}).get("analysis") or ""))
        analysis = ana.load_analysis(apath) if apath.exists() else {}
        proj, problems = _tpl.fill(proj, _library(pack), analysis)
        into = str((body or {}).get("into") or proj.name)
        proj.name = into
        dest = _project_path(pack, into)
        if dest is None:
            return JSONResponse({"ok": False, "error": "invalid name"}, status_code=400)
        proj.save(dest)

    return {"ok": True, "slots": _tpl.describe(proj), "problems": problems,
            "name": proj.name}


@router.post("/api/studio/edit/snapshot")
async def snapshot(request: Request):
    pack = _load_pack()
    body = await request.json()
    path = _project_path(pack, str((body or {}).get("name") or ""))
    if path is None or not path.is_file():
        return JSONResponse({"ok": False, "error": "no such project"}, status_code=404)
    proj = Project.load(path)
    label = Path(str((body or {}).get("label") or
                     _dt.datetime.now().strftime("%Y%m%dT%H%M%S"))).name
    out = _store(pack, "snapshots", "snapshots") / f"{proj.name}@{label}.json"
    proj.save(out)
    return {"ok": True, "snapshot": str(out), "label": label}


@router.post("/api/studio/edit/fork")
async def fork(request: Request):
    """A fork records its parent and copies no media - it is a text file."""
    pack = _load_pack()
    body = await request.json()
    path = _project_path(pack, str((body or {}).get("name") or ""))
    into = str((body or {}).get("into") or "")
    dest = _project_path(pack, into)
    if path is None or not path.is_file():
        return JSONResponse({"ok": False, "error": "no such project"}, status_code=404)
    if dest is None:
        return JSONResponse({"ok": False, "error": "invalid target name"},
                            status_code=400)
    if dest.exists():
        return JSONResponse({"ok": False, "error": f"{into} already exists"},
                            status_code=409)
    proj = Project.load(path)
    proj.parent = proj.name
    proj.parent_snapshot = str((body or {}).get("snapshot") or "")
    proj.name = into
    proj.created = _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds")
    proj.save(dest)
    return {"ok": True, "forked": str(dest), "parent": proj.parent}


@router.get("/api/studio/edit/runs")
def runs(limit: int = 20):
    pack = _load_pack()
    path = _ledger(pack)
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


# --------------------------------------------------------------------------
# Arrange - the drag-and-drop storyboard page (/studio/edit/arrange).
#
# Everything below is additive. It browses media folders under the same
# allow-listed roots as /media, extracts cached JPEG thumbnails and cached
# ffprobe durations, and reads tags/captions from analysis JSON when a clip
# has one. Projects are still saved through POST /api/studio/edit/project.
# --------------------------------------------------------------------------

VIDEO_EXTS = (".mp4", ".mov", ".webm", ".mkv", ".m4v")
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)   # no console flash on Windows
_THUMB_SLOTS = threading.BoundedSemaphore(3)              # ffmpeg extractions at once
_PROBE_SLOTS = threading.BoundedSemaphore(4)
_LOCK = threading.Lock()
_PACK_CACHE: dict[str, Any] = {"mtime": None, "pack": None}
_LIST_CACHE: dict[tuple, tuple] = {}
_AUX_CACHE: dict[tuple, tuple] = {}
_META_CACHE: dict[str, tuple] = {}
_PROBE: dict[str, Any] = {"loaded": False, "path": None, "rows": {}, "dirty": False,
                          "saved_at": 0.0}
_LIST_TTL_S = 30.0
_RECURSIVE_DEPTH = 3
_RECURSIVE_MAX = 60000


def _pack_cached() -> dict:
    """The pack, re-read only when the file changes - thumbnails are fetched
    by the hundred and each would otherwise re-parse 18 KB of YAML."""
    try:
        mtime = PACK_PATH.stat().st_mtime
    except OSError:
        mtime = None
    with _LOCK:
        if _PACK_CACHE["pack"] is not None and _PACK_CACHE["mtime"] == mtime:
            return _PACK_CACHE["pack"]
    pack = _load_pack()
    with _LOCK:
        _PACK_CACHE.update(mtime=mtime, pack=pack)
    return pack


def _guarded(path: str, pack: dict) -> Optional[Path]:
    if not path:
        return None
    target = Path(str(path))
    return target if _under(target, _roots(pack)) else None


def _deny(msg: str = "path is outside the allow-listed roots", code: int = 403):
    return JSONResponse({"ok": False, "error": msg}, status_code=code)


def _file_with_ranges(target: Path, request: Request):
    """FileResponse, plus HTTP Range on Starlette builds that predate native
    support (<0.39). A <video> cannot seek to a trim in-point without it."""
    if hasattr(FileResponse, "_handle_single_range") or not request.headers.get("range"):
        return FileResponse(target)
    import mimetypes
    from fastapi.responses import StreamingResponse
    size = target.stat().st_size
    spec = request.headers.get("range", "").strip().lower()
    try:
        unit, _, rng = spec.partition("=")
        first = rng.split(",")[0].strip()
        a, _, b = first.partition("-")
        if unit != "bytes":
            raise ValueError(unit)
        if a == "":
            start, end = max(0, size - int(b)), size - 1
        else:
            start, end = int(a), (int(b) if b else size - 1)
        end = min(end, size - 1)
        if start > end or start >= size:
            raise ValueError(spec)
    except ValueError:
        return Response(status_code=416, headers={"content-range": f"bytes */{size}"})

    def body(lo=start, hi=end, chunk=1 << 18):
        with open(target, "rb") as fh:
            fh.seek(lo)
            left = hi - lo + 1
            while left > 0:
                data = fh.read(min(chunk, left))
                if not data:
                    break
                left -= len(data)
                yield data
    mt = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
    return StreamingResponse(body(), status_code=206, media_type=mt, headers={
        "content-range": f"bytes {start}-{end}/{size}", "accept-ranges": "bytes",
        "content-length": str(end - start + 1)})


def _is_video(name: str) -> bool:
    return name.lower().endswith(VIDEO_EXTS)


def _scan(base: Path, recursive: bool) -> dict:
    dirs: list[dict] = []
    files: list[list] = []
    stack = [(base, "", 0)]
    truncated = False
    while stack:
        folder, rel, depth = stack.pop()
        try:
            entries = list(os.scandir(folder))
        except OSError:
            continue
        subs = []
        for e in entries:
            try:
                if e.is_dir():
                    if depth == 0:
                        dirs.append({"name": e.name, "path": str(base / e.name)})
                    if recursive and depth < _RECURSIVE_DEPTH and \
                            not e.name.startswith(("_", ".")) and \
                            e.name.lower() not in ("thumbs", "analysis"):
                        subs.append(e)
                elif _is_video(e.name):
                    st = e.stat()
                    files.append([rel + e.name, st.st_size, round(st.st_mtime, 1)])
            except OSError:
                continue
        if len(files) > _RECURSIVE_MAX:
            truncated = True
            break
        for e in sorted(subs, key=lambda x: x.name.lower(), reverse=True):
            stack.append((Path(e.path), rel + e.name + os.sep, depth + 1))
    dirs.sort(key=lambda d: d["name"].lower())
    files.sort(key=lambda f: f[0].lower())
    return {"dirs": dirs, "files": files[:_RECURSIVE_MAX], "truncated": truncated}


def _listing(base: Path, recursive: bool, refresh: bool) -> dict:
    key = (str(_raw_abs(base)).lower(), bool(recursive))
    try:
        mtime = base.stat().st_mtime
    except OSError:
        mtime = None
    now = time.time()
    with _LOCK:
        hit = _LIST_CACHE.get(key)
    if hit and not refresh and hit[0] == mtime and (not recursive or now - hit[1] < _LIST_TTL_S):
        return hit[2]
    data = _scan(base, recursive)
    with _LOCK:
        if len(_LIST_CACHE) > 200:
            _LIST_CACHE.clear()
        _LIST_CACHE[key] = (mtime, now, data)
    return data


def _root_entries(pack: dict) -> list[dict]:
    """Picker entries: pack roots plus every allow-listed always-root and its
    immediate subfolders."""
    cfg = pack.get("library") or {}
    st = pack.get("storage") or {}
    named = [("media", r) for r in _EXTRA_ROOTS if Path(r).is_absolute()]
    named += [("library", Path(str(cfg.get("manifest"))).parent if cfg.get("manifest") else None)]
    named += [("extra", r) for r in (cfg.get("extra_roots") or [])]
    named += [("reels", st.get("reels")), ("projects", st.get("projects"))]
    out, seen = [], set()

    def add(kind, p, depth):
        k = str(_raw_abs(p)).lower()
        if k in seen or not p.is_dir():
            return
        seen.add(k)
        out.append({"kind": kind, "path": str(p), "depth": depth})

    for kind, item in named:
        if not item:
            continue
        p = Path(str(item))
        add(kind, p, 0)
        if kind in ("media", "extra") and p.is_dir():
            try:
                subs = sorted((e for e in os.scandir(p) if e.is_dir()
                               and not e.name.startswith((".", "$"))),
                              key=lambda e: e.name.lower())
            except OSError:
                subs = []
            for e in subs:
                add(kind, p / e.name, 1)
    return out


@router.get("/studio/edit/arrange")
def edit_arrange_page():
    if not ARRANGE_PAGE_PATH.is_file():
        return JSONResponse({"ok": False, "error": "editlab_arrange.html missing"},
                            status_code=404)
    return FileResponse(ARRANGE_PAGE_PATH, headers={"Cache-Control": "no-cache"})


@router.get("/api/studio/edit/browse")
def browse(dir: str = "", recursive: int = 0, refresh: int = 0):
    """Video files and subfolders of one folder under the allow-listed roots.
    Without ``dir`` it lists the roots themselves. Files come back as compact
    ``[relative name, bytes, mtime]`` rows - 12k clips stays well under 1 MB."""
    pack = _pack_cached()
    if not dir:
        return {"ok": True, "roots": _root_entries(pack), "sep": os.sep}
    base = _guarded(dir, pack)
    if base is None:
        return _deny()
    if not base.is_dir():
        return _deny("not a folder", 404)
    data = _listing(base, bool(recursive), bool(refresh))
    parent = base.parent
    return {"ok": True, "dir": str(base), "sep": os.sep,
            "parent": str(parent) if parent != base and _under(parent, _roots(pack)) else "",
            "recursive": bool(recursive), "count": len(data["files"]),
            "truncated": data["truncated"], "dirs": data["dirs"], "files": data["files"]}


def _aux_dirs(folder: Path, kind: str) -> list[Path]:
    """Where sidecars for clips in ``folder`` may live: ``folder/kind``,
    ``folder/_kind``, the folder itself (analysis only), and ``kind`` folders
    in sibling directories - recent-23s-plus keeps its analysis in
    ``../movie-30min/analysis``. Cached by the parent folder's mtime."""
    key = (str(_raw_abs(folder)).lower(), kind)
    try:
        mtime = folder.parent.stat().st_mtime
    except OSError:
        mtime = None
    with _LOCK:
        hit = _AUX_CACHE.get(key)
    if hit and hit[0] == mtime and time.time() - hit[1] < 120:
        return hit[2]
    cands = [folder / kind, folder / f"_{kind}"]
    if kind == "analysis":
        cands.append(folder)
    try:
        sibs = sorted((e for e in os.scandir(folder.parent) if e.is_dir()),
                      key=lambda e: e.name.lower())[:80]
    except OSError:
        sibs = []
    for e in sibs:
        cands.append(Path(e.path) / kind)
    out = []
    for c in cands:
        try:
            if c.is_dir() and c not in out:
                out.append(c)
        except OSError:
            continue
    with _LOCK:
        _AUX_CACHE[key] = (mtime, time.time(), out)
    return out


def _prebuilt_thumb(src: Path, roots: list[Path]) -> Optional[Path]:
    for d in _aux_dirs(src.parent, "thumbs"):
        for ext in (".jpg", ".jpeg", ".png", ".webp"):
            p = d / f"{src.stem}{ext}"
            if p.is_file() and _under(p, roots):
                return p
    return None


def _ffmpeg_frame(src: Path, out: Path, t: float, width: int) -> bool:
    tmp = out.with_name(out.stem + f".{threading.get_ident()}.tmp.jpg")
    for at in ([t, 0.0] if t > 0 else [0.0]):
        cmd = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
               "-ss", f"{at:.3f}", "-i", str(src), "-frames:v", "1", "-an",
               "-vf", f"scale={width}:-2", "-q:v", "5", "-y", str(tmp)]
        try:
            subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           timeout=45, creationflags=_NO_WINDOW, check=False)
        except (OSError, subprocess.SubprocessError):
            pass
        if tmp.is_file() and tmp.stat().st_size > 0:
            os.replace(tmp, out)
            return True
    try:
        tmp.unlink()
    except OSError:
        pass
    return False


@router.get("/api/studio/edit/thumb")
def thumb(path: str, t: Optional[float] = None, w: int = 320):
    """One JPEG frame, cached under the work store. Without ``t`` a prebuilt
    sidecar thumbnail (thumbs/<stem>.jpg, _thumbs/<stem>.jpg) is used when one
    exists. At most three ffmpeg extractions run at once."""
    pack = _pack_cached()
    src = _guarded(path, pack)
    if src is None:
        return _deny()
    if not src.is_file():
        return _deny("not found", 404)
    cache_hdr = {"Cache-Control": "private, max-age=86400"}
    if t is None:
        pre = _prebuilt_thumb(src, _roots(pack))
        if pre is not None:
            return FileResponse(pre, headers=cache_hdr)
    width = max(64, min(960, int(w or 320)))
    at = max(0.0, float(t)) if t is not None else 1.0
    st = src.stat()
    key = hashlib.sha1(f"{str(_raw_abs(src)).lower()}|{st.st_size}|{int(st.st_mtime)}|"
                       f"{at:.2f}|{width}".encode("utf-8")).hexdigest()
    out = _store(pack, "work", "_work") / "thumbs" / f"{key[:2]}" / f"{key}.jpg"
    if not out.is_file():
        out.parent.mkdir(parents=True, exist_ok=True)
        if not _THUMB_SLOTS.acquire(timeout=90):
            return JSONResponse({"ok": False, "error": "thumbnailer busy"}, status_code=503)
        try:
            if not out.is_file() and not _ffmpeg_frame(src, out, at, width):
                return JSONResponse({"ok": False, "error": "ffmpeg could not extract a frame"},
                                    status_code=500)
        finally:
            _THUMB_SLOTS.release()
    return FileResponse(out, media_type="image/jpeg", headers=cache_hdr)


def _probe_store(pack: dict) -> dict:
    path = _store(pack, "work", "_work") / "arrange_probe.json"
    with _LOCK:
        if _PROBE["loaded"] and _PROBE["path"] == str(path):
            return _PROBE
    rows = {}
    try:
        rows = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    except (OSError, json.JSONDecodeError):
        rows = {}
    with _LOCK:
        _PROBE.update(loaded=True, path=str(path), rows=rows if isinstance(rows, dict) else {},
                      dirty=False)
    return _PROBE


def _probe_flush(force: bool = False) -> None:
    with _LOCK:
        if not _PROBE["dirty"] or not _PROBE["path"]:
            return
        if not force and time.time() - _PROBE["saved_at"] < 3.0:
            # throttled: make sure the tail of a burst still reaches disk
            if not _PROBE.get("timer"):
                timer = threading.Timer(4.0, _probe_timer_flush)
                timer.daemon = True
                _PROBE["timer"] = timer
                timer.start()
            return
        blob = json.dumps(_PROBE["rows"], separators=(",", ":"))
        _PROBE["dirty"] = False
        _PROBE["saved_at"] = time.time()
        path = Path(_PROBE["path"])
    tmp = path.with_name(path.name + f".{threading.get_ident()}.tmp")
    try:
        tmp.write_text(blob, encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass


def _probe_timer_flush() -> None:
    with _LOCK:
        _PROBE["timer"] = None
    _probe_flush(force=True)


def _ffprobe(src: Path) -> dict:
    cmd = ["ffprobe", "-v", "error", "-select_streams", "v:0",
           "-show_entries", "format=duration:stream=width,height,avg_frame_rate",
           "-of", "json", str(src)]
    with _PROBE_SLOTS:
        try:
            res = subprocess.run(cmd, capture_output=True, timeout=30,
                                 creationflags=_NO_WINDOW, check=False)
            data = json.loads(res.stdout.decode("utf-8", "replace") or "{}")
        except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
            return {"d": None}
    fmt = data.get("format") or {}
    stream = (data.get("streams") or [{}])[0] if data.get("streams") else {}
    try:
        dur = round(float(fmt.get("duration")), 3)
    except (TypeError, ValueError):
        dur = None
    return {"d": dur, "w": stream.get("width"), "h": stream.get("height")}


@router.post("/api/studio/edit/probe")
async def probe(request: Request):
    """Durations for a batch of paths: ``{"paths": [...]}`` -> ``{"info":
    {path: {"d": seconds, "w":, "h":}}}``. Cached on disk by path+size+mtime."""
    body = await request.json()
    paths = [str(p) for p in ((body or {}).get("paths") or [])][:200]
    pack = _pack_cached()
    roots = _roots(pack)

    def work() -> dict:
        store = _probe_store(pack)
        out: dict[str, Any] = {}
        todo: list[tuple[str, Path, str]] = []
        for p in paths:
            src = Path(p)
            if not _under(src, roots):
                out[p] = {"d": None, "error": "outside roots"}
                continue
            try:
                st = src.stat()
            except OSError:
                out[p] = {"d": None, "error": "missing"}
                continue
            key = f"{str(_raw_abs(src)).lower()}|{st.st_size}|{int(st.st_mtime)}"
            hit = store["rows"].get(key)
            if hit:
                out[p] = hit
            else:
                todo.append((p, src, key))
        if todo:
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(max_workers=4) as pool:
                for (p, _src, key), info in zip(todo, pool.map(lambda x: _ffprobe(x[1]), todo)):
                    out[p] = info
                    if info.get("d"):
                        with _LOCK:
                            store["rows"][key] = info
                            store["dirty"] = True
            _probe_flush()
        return out

    from starlette.concurrency import run_in_threadpool
    info = await run_in_threadpool(work)
    return {"ok": True, "info": info}


def _meta_text(data: dict) -> tuple[str, list[str], Optional[float]]:
    """Searchable text from an analysis record: confident tag labels (every
    category's top label, plus any >= 0.2), captions and the transcript."""
    labels: list[str] = []
    tags = data.get("tags") or {}
    if isinstance(tags, dict):
        for _cat, rows in tags.items():
            if not isinstance(rows, list):
                continue
            for i, r in enumerate(rows):
                if not isinstance(r, dict):
                    continue
                if i == 0 or float(r.get("p") or 0) >= 0.2:
                    lab = str(r.get("label") or "").strip()
                    if lab and lab not in labels:
                        labels.append(lab)
    elif isinstance(tags, list):
        labels = [str(x) for x in tags if x]
    caps = data.get("captions") or []
    if isinstance(caps, str):
        caps = [caps]
    caps = list(dict.fromkeys(str(c) for c in caps if c))
    parts = labels + caps
    for k in ("caption", "title", "prompt", "setting", "audio_kind"):
        if isinstance(data.get(k), str) and data.get(k):
            parts.append(data[k])
    tr = str(data.get("transcript") or "")[:300]
    if tr:
        parts.append(tr)
    try:
        dur = float(data.get("duration")) if data.get("duration") else None
    except (TypeError, ValueError):
        dur = None
    return " | ".join(parts)[:1200], labels[:12], dur


def _meta_for(json_path: Path) -> Optional[dict]:
    try:
        st = json_path.stat()
    except OSError:
        return None
    key = str(json_path)
    with _LOCK:
        hit = _META_CACHE.get(key)
    if hit and hit[0] == st.st_mtime:
        return hit[1]
    try:
        data = json.loads(json_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        data = None
    row = None
    if isinstance(data, dict):
        text, labels, dur = _meta_text(data)
        if text or dur:
            row = {"text": text, "tags": labels, "d": dur}
    with _LOCK:
        if len(_META_CACHE) > 60000:
            _META_CACHE.clear()
        _META_CACHE[key] = (st.st_mtime, row)
    return row


@router.get("/api/studio/edit/clipmeta")
def clipmeta(dir: str, recursive: int = 0):
    """Tags/captions for the clips of one folder, from analysis JSON sidecars
    (``<clip>.json``, ``analysis/<stem>.json``, ``_analysis/<stem>.json`` or a
    sibling folder's ``analysis/<stem>.json``). Keyed by the same relative
    names /browse returns. Clips without analysis are simply absent."""
    pack = _pack_cached()
    base = _guarded(dir, pack)
    if base is None:
        return _deny()
    if not base.is_dir():
        return _deny("not a folder", 404)
    data = _listing(base, bool(recursive), False)
    by_folder: dict[str, list[str]] = {}
    for rel, _size, _mt in data["files"]:
        head, _, _name = rel.rpartition(os.sep)
        by_folder.setdefault(head, []).append(rel)
    meta: dict[str, Any] = {}
    for head, rels in by_folder.items():
        folder = base / head if head else base
        avail = []
        for d in _aux_dirs(folder, "analysis"):
            try:
                names = {e.name for e in os.scandir(d) if e.name.lower().endswith(".json")}
            except OSError:
                continue
            if names:
                avail.append((d, names))
        if not avail:
            continue
        for rel in rels:
            name = rel.rpartition(os.sep)[2]
            stem = name.rsplit(".", 1)[0]
            for d, names in avail:
                hit = None
                for cand in (f"{stem}.json", f"{name}.json"):
                    if cand in names:
                        hit = d / cand
                        break
                if hit is not None:
                    row = _meta_for(hit)
                    if row:
                        meta[rel] = row
                        break
    return {"ok": True, "dir": str(base), "count": len(meta), "meta": meta}


@router.post("/api/studio/edit/resolve")
async def resolve_clips(request: Request):
    """Media paths for library clip ids, so the Arrange preview can play
    clips that are referenced by ``clip_id`` rather than ``source``."""
    body = await request.json()
    ids = [str(i) for i in ((body or {}).get("clip_ids") or [])][:5000]
    lib = _library(_load_pack()) if ids else {}
    out = {}
    for cid in ids:
        c = lib.get(cid)
        if c is not None:
            out[cid] = {"path": str(getattr(c, "path", "") or ""),
                        "duration_s": getattr(c, "duration_s", None),
                        "title": str(getattr(c, "label", "") or "")}
    return {"ok": True, "clips": out}
