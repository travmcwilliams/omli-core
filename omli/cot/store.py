"""Persist chain-of-thought traces under var/cot/ (one JSON file per trace id).

This is the fast read path for the page (list / load / replay). The durable, auditable
copy is the artifact chain written by omli.cot.artifacts.record_trace — this file is the
convenience index, the way omli.mindmap.store is the scratch copy beside the checkpoint.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from omli.cot.models import ThoughtTrace

_REPO = Path(__file__).resolve().parents[2]
_TRACES_DIR = _REPO / "var" / "cot"
_SAFE_ID = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")


def _trace_path(trace_id: str) -> Path:
    if not _SAFE_ID.match(trace_id):
        raise ValueError(f"invalid trace id: {trace_id!r}")
    return _TRACES_DIR / f"{trace_id}.json"


def save_trace(trace: ThoughtTrace) -> str:
    """Write trace JSON; returns the trace id."""
    if not trace.id:
        raise ValueError("trace id required")
    path = _trace_path(trace.id)
    _TRACES_DIR.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(trace.to_dict(), indent=2), encoding="utf-8")
    return trace.id


def load_trace(trace_id: str) -> ThoughtTrace:
    path = _trace_path(trace_id)
    if not path.exists():
        raise FileNotFoundError(trace_id)
    return ThoughtTrace.from_dict(json.loads(path.read_text(encoding="utf-8")))


def list_traces() -> list[dict[str, Any]]:
    if not _TRACES_DIR.exists():
        return []
    out: list[dict[str, Any]] = []
    for path in sorted(_TRACES_DIR.glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            out.append({
                "id": data.get("id", path.stem),
                "question": data.get("question", ""),
                "source": data.get("source", ""),
                "model": data.get("model", ""),
                "node_count": len(data.get("nodes", [])),
                "created_at": data.get("created_at", ""),
            })
        except Exception:
            continue
    # newest first by created_at (ISO sorts lexically), falling back to filename order
    out.sort(key=lambda r: str(r.get("created_at", "")), reverse=True)
    return out
