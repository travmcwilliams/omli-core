"""Project registry loader — read + validate the project list from YAML.

Mirrors `omli/packs/loader.py`: the only path from on-disk config to in-memory
value objects, with no writer. The list of projects is DATA (Primitive 1) — this
module knows the *shape* of an entry but none of the actual project names.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Tuple

import yaml

_REQUIRED_KEYS = ("name", "version", "projects")


@dataclass(frozen=True)
class ProjectEntry:
    """One project to (maybe) ingest. Immutable; carries no behavior."""

    name: str
    path: str
    skip: bool = False
    reason: str = ""
    #: How loud this project is (``packs/notify_levels.yaml`` names the levels; this field
    #: only SELECTS one). Additive and optional: empty means "no choice made", which
    #: :mod:`omli.notify` resolves to the ladder's default rather than to silence.
    #:
    #: Deliberately kept as the raw string and NOT validated against the ladder here. The
    #: level vocabulary is pack data and this loader must not grow an opinion about it
    #: (Primitive 1); more importantly, an unrecognized level has to FAIL CLOSED to silence,
    #: and raising here would instead take the whole registry down — so one project's typo
    #: would stop every project's ingest. omli.notify owns that rule, in one place.
    notify: str = ""
    #: Warehouse-floor identity mark. A path the viz server can serve (typically
    #: ``/assets/icons/<name>.png`` or ``.svg``), or empty when the floor should fall
    #: back to its client-side default. Optional and additive — absence is not an error.
    icon: str = ""

    def __post_init__(self) -> None:
        if not self.name:
            raise ValueError("project entry requires a name")
        if not self.path:
            raise ValueError(f"project entry {self.name!r} requires a path")


@dataclass(frozen=True)
class ProjectRegistry:
    """The validated project list plus its config identity (name + version)."""

    name: str
    version: str
    entries: Tuple[ProjectEntry, ...] = field(default_factory=tuple)

    @property
    def active(self) -> Tuple[ProjectEntry, ...]:
        return tuple(e for e in self.entries if not e.skip)

    @property
    def skipped(self) -> Tuple[ProjectEntry, ...]:
        return tuple(e for e in self.entries if e.skip)


def load_project_registry(path: str | Path) -> ProjectRegistry:
    """Load and validate a project-registry YAML into an immutable registry."""
    data: Any = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"project registry {path} must contain a mapping at top level")

    missing = [k for k in _REQUIRED_KEYS if k not in data]
    if missing:
        raise ValueError(
            f"project registry {path} missing required keys: {', '.join(missing)}"
        )

    raw_projects = data.get("projects") or ()
    if not isinstance(raw_projects, list):
        raise ValueError(f"project registry {path}: 'projects' must be a list")

    entries = []
    seen_paths: set[str] = set()
    for item in raw_projects:
        if not isinstance(item, dict):
            raise ValueError(f"project registry {path}: each project must be a mapping")
        entry = ProjectEntry(
            name=str(item["name"]),
            path=str(item["path"]),
            skip=bool(item.get("skip", False)),
            reason=str(item.get("reason", "")),
            notify=str(item.get("notify", "") or ""),
            icon=str(item.get("icon", "") or ""),
        )
        key = entry.path.replace("\\", "/").rstrip("/").lower()
        if key in seen_paths:
            raise ValueError(f"project registry {path}: duplicate path {entry.path!r}")
        seen_paths.add(key)
        entries.append(entry)

    return ProjectRegistry(
        name=str(data["name"]),
        version=str(data["version"]),
        entries=tuple(entries),
    )
