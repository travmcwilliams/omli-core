"""Load the flow node palette from packs/flow_palette.yaml."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

_REPO = Path(__file__).resolve().parents[2]
_DEFAULT = _REPO / "packs" / "flow_palette.yaml"


def load_palette(path: Path | None = None) -> dict[str, Any]:
    """Return palette dict: categories + nodes keyed by type id."""
    p = path or _DEFAULT
    with p.open(encoding="utf-8") as fh:
        raw = yaml.safe_load(fh) or {}
    return {
        "metadata": raw.get("metadata", {}),
        "categories": raw.get("categories", []),
        "nodes": raw.get("nodes", {}),
    }


def node_def(palette: dict[str, Any], node_type: str) -> dict[str, Any]:
    nodes = palette.get("nodes") or {}
    if node_type not in nodes:
        raise KeyError(f"unknown flow node type: {node_type!r}")
    return nodes[node_type]