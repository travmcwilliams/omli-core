"""Studio Voice Lab — review a short for spoken parts, write a script, mux TTS.

Thin surface over omli.voicelab. Catalog roots, silence thresholds, and the
default voice come from packs/voicelab.yaml. TTS model is named only in the
Model Registry (kokoro-82m). Replacing the actor's voice is human-gated:
POST /render refuses without confirm=true.
"""
from __future__ import annotations

import datetime as _dt
import json
from pathlib import Path
from typing import Any, Optional

import yaml
from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, JSONResponse

from omli.models.registry import load_registry
from omli.voicelab.replace import mix_voice, synth_lines
from omli.voicelab.speech import detect_speech, probe_duration
from omli.voicelab.timeline import scan_movie

_REPO = Path(__file__).resolve().parents[2]
PAGE_PATH: Path = _REPO / "warehouse" / "voicelab.html"
PACK_PATH: Path = _REPO / "packs" / "voicelab.yaml"
REGISTRY_PATH: Path = _REPO / "packs" / "model_registry.example.yaml"

router = APIRouter()


def _load_pack() -> dict:
    with open(PACK_PATH, "r", encoding="utf-8") as handle:
        data = yaml.safe_load(handle) or {}
    if not isinstance(data, dict):
        raise ValueError("voicelab pack must be a mapping")
    return data


def _roots(pack: dict) -> list[Path]:
    cat = pack.get("catalog") or {}
    out = pack.get("output") or {}
    raw = [
        cat.get("shorts_root"),
        cat.get("source_root"),
        out.get("script_dir"),
        *(cat.get("extra_roots") or []),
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
    path = Path(str((pack.get("output") or {}).get("ledger") or "var/voicelab/runs.jsonl"))
    if not path.is_absolute():
        path = _REPO / path
    path.parent.mkdir(parents=True, exist_ok=True)
    row = dict(row)
    row.setdefault("ts", _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds"))
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row) + "\n")


def _movies(pack: dict) -> list[dict]:
    cat = pack.get("catalog") or {}
    shorts = Path(str(cat.get("shorts_root") or "")).expanduser()
    manifest = Path(str(cat.get("movies_manifest") or "")).expanduser()
    by_stem: dict[str, dict] = {}
    if manifest.is_file():
        try:
            rows = json.loads(manifest.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            rows = []
        if isinstance(rows, list):
            for row in rows:
                stem = str(row.get("stem") or Path(str(row.get("file") or "")).stem)
                if stem:
                    by_stem[stem] = row
    if shorts.is_dir():
        for mp4 in sorted(shorts.glob("*.mp4")):
            stem = mp4.stem
            row = by_stem.setdefault(stem, {"stem": stem, "file": mp4.name})
            row["path"] = str(mp4)
            row["bytes"] = mp4.stat().st_size
    return list(by_stem.values())


def _movie(pack: dict, stem: str) -> Optional[dict]:
    for row in _movies(pack):
        if row.get("stem") == stem:
            return row
    return None


def _script_path(pack: dict, stem: str) -> Path:
    root = Path(str((pack.get("output") or {}).get("script_dir") or "")).expanduser()
    return root / f"{stem}.script.json"


@router.get("/studio/voice")
def voice_lab_page():
    if not PAGE_PATH.is_file():
        return JSONResponse({"ok": False, "error": "voicelab.html missing"}, status_code=404)
    return FileResponse(PAGE_PATH)


@router.get("/api/studio/voice/config")
def config():
    pack = _load_pack()
    tts = pack.get("tts") or {}
    speech = pack.get("speech") or {}
    model_id = tts.get("model_id")
    entry = None
    try:
        entry = load_registry(REGISTRY_PATH).get(model_id) if model_id else None
    except Exception:  # noqa: BLE001
        entry = None
    return {
        "ok": True,
        "model_id": model_id,
        "model_status": getattr(entry, "status", None),
        "voice": tts.get("voice"),
        "voices": tts.get("voices") or [],
        "speech": {
            "noise_db": speech.get("noise_db", -32),
            "min_speech_s": speech.get("min_speech_s", 0.4),
        },
        "note": (
            "Picture cuts are silent. Scan reads the SOURCE clips' audio, "
            "maps speech onto the cut, and you write the line. Kokoro replaces "
            "the actor. Render is gated: confirm must be true."
        ),
    }


@router.get("/api/studio/voice/catalog")
def catalog():
    pack = _load_pack()
    movies = _movies(pack)
    movies.sort(key=lambda r: (str(r.get("label") or ""), str(r.get("stem") or "")))
    return {"ok": True, "count": len(movies), "movies": movies}


@router.get("/api/studio/voice/media")
def media(p: str = "", stem: str = "", kind: str = "picture"):
    pack = _load_pack()
    roots = _roots(pack)
    path: Optional[Path] = None
    if p:
        path = Path(p).expanduser()
    elif stem:
        movie = _movie(pack, stem)
        if not movie:
            return JSONResponse({"ok": False, "error": "unknown stem"}, status_code=404)
        if kind == "voiced":
            path = _script_path(pack, stem).with_name(f"{stem}.vo.mp4")
        else:
            path = Path(str(movie.get("path") or ""))
    if path is None or not path.is_file():
        return JSONResponse({"ok": False, "error": "file missing"}, status_code=404)
    if not _under(path, roots):
        return JSONResponse({"ok": False, "error": "path not in catalog"}, status_code=403)
    media_type = "video/mp4" if path.suffix.lower() == ".mp4" else "audio/wav"
    return FileResponse(path, media_type=media_type, filename=path.name)


@router.post("/api/studio/voice/scan")
async def scan(request: Request):
    body = await request.json()
    stem = str(body.get("stem") or "")
    pack = _load_pack()
    movie = _movie(pack, stem)
    if not movie:
        return JSONResponse({"ok": False, "error": "unknown stem"}, status_code=404)
    cat = pack.get("catalog") or {}
    speech = pack.get("speech") or {}
    source_root = Path(str(cat.get("source_root") or "")).expanduser()
    clips = list(movie.get("clips") or [])
    if not clips:
        return JSONResponse({
            "ok": True, "stem": stem, "lines": [], "audio_clips": 0,
            "note": "this file has no source clip list — add lines by hand",
        })

    def detect(asset: str) -> dict[str, Any]:
        src = source_root / f"{asset}.mp4"
        return detect_speech(
            src,
            noise_db=float(speech.get("noise_db", -32)),
            min_silence_s=float(speech.get("min_silence_s", 0.3)),
            min_speech_s=float(speech.get("min_speech_s", 0.4)),
        )

    durations = {a: probe_duration(source_root / f"{a}.mp4") for a in clips}
    result = scan_movie(
        clips, durations,
        fade_s=float(speech.get("stitch_fade_s", 0.18)),
        detect=detect,
    )
    note = (
        f"{result['audio_clips']}/{result['source_clips']} source clips had audio; "
        f"{len(result['lines'])} spoken bands. Text is blank until you write it "
        "(no ASR is installed)."
        if result["audio_clips"]
        else "source clips have no usable audio — write the script against the picture"
    )
    _append_ledger(pack, {
        "action": "scan", "stem": stem,
        "bands": len(result["lines"]), "audio_clips": result["audio_clips"],
    })
    return {"ok": True, "stem": stem, "note": note, **result}


@router.get("/api/studio/voice/script")
def get_script(stem: str):
    pack = _load_pack()
    path = _script_path(pack, stem)
    if not path.is_file():
        return {"ok": True, "stem": stem, "exists": False, "script": None}
    try:
        script = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return JSONResponse({"ok": False, "error": "script is not JSON"}, status_code=500)
    return {"ok": True, "stem": stem, "exists": True, "script": script}


@router.post("/api/studio/voice/script")
async def save_script(request: Request):
    body = await request.json()
    stem = str(body.get("stem") or "")
    pack = _load_pack()
    if not _movie(pack, stem):
        return JSONResponse({"ok": False, "error": "unknown stem"}, status_code=404)
    script = {
        "stem": stem,
        "voice": body.get("voice") or (pack.get("tts") or {}).get("voice"),
        "character_id": body.get("character_id") or "",
        "lines": body.get("lines") or [],
        "saved": _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds"),
    }
    path = _script_path(pack, stem)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(script, indent=2), encoding="utf-8")
    _append_ledger(pack, {
        "action": "script", "stem": stem,
        "lines": len(script["lines"]), "voice": script["voice"],
    })
    return {"ok": True, "path": str(path), "script": script}


