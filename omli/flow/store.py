"""Persist design-time flows under var/flows/ (append-only file per flow id)."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from omli.flow.models import FlowGraph

_REPO = Path(__file__).resolve().parents[2]
_FLOWS_DIR = _REPO / "var" / "flows"
_SAFE_ID = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")


def _flow_path(flow_id: str) -> Path:
    if not _SAFE_ID.match(flow_id):
        raise ValueError(f"invalid flow id: {flow_id!r}")
    return _FLOWS_DIR / f"{flow_id}.json"


def save_flow(graph: FlowGraph | dict[str, Any]) -> str:
    """Write flow JSON; returns flow id."""
    data = graph.to_dict() if isinstance(graph, FlowGraph) else dict(graph)
    flow_id = str(data.get("id") or "")
    if not flow_id:
        raise ValueError("flow id required")
    _FLOWS_DIR.mkdir(parents=True, exist_ok=True)
    path = _flow_path(flow_id)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return flow_id


def load_flow(flow_id: str) -> FlowGraph:
    path = _flow_path(flow_id)
    if not path.exists():
        raise FileNotFoundError(flow_id)
    data = json.loads(path.read_text(encoding="utf-8"))
    return FlowGraph.from_dict(data)


def list_flows() -> list[dict[str, Any]]:
    if not _FLOWS_DIR.exists():
        return []
    out: list[dict[str, Any]] = []
    for path in sorted(_FLOWS_DIR.glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            out.append({
                "id": data.get("id", path.stem),
                "name": data.get("name", path.stem),
                "version": data.get("version", 1),
                "node_count": len(data.get("nodes", [])),
                "edge_count": len(data.get("edges", [])),
            })
        except Exception:
            continue
    return out