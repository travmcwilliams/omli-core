"""Program registry — named runs of sprints inside a plan-of-record roadmap.

A *program* is a set of related sprints in ``context/projects/<project>.roadmap.yaml``
identified by sprint-name prefix (``SENTLI ``, ``TTMC ``, ``Loop ``…). This module is the
only place that resolves a program id to its prefixes, and it reads them from
``packs/programs.yaml`` — program names are domain data (Primitive 1), so they live in a
pack and never in viz or CLI code.

Status is NOT stored here. ``tree()`` reads the roadmap file fresh on every call, so the
roadmap stays the single source of truth for "is this done?" (Primitive 3) — no cache, no
second state store.

Validated loudly in Python, in the spirit of the model and connection registries: a
malformed registry raises rather than silently yielding an empty program.

    load_registry()                  -> Registry           (validated)
    tree("sentli")                   -> dict               (sprints + live rollup)
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

import yaml

_REPO = Path(__file__).resolve().parents[2]

# Test seams: both are module attributes so tests can monkeypatch them.
REGISTRY_PATH = _REPO / "packs" / "programs.yaml"
ROADMAP_PATH = _REPO / "context" / "projects" / "omli.roadmap.yaml"


@dataclass(frozen=True)
class Program:
    id: str
    title: str
    sprint_prefixes: tuple[str, ...]
    doc: str = ""


@dataclass(frozen=True)
class Registry:
    registry_version: int
    default_program: str
    programs: tuple[Program, ...]

    def get(self, program_id: str) -> Optional[Program]:
        for p in self.programs:
            if p.id == program_id:
                return p
        return None

    def ids(self) -> tuple[str, ...]:
        return tuple(p.id for p in self.programs)


def _require_str(value: Any, field: str, where: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"programs registry: {where}.{field} must be a non-empty string")
    return value.strip()


def parse_registry(mapping: Any) -> Registry:
    """Validate an already-parsed registry mapping. Raises ValueError, loudly."""
    if not isinstance(mapping, dict):
        raise ValueError("programs registry: top level must be a mapping")

    version = mapping.get("registry_version")
    if not isinstance(version, int):
        raise ValueError("programs registry: registry_version must be an int")

    raw = mapping.get("programs")
    if not isinstance(raw, list) or not raw:
        raise ValueError("programs registry: 'programs' must be a non-empty list")

    programs: list[Program] = []
    seen: set[str] = set()
    for i, entry in enumerate(raw):
        where = f"programs[{i}]"
        if not isinstance(entry, dict):
            raise ValueError(f"programs registry: {where} must be a mapping")
        pid = _require_str(entry.get("id"), "id", where)
        if pid in seen:
            raise ValueError(f"programs registry: duplicate program id {pid!r}")
        seen.add(pid)
        title = _require_str(entry.get("title"), "title", where)

        prefixes = entry.get("sprint_prefixes")
        if not isinstance(prefixes, list) or not prefixes:
            raise ValueError(
                f"programs registry: {where}.sprint_prefixes must be a non-empty list")
        # NOT stripped: trailing space is semantic here. "Loop " must not match "Loops",
        # so normalizing whitespace away would silently merge two distinct programs.
        for p in prefixes:
            if not isinstance(p, str) or not p.strip():
                raise ValueError(
                    f"programs registry: {where}.sprint_prefixes[] entries must be "
                    "non-empty strings")
        clean = tuple(prefixes)

        doc = entry.get("doc") or ""
        if not isinstance(doc, str):
            raise ValueError(f"programs registry: {where}.doc must be a string")
        programs.append(Program(id=pid, title=title, sprint_prefixes=clean, doc=doc))

    default = _require_str(mapping.get("default_program"), "default_program", "registry")
    if default not in seen:
        raise ValueError(
            f"programs registry: default_program {default!r} names no program "
            f"(have: {', '.join(sorted(seen))})")

    return Registry(registry_version=version, default_program=default,
                    programs=tuple(programs))


def load_registry(path: str | Path | None = None) -> Registry:
    """Load + validate the program registry from disk."""
    p = Path(path) if path is not None else REGISTRY_PATH
    return parse_registry(yaml.safe_load(p.read_text(encoding="utf-8")))


def tree(program_id: str, *, roadmap_path: str | Path | None = None,
         registry_path: str | Path | None = None) -> dict[str, Any]:
    """The program's sprints/requirements + rollup, read fresh from the roadmap YAML.

    Raises KeyError if ``program_id`` names no program in the registry.
    """
    registry = load_registry(registry_path)
    program = registry.get(program_id)
    if program is None:
        raise KeyError(
            f"unknown program {program_id!r} (have: {', '.join(registry.ids())})")

    rm = Path(roadmap_path) if roadmap_path is not None else ROADMAP_PATH
    data = yaml.safe_load(rm.read_text(encoding="utf-8")) or {}
    sprints = [s for s in data.get("sprints", [])
               if str(s.get("name", "")).startswith(program.sprint_prefixes)]
    done = sum(1 for s in sprints for r in s.get("requirements", [])
               if r.get("status") == "done")
    total = sum(len(s.get("requirements", [])) for s in sprints)
    return {
        "id": program.id,
        "title": program.title,
        "doc": program.doc,
        "project": data.get("project", ""),
        "sprints": [{
            "name": s.get("name", ""),
            "status": s.get("status", "todo"),
            "goal": s.get("goal", ""),
            "requirements": [{"title": r.get("title", ""),
                              "status": r.get("status", "todo")}
                             for r in s.get("requirements", [])],
        } for s in sprints],
        "done": done, "total": total,
        "pct": (100 * done // total) if total else 0,
    }
