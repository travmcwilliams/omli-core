"""Routes for the /images page — governed image generation from the browser.

This surface is a THIN front-end over `python -m omli.imagegen`. Every route shells out to
that CLI (`--json`), so the deterministic pre-gate, the spend cap, the append-only ledger,
and the local/hosted dispatch are reused verbatim — the page adds no second copy of any of
that logic, and cannot bypass it. The browser's estimate-then-confirm step is the human
approval for a paid model; the server-side pre-gate enforces the spend cap regardless of
what the UI does.

Generation takes ~20-90 s (a local GPU run) to seconds (a hosted call), so
`/api/images/generate` starts a background job and returns a job id the page polls, rather
than holding an HTTP request open. Single-worker server, so an in-process job table is fine.

File serving is whitelisted by the ledger: a PNG is served only if its absolute path appears
in a recorded ledger row. Provenance IS the access-control list — there is no directory
traversal surface because nothing outside the ledger is reachable.

Kept out of server.py as an APIRouter (backlog/lessons precedent); the auth-gate middleware
covers every route here.
"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any, Optional

import yaml
from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, JSONResponse

from omli.imagegen import ledger
from omli.models.registry import load_registry

_REPO = Path(__file__).resolve().parents[2]
_IMAGES_PAGE = _REPO / "warehouse" / "images.html"
_STUDIO_PAGE = _REPO / "warehouse" / "studio.html"

# Test seams: tests monkeypatch these.
PACK_PATH: Path = _REPO / "packs" / "imagegen.yaml"
REGISTRY_PATH: Path = _REPO / "packs" / "model_registry.example.yaml"
#: Overridable so tests can inject a fake CLI runner instead of spawning a real subprocess.
CLI = [sys.executable, "-m", "omli.imagegen"]

#: The image-capable provider kinds. Text models (local-ollama / openai-compatible) never
#: appear on this page — this is the honest filter, since the registry has no image flag.
_IMAGE_KINDS = ("google-genai", "local-diffusers")

router = APIRouter()

#: job_id -> {"status": running|done|error, "result": dict|None, "error": str|None}
_JOBS: dict[str, dict] = {}
_JOBS_MAX = 200  # cap the table; oldest entries are pruned on insert


def _pack() -> dict:
    with open(PACK_PATH, "r", encoding="utf-8") as handle:
        return yaml.safe_load(handle) or {}


def _ledger_path() -> str:
    return (_pack().get("ledger") or {}).get("path", "var/imagegen/spend.jsonl")


def _price_hint(entry) -> str:
    """A short, honest price label for a model card."""
    p = entry.pricing
    if p is None:
        return "free (local)"
    if p.usd_per_image is not None:
        return f"~${p.usd_per_image:.3f}/image"
    if p.usd_per_1m_output_tokens is not None:
        tokens = (p.tokens_by_resolution or {}).get("1K")
        if tokens:
            return f"~${tokens / 1e6 * p.usd_per_1m_output_tokens:.3f}/image (1K)"
        return f"${p.usd_per_1m_output_tokens:.0f}/1M output tokens"
    return "priced"


@router.get("/images")
def images_page():
    return FileResponse(_IMAGES_PAGE)


@router.get("/studio")
def studio_page():
    """The local studio: on-machine heavy models (SDXL / Flux / SANA), free, no spend.

    Deliberately a separate surface from /images. The business page stays hosted-only; this
    one is the local-model workspace, so the two never share a model list or a purpose.
    """
    return FileResponse(_STUDIO_PAGE)


@router.get("/api/images/models")
def list_models(kind: str = "all"):
    """Image-capable models, filtered by surface.

    kind=hosted -> the business /images page (paid, governed spend).
    kind=local  -> the /studio page (free, on-machine heavy models).
    kind=all    -> both (default; preserves the original single-surface behaviour).
    """
    reg = load_registry(REGISTRY_PATH)
    pack = _pack()
    default_id = pack.get("default_model_id")
    models = []
    for e in reg:
        if e.provider_kind not in _IMAGE_KINDS:
            continue
        local = e.provider_kind == "local-diffusers"
        if kind == "hosted" and local:
            continue
        if kind == "local" and not local:
            continue
        models.append({
            "id": e.model_id,
            "display": e.display_name,
            "kind": "local" if local else "hosted",
            "free": local,
            "price_hint": _price_hint(e),
            "status": e.status,
        })
    # Local models first (free), then hosted; each group by id for stability.
    models.sort(key=lambda m: (not m["free"], m["id"]))
    return {
        "ok": True,
        "models": models,
        "default_model_id": default_id,
        "resolutions": pack.get("allowed_resolutions") or [],
        "default_resolution": pack.get("default_resolution"),
        "max_images_per_run": (pack.get("spend") or {}).get("max_images_per_run"),
    }


def _run_cli(args: list, timeout: float) -> dict:
    """Invoke the imagegen CLI and return its parsed --json object (plus raw text).

    The CLI is the single source of governance; this never re-implements a gate. A non-zero
    exit with no JSON is surfaced as an error dict, not an exception, so the route can report
    it cleanly to the page.
    """
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    proc = subprocess.run(
        [*CLI, *args, "--json"],
        capture_output=True, text=True, timeout=timeout, cwd=str(_REPO),
        # UTF-8, not the Windows cp1252 default: the child prints diffusers/tqdm progress
        # (UTF-8) and its own JSON; a cp1252 decode error here would lose the payload.
        encoding="utf-8", errors="replace",
        env=env,
    )
    payload: Optional[dict] = None
    # The CLI prints human lines then a JSON blob; find the last decodable JSON object.
    text = proc.stdout or ""
    brace = text.rfind("\n{")
    candidate = text[brace + 1:] if brace >= 0 else (text if text.strip().startswith("{") else "")
    if candidate.strip():
        try:
            payload = json.loads(candidate)
        except json.JSONDecodeError:
            payload = None
    return {
        "ok": proc.returncode == 0 and payload is not None,
        "exit": proc.returncode,
        "payload": payload,
        "stdout": text[-4000:],
        "stderr": (proc.stderr or "")[-4000:],
    }


@router.post("/api/images/estimate")
async def estimate(request: Request):
    """Price a request WITHOUT generating (CLI --estimate-only). Spends nothing, sends nothing."""
    body = await request.json()
    model = str(body.get("model", "")).strip()
    prompt = str(body.get("prompt", "")).strip()
    n = int(body.get("n", 1) or 1)
    resolution = str(body.get("resolution", "")).strip()
    if not model or not prompt:
        return JSONResponse({"ok": False, "error": "model and prompt required"}, status_code=400)
    args = ["--model", model, "--prompt", prompt, "--n", str(n), "--estimate-only"]
    if resolution:
        args += ["--resolution", resolution]
    # 1:1 for anything tileable. The vendor defaults to 16:9 and a non-square
    # albedo distorts when tiled onto a square surface.
    aspect = str(body.get("aspect_ratio", "")).strip()
    if aspect:
        args += ["--aspect-ratio", aspect]
    res = await asyncio.to_thread(_run_cli, args, 60.0)
    # estimate-only exits 0 with the estimate row for priced models, or a plain message for
    # local ones; surface whichever we got plus the human stdout for display.
    return {"ok": res["ok"], "estimate": res["payload"], "stdout": res["stdout"],
            "stderr": res["stderr"]}


def _prune_jobs():
    if len(_JOBS) <= _JOBS_MAX:
        return
    for jid in list(_JOBS)[: len(_JOBS) - _JOBS_MAX]:
        _JOBS.pop(jid, None)


async def _run_job(job_id: str, args: list, timeout: float):
    try:
        res = await asyncio.to_thread(_run_cli, args, timeout)
        _JOBS[job_id] = {
            "status": "done" if res["ok"] else "error",
            "result": res["payload"],
            "error": None if res["ok"] else (res["stderr"] or res["stdout"] or "generation failed"),
        }
    except subprocess.TimeoutExpired:
        _JOBS[job_id] = {"status": "error", "result": None,
                         "error": f"generation timed out after {timeout:.0f}s"}
    except Exception as exc:  # noqa: BLE001 - a job must never crash the event loop
        _JOBS[job_id] = {"status": "error", "result": None, "error": str(exc)[:400]}


@router.post("/api/images/generate")
async def generate(request: Request):
    """Start a generation job (CLI --yes) and return its id. The page polls /job/<id>.

    The server-side pre-gate (inside the CLI) still enforces the spend cap: a browser that
    skipped the estimate cannot spend past the pack's per-run limit.
    """
    body = await request.json()
    model = str(body.get("model", "")).strip()
    prompt = str(body.get("prompt", "")).strip()
    n = int(body.get("n", 1) or 1)
    resolution = str(body.get("resolution", "")).strip()
    if not model or not prompt:
        return JSONResponse({"ok": False, "error": "model and prompt required"}, status_code=400)
    args = ["--model", model, "--prompt", prompt, "--n", str(n), "--yes"]
    if resolution:
        args += ["--resolution", resolution]
    seed = body.get("seed")
    if seed is not None:
        args += ["--seed", str(int(seed))]
    # Generous: a cold local model load + a sequential-offload run is minutes.
    timeout = float((_pack().get("local_diffusers") or {}).get("timeout_s", 900)) + 120
    job_id = uuid.uuid4().hex[:16]
    _JOBS[job_id] = {"status": "running", "result": None, "error": None}
    _prune_jobs()
    asyncio.create_task(_run_job(job_id, args, timeout))
    return {"ok": True, "job_id": job_id}


@router.get("/api/images/job/{job_id}")
def job_status(job_id: str):
    job = _JOBS.get(job_id)
    if job is None:
        return JSONResponse({"ok": False, "error": "unknown job"}, status_code=404)
    return {"ok": True, "job_id": job_id, **job}


def _ledger_files() -> list[dict]:
    """Every generated image the ledger recorded, newest first, with its provenance."""
    rows = list(ledger.read(_ledger_path()))
    out: list[dict] = []
    for row in rows:
        actual = row.get("actual") or {}
        for f in row.get("files") or []:
            out.append({
                "path": f,
                "name": Path(f).name,
                "prompt": row.get("prompt", ""),
                "model": row.get("model_id", ""),
                "usd": actual.get("usd"),
                "at": row.get("at", ""),
            })
    out.reverse()  # newest first
    return out


@router.get("/api/images/gallery")
def gallery(limit: int = 60):
    files = _ledger_files()
    return {"ok": True, "images": files[: max(0, limit)]}


@router.get("/api/images/file")
def image_file(p: str = ""):
    """Serve a generated PNG — ONLY if its path appears in a ledger row (provenance = ACL)."""
    if not p:
        return JSONResponse({"ok": False, "error": "p required"}, status_code=400)
    allowed = {f["path"] for f in _ledger_files()}
    if p not in allowed:
        # Not in the ledger -> not ours to serve. No directory is reachable this way.
        return JSONResponse({"ok": False, "error": "not a recorded image"}, status_code=404)
    path = Path(p)
    if not path.exists():
        return JSONResponse({"ok": False, "error": "file missing on disk"}, status_code=404)
    return FileResponse(path, media_type="image/png")
