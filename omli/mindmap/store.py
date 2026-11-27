"""Persist mind maps under var/mindmaps/ (one JSON file per map id)."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from omli.mindmap.models import MindMap

_REPO = Path(__file__).resolve().parents[2]
_MAPS_DIR = _REPO / "var" / "mindmaps"
_SAFE_ID = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")


def _map_path(map_id: str) -> Path:
    if not _SAFE_ID.match(map_id):
        raise ValueError(f"invalid map id: {map_id!r}")
    return _MAPS_DIR / f"{map_id}.json"


def save_map(graph: MindMap | dict[str, Any]) -> str:
    """Write map JSON; returns map id."""
    data = graph.to_dict() if isinstance(graph, MindMap) else dict(graph)
    map_id = str(data.get("id") or "")
    if not map_id:
        raise ValueError("map id required")
    # validate id before writing
    path = _map_path(map_id)
    _MAPS_DIR.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return map_id


def load_map(map_id: str) -> MindMap:
    path = _map_path(map_id)
    if not path.exists():
        raise FileNotFoundError(map_id)
    data = json.loads(path.read_text(encoding="utf-8"))
    return MindMap.from_dict(data)


def list_maps(
    *,
    q: str = "",
    tag: str = "",
    project: str = "",
) -> list[dict[str, Any]]:
    """Library index. Optional filters are deterministic substring / exact matches.

    ``q`` matches id, name, project, or any node tag (case-insensitive).
    ``tag`` is an exact case-insensitive tag match on a node.
    ``project`` is an exact project-id match.
    """
    if not _MAPS_DIR.exists():
        return []
    q_norm = (q or "").strip().lower()
    tag_norm = (tag or "").strip().lower()
    project_norm = (project or "").strip()
    out: list[dict[str, Any]] = []
    for path in sorted(_MAPS_DIR.glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            tags: list[str] = []
            seen: set[str] = set()
            for node in data.get("nodes") or []:
                if not isinstance(node, dict):
                    continue
                for item in node.get("tags") or []:
                    t = str(item).strip()
                    key = t.lower()
                    if not t or key in seen:
                        continue
                    seen.add(key)
                    tags.append(t)
                    if len(tags) >= 12:
                        break
                if len(tags) >= 12:
                    break
            rec = {
                "id": data.get("id", path.stem),
                "name": data.get("name", path.stem),
                "version": data.get("version", 1),
                "project": data.get("project", ""),
                "node_count": len(data.get("nodes", [])),
                "edge_count": len(data.get("edges", [])),
                "tags": tags,
            }
            if project_norm and rec["project"] != project_norm:
                continue
            if tag_norm and not any(t.lower() == tag_norm for t in tags):
                continue
            if q_norm:
                blob = " ".join(
                    [str(rec["id"]), str(rec["name"]), str(rec["project"]), *tags]
                ).lower()
                if q_norm not in blob:
                    continue
            out.append(rec)
        except Exception:
            continue
    return out
