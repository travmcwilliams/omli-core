"""Generic external-tool runner — runs a subprocess described by a target config.

Domain-free (Primitive 1): every target-specific detail (cwd, argv, where the result
lands) comes from the target config loaded out of packs/bridge_targets.yaml. This module
just formats the command, runs it, and reads the declared result file back.
"""

from __future__ import annotations

import csv
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Mapping, Optional


def _to_local_path(data_ref: str) -> Path:
    ref = str(data_ref)
    if ref.startswith("file:///"):
        ref = ref[len("file:///"):]
    elif ref.startswith("file://"):
        ref = ref[len("file://"):]
    return Path(ref)


# Windows CreateProcess caps the whole command line at 32,767 chars; POSIX execve caps a
# single argument at ~128 KiB (MAX_ARG_STRLEN). Take the tighter of the two as one portable
# budget with headroom, so a request that runs on Linux does not surprise-fail on Windows.
_ARGV_MAX_CHARS = 30_000


def _argv_overflow(argv: list[str]) -> Optional[str]:
    """A named reason if `argv` would exceed the OS command-line limit, else None."""
    total = sum(len(a) + 1 for a in argv)
    if total <= _ARGV_MAX_CHARS:
        return None
    longest = max(argv, key=len)
    return (f"command line too long: {total} chars exceeds the {_ARGV_MAX_CHARS} limit "
            f"(longest argument is {len(longest)} chars) — pass bulk text as a file via "
            f"data_ref/{{data}} instead of an argv token")


def _read_csv_top(path: Path) -> Optional[dict]:
    try:
        with path.open(encoding="utf-8") as fh:
            rows = list(csv.reader(fh))
        if len(rows) < 2:
            return None
        return {h: v for h, v in zip(rows[0], rows[1])}
    except Exception:
        return None


def run_tool(
    name: str,
    cfg: Mapping[str, Any],
    *,
    data_ref: str,
    target: str,
    task: str,
    description: str = "",
    overrides: Optional[Mapping[str, Any]] = None,
    python_exe: Optional[str] = None,
    timeout_s: int = 1800,
) -> dict:
    """Invoke an external tool per `cfg` and return a normalized result dict.

    `task` is the request's one-line intent; `description` is its free-text body — the
    context a target needs when the intent alone underdetermines the work (e.g. a
    decision engine that must orient over a document, not just its title). Targets that
    declare no {description} token in argv simply ignore it.
    """
    overrides = dict(overrides or {})
    # Interpreter resolution: explicit argument > the target's own pin in the pack
    # (a tool may need its own env, e.g. a tool's own ML deps) > the caller's interpreter.
    python_exe = python_exe or cfg.get("python") or sys.executable
    # A "stdout" target (e.g. a prompt server) consumes no input file and returns its
    # whole stdout as the result; a "file" target reads a declared result file back.
    result_medium = str(cfg.get("result_medium", "file"))
    is_stdout = result_medium == "stdout"
    data_path = _to_local_path(data_ref) if data_ref else None

    params = dict(cfg.get("defaults") or {})
    params.update({k: v for k, v in overrides.items() if v is not None})
    ctx = {
        "python": python_exe,
        "data": str(data_path) if data_path else "",
        "name": params.get("name", "OMLi bridge request"),
        "task": task,
        "description": description,
        "target": target,
        "from_stage": params.get("from_stage", ""),
        "through": params.get("through", ""),
        "split_strategy": params.get("split_strategy", ""),
        "time_column": params.get("time_column", ""),
    }
    cwd = str(cfg["cwd"])
    argv = [str(part).format(**ctx) for part in cfg["argv"]]

    result: dict[str, Any] = {
        "tool": name, "cmd": " ".join(argv), "cwd": cwd,
        "target": target, "task": task,
        "data_ref": str(data_path) if data_path else (str(data_ref) if data_ref else None),
    }
    # An argv token carrying free text (e.g. {description}) can exceed the OS command-line
    # limit, where the failure surfaces as an opaque OSError from CreateProcess. Check it
    # here so the caller gets a named reason and the request fails as a normal error
    # artifact. Anything larger belongs in a file behind {data}, not in argv.
    too_long = _argv_overflow(argv)
    if too_long is not None:
        result.update(status="error", error=too_long)
        return result
    # Targets that consume an input file must have one; stdout/fetch targets need none.
    if not is_stdout and (data_path is None or not data_path.exists()):
        result.update(status="error", error=f"data file not found: {data_path}")
        return result

    try:
        proc = subprocess.run(argv, cwd=cwd, capture_output=True, text=True, timeout=timeout_s)
    except subprocess.TimeoutExpired:
        result.update(status="error", error=f"tool timed out after {timeout_s}s")
        return result
    except FileNotFoundError as exc:
        result.update(status="error", error=f"cannot launch tool: {exc}")
        return result

    out, err = proc.stdout or "", proc.stderr or ""
    result["returncode"] = proc.returncode

    # stdout-medium target: the tool's stdout IS the result (e.g. a served prompt).
    # Capture it in full — never truncated — and skip the result-file logic below.
    if is_stdout:
        result["content_type"] = str(cfg.get("result_content_type", "text/plain"))
        result["output"] = out
        result["output_len"] = len(out)
        if proc.returncode != 0:
            result["status"] = "error"
            result["error"] = (err.strip() or out.strip())[-800:]
        elif out.strip() == "":
            result["status"] = "partial"
            result["error"] = "tool produced empty stdout"
        else:
            result["status"] = "success"
        result["stdout_tail"] = out.strip()[-1500:]
        return result

    project_id = None
    if cfg.get("project_id_pattern"):
        m = re.search(cfg["project_id_pattern"], out)
        project_id = m.group(1) if m else None
    result["project_id"] = project_id

    if cfg.get("completed_pattern"):
        m = re.search(cfg["completed_pattern"], out)
        raw = m.group(1).strip() if m else ""
        result["completed_stages"] = (
            [] if raw in ("", "(none)") else [s.strip() for s in raw.split(",") if s.strip()]
        )

    metrics = None
    if cfg.get("result_path") and project_id is not None:
        f = Path(cwd) / cfg["result_path"].format(project_id=project_id)
        if f.exists():
            try:
                metrics = json.loads(f.read_text(encoding="utf-8"))
            except Exception:
                pass
    result["metrics"] = metrics

    if cfg.get("leaderboard_path") and project_id is not None:
        f = Path(cwd) / cfg["leaderboard_path"].format(project_id=project_id)
        if f.exists():
            result["leaderboard_top"] = _read_csv_top(f)

    if proc.returncode != 0:
        result["status"] = "error"
        result["error"] = (err.strip() or out.strip())[-800:]
    elif metrics is None:
        result["status"] = "partial"
    else:
        result["status"] = "success"

    result["stdout_tail"] = out.strip()[-1500:]
    return result