@router.post("/api/studio/voice/render")
async def render(request: Request):
    body = await request.json()
    if not body.get("confirm"):
        return JSONResponse(
            {"ok": False, "error": "confirm=true is required — voice replacement is human-gated"},
            status_code=400,
        )
    stem = str(body.get("stem") or "")
    pack = _load_pack()
    movie = _movie(pack, stem)
    if not movie:
        return JSONResponse({"ok": False, "error": "unknown stem"}, status_code=404)
    picture = Path(str(movie.get("path") or ""))
    tts = pack.get("tts") or {}
    voice = str(body.get("voice") or tts.get("voice") or "af_heart")
    lines = list(body.get("lines") or [])
    spoken = [ln for ln in lines if str(ln.get("text") or "").strip()]
    if not spoken:
        return JSONResponse({"ok": False, "error": "no lines with text"}, status_code=400)
    try:
        entry = load_registry(REGISTRY_PATH).get(tts.get("model_id"))
        repo_id = entry.endpoint if entry else "hexgrad/Kokoro-82M"
    except Exception:  # noqa: BLE001
        repo_id = "hexgrad/Kokoro-82M"
    out_dir = _script_path(pack, stem).parent / stem
    synth = synth_lines(
        spoken, out_dir,
        voice=voice,
        speed=float(tts.get("speed") or 1.0),
        lang_code=str(tts.get("lang_code") or "a"),
        repo_id=str(repo_id),
    )
    if not synth.get("ok"):
        return JSONResponse({"ok": False, "error": synth.get("error") or "synth failed"}, status_code=500)
    voiced = _script_path(pack, stem).with_name(f"{stem}.vo.mp4")
    mixed = mix_voice(picture, synth.get("items") or [], voiced)
    _append_ledger(pack, {
        "action": "render", "stem": stem, "voice": voice,
        "lines": len(spoken), "ok": bool(mixed.get("ok")),
        "out": mixed.get("file"),
    })
    if not mixed.get("ok"):
        return JSONResponse({"ok": False, "error": mixed.get("error") or "mux failed",
                             "synth": synth}, status_code=500)
    return {"ok": True, "file": mixed["file"], "duration": mixed.get("duration"),
            "synth": {"written": synth.get("written"), "cached": synth.get("cached")}}
