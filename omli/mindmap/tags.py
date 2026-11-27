"""Tag vocabulary for node autocomplete — the known contexts and applications.

Typed tags link a node to OMLi's own data (Primitive 1: the names live in config, not
code). `context:<project>` draws from the roadmap packs under context/projects/; `app:
<target>` draws from the bridge targets in packs/bridge_targets.yaml. Free-form tags are
still allowed by the model (omli.mindmap.models.clean_tags); this only powers suggestions.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

_REPO = Path(__file__).resolve().parents[2]


def _context_projects(root: Path) -> list[str]:
    proj_dir = root / "context" / "projects"
    if not proj_dir.exists():
        return []
    # Files look like "<id>.roadmap.yaml" (and a few "<id>.md"); the project id is the
    # first dotted segment of the stem.
    ids = {p.name.split(".")[0] for p in proj_dir.glob("*") if p.is_file()}
    return sorted(i for i in ids if i)


def _bridge_apps(root: Path) -> list[str]:
    pack = root / "packs" / "bridge_targets.yaml"
    if not pack.exists():
        return []
    try:
        data: Any = yaml.safe_load(pack.read_text(encoding="utf-8")) or {}
    except Exception:
        return []
    targets = data.get("targets") if isinstance(data, dict) else None
    return sorted(targets.keys()) if isinstance(targets, dict) else []


def tag_vocabulary(root: Path | str | None = None) -> dict[str, list[str]]:
    """Suggestable tags grouped by kind: context projects and bridge applications.

    Shape: {"context": ["context:project-a", ...], "app": ["app:my-app", ...]}.
    """
    base = Path(root) if root is not None else _REPO
    return {
        "context": [f"context:{p}" for p in _context_projects(base)],
        "app": [f"app:{a}" for a in _bridge_apps(base)],
    }
