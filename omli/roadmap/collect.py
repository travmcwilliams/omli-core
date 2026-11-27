"""Enumerate the projects the hub maintains roadmaps for — straight from the registry.

The registry (`packs/projects.yaml`) is the ONE place names map to paths (Primitive 1), and
roadmap files are keyed by the *registry name* (`context/projects/<name>.roadmap.yaml`). So
roadmap maintenance enumerates from the registry directly — not from folder-derived ids —
which keeps the lookup name aligned with the roadmap filename even when a project's folder
differs from its hub identity (e.g. a project renamed at the hub whose directory is unchanged).
"""

from __future__ import annotations

from pathlib import Path
from typing import Optional

from omli.context.composer import hub_root, registry_path
from omli.ingest.registry import load_project_registry


def registered_projects(hub: Optional[Path] = None, *,
                        include_hub: bool = True) -> list[dict]:
    """Active registered projects as {id, path}, plus OMLi itself (it has a roadmap too).

    `id` is the registry name (matches the roadmap filename). Skipped registry entries are
    excluded. Never raises: a missing/unreadable registry yields just the hub entry.
    """
    hub = hub or hub_root()
    out: list[dict] = []
    if include_hub:
        out.append({"id": "omli", "path": str(hub)})
    try:
        reg = load_project_registry(registry_path(hub))
    except Exception:  # noqa: BLE001 - enumeration must never break the wake
        return out
    for e in reg.active:
        if e.name == "omli":
            continue  # already added as the hub
        out.append({"id": e.name, "path": e.path})
    return out


def project_dir(project: str, hub: Optional[Path] = None) -> Optional[str]:
    """The registered path for a project id, or None if it isn't in the registry."""
    for p in registered_projects(hub):
        if p["id"] == project:
            return p["path"]
    return None
