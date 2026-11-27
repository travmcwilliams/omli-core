"""Local GPU/CPU mesh tools via out-of-process runners (Primitive 1).

OMLi's interpreter is CPU-only torch. Heavy recon (TripoSR) runs under the pack's
``local_triposr.venv_python`` (CUDA venv), same pattern as ``omli/imagegen/local.py``
and ``omli/audiogen/local.py``. COLMAP is a local binary path from the pack
(``local_colmap.colmap_exe``) — not a Connection Registry target.
"""
from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Optional

_RESULT_PREFIX = "RESULT:"
_RUNNER_TRIPOSR = Path(__file__).with_name("runner_triposr.py")
_RUNNER_COLMAP = Path(__file__).with_name("runner_colmap.py")


class LocalRunError(RuntimeError):
    """Bridge plumbing failed (missing venv/binary/timeout) — not a soft model fail."""


@dataclass(frozen=True)
class LocalMeshResult:
    ok: bool
    mesh_path: Optional[str]
    gen_s: float
    peak_vram_gb: float
    error: Optional[str]
    meta: Mapping[str, Any]

    def as_row(self) -> dict:
        return {
            "ok": self.ok,
            "mesh_path": self.mesh_path,
            "gen_s": self.gen_s,
            "peak_vram_gb": self.peak_vram_gb,
            "error": self.error,
            "meta": dict(self.meta),
        }


def _parse_result(stdout: str) -> Optional[dict]:
    for line in reversed(stdout.splitlines()):
        line = line.strip()
        if line.startswith(_RESULT_PREFIX):
            try:
                return json.loads(line[len(_RESULT_PREFIX) :].strip())
            except json.JSONDecodeError:
                return None
    return None


def _run_json_child(
    *,
    python_exe: str,
    runner: Path,
    payload: dict,
    timeout_s: float,
    env: Optional[Mapping[str, str]] = None,
) -> LocalMeshResult:
    py = Path(python_exe)
    if not py.is_file():
        raise LocalRunError(
            f"runner interpreter not found: {python_exe} — set venv_python in packs/meshlab.yaml"
        )
    if not runner.is_file():
        raise LocalRunError(f"runner script missing: {runner}")

    import os

    child_env = dict(os.environ)
    if env:
        child_env.update({k: str(v) for k, v in env.items()})
    # Avoid accidental CPU torch if user mixed paths
    child_env.setdefault("PYTHONUNBUFFERED", "1")

    try:
        proc = subprocess.run(
            [str(py), str(runner), json.dumps(payload)],
            capture_output=True,
            text=True,
            timeout=float(timeout_s),
            check=False,
            env=child_env,
        )
    except subprocess.TimeoutExpired as exc:
        raise LocalRunError(f"runner timed out after {timeout_s}s") from exc

    parsed = _parse_result(proc.stdout or "")
    if parsed is None:
        tail = ((proc.stdout or "") + "\n" + (proc.stderr or ""))[-2500:]
        raise LocalRunError(
            f"runner produced no RESULT line (exit={proc.returncode}). tail:\n{tail}"
        )
    return LocalMeshResult(
        ok=bool(parsed.get("ok")),
        mesh_path=parsed.get("mesh_path") or parsed.get("file"),
        gen_s=float(parsed.get("gen_s") or 0.0),
        peak_vram_gb=float(parsed.get("peak_vram_gb") or 0.0),
        error=parsed.get("error"),
        meta={k: v for k, v in parsed.items() if k not in ("ok", "mesh_path", "file", "gen_s", "peak_vram_gb", "error")},
    )


def run_triposr(
    *,
    venv_python: str,
    image_path: str,
    out_dir: str,
    model_id: str = "stabilityai/TripoSR",
    mc_resolution: int = 256,
    foreground_ratio: float = 0.85,
    remove_bg: bool = True,
    device: str = "cuda",
    dtype: str = "float16",
    repo_root: str = "",
    timeout_s: float = 1800.0,
) -> LocalMeshResult:
    """Single-image solid mesh via TripoSR in the CUDA venv."""
    env = {}
    if repo_root:
        # Prepend so tsr imports resolve without a pip package
        env["PYTHONPATH"] = str(repo_root) + (
            (";" + __import__("os").environ["PYTHONPATH"])
            if __import__("os").environ.get("PYTHONPATH")
            else ""
        )
    return _run_json_child(
        python_exe=venv_python,
        runner=_RUNNER_TRIPOSR,
        payload={
            "image_path": image_path,
            "out_dir": out_dir,
            "model_id": model_id,
            "mc_resolution": mc_resolution,
            "foreground_ratio": foreground_ratio,
            "remove_bg": remove_bg,
            "device": device,
            "dtype": dtype,
            "repo_root": repo_root,
        },
        timeout_s=timeout_s,
        env=env or None,
    )


def run_colmap(
    *,
    colmap_exe: str,
    image_dir: str,
    work_dir: str,
    runner_python: Optional[str] = None,
    quality: str = "medium",
    use_gpu: bool = True,
    timeout_s: float = 7200.0,
) -> LocalMeshResult:
    """Multi-image photogrammetry via COLMAP CLI (feature → match → map → dense → mesh).

    ``runner_python`` is the OMLi or any stdlib-capable interpreter that runs
    ``runner_colmap.py`` (subprocess orchestration only — not torch).
    """
    import sys

    py = runner_python or sys.executable
    return _run_json_child(
        python_exe=py,
        runner=_RUNNER_COLMAP,
        payload={
            "colmap_exe": colmap_exe,
            "image_dir": image_dir,
            "work_dir": work_dir,
            "quality": quality,
            "use_gpu": use_gpu,
        },
        timeout_s=timeout_s,
    )
