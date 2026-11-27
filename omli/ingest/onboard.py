"""Onboard a NEW, previously-unregistered project: register it, then ingest it.

The batch CLI (``python -m omli.ingest``) is default-deny — it only ingests projects
already listed in ``packs/projects.yaml``. This module adds the missing first step for
automated onboarding: append a brand-new project as an ACTIVE registry entry, then produce
its ``CanonicalInput`` root through the same ``Ingestor`` every other path uses.

Primitive notes:
- The registry is DATA (Primitive 1). Appending an entry adds a project *name* to config,
  never to code — ``omli/ingest`` still contains zero concrete project strings.
- Ingestion is append-only + provenance-stamped (Primitives 3/4): it writes one
  ``CanonicalInput`` via ``Ingestor``, never mutating anything.
- No model is called, so there is no gate sandwich — CanonicalInput production is pure
  deterministic normalization (gates wrap LLM judgment only).

The registry-append logic is intentionally kept here (not imported from ``omli.genesis``)
so the ingest layer stays free of the mind-map/genesis dependency graph. ``omli.genesis``
carries its own richer copy (topology, seeding) for the web onboarding flow; this is the
minimal register-then-ingest for the CLI.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

import yaml

from omli.artifacts import ArtifactStore
from omli.artifacts.schema import Artifact
from omli.ingest.ingestor import Ingestor
from omli.ingest.registry import ProjectEntry

_RECORDED_MARKER = "# --- recorded, not ingested"
_SAFE_NAME = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")

_DEFAULT_REGISTRY = "packs/projects.yaml"
_DEFAULT_STORE = "var/artifacts.jsonl"


class OnboardError(ValueError):
    """A project could not be onboarded (bad name/path, or a duplicate)."""


@dataclass(frozen=True)
class OnboardResult:
    """Outcome of onboarding one project."""

    name: str
    path: str
    registered: bool           # a new registry entry was appended
    artifact: Optional[Artifact]  # the CanonicalInput root, or None if already ingested


def _norm(p: Any) -> str:
    """Normalize a path for duplicate comparison (matches the registry loader)."""
    return str(p).replace("\\", "/").rstrip("/").lower()


def _duplicate_of(name: str, path: str, registry_path: Path) -> Optional[str]:
    """Return a human reason if the name/path already collides with an entry, else None."""
    if not registry_path.exists():
        return None
    data = yaml.safe_load(registry_path.read_text(encoding="utf-8")) or {}
    for item in (data.get("projects") or []):
        if not isinstance(item, dict):
            continue
        if str(item.get("name")) == name:
            return f"name {name!r} is already registered"
        if _norm(item.get("path", "")) == _norm(path):
            return f"path {path!r} is already registered (as {item.get('name')!r})"
    return None


def register_project(name: str, path: str, *, registry_path: str | Path = _DEFAULT_REGISTRY) -> bool:
    """Append a new ACTIVE project entry to the registry, preserving comments/layout.

    Fails loud (``OnboardError``) on an invalid name or a duplicate name/path — the same
    default-deny stance the loader takes. Inserts the entry before the "recorded, not
    ingested" section so active entries stay grouped; falls back to appending at the end.
    ``newline=""`` keeps existing line endings intact (no LF<->CRLF rewrite).
    """
    reg = Path(registry_path)
    if not _SAFE_NAME.match(name):
        raise OnboardError(
            f"invalid project name {name!r}: use lowercase [a-z0-9._-], starting alphanumeric"
        )
    path = path.strip()
    if not path:
        raise OnboardError(f"project {name!r} requires a non-empty path")
    if not reg.exists():
        raise OnboardError(f"registry {reg} does not exist")

    reason = _duplicate_of(name, path, reg)
    if reason:
        raise OnboardError(reason)

    block = f"  - name: {name}\n    path: \"{Path(path).as_posix()}\"\n"
    text = reg.read_text(encoding="utf-8")
    lines = text.splitlines(keepends=True)
    for i, ln in enumerate(lines):
        if _RECORDED_MARKER in ln:
            lines.insert(i, block + "\n")
            reg.write_text("".join(lines), encoding="utf-8", newline="")
            return True
    reg.write_text(text.rstrip("\n") + "\n" + block, encoding="utf-8", newline="")
    return True


def onboard_project(
    name: str,
    path: str,
    *,
    registry_path: str | Path = _DEFAULT_REGISTRY,
    store_path: str | Path = _DEFAULT_STORE,
) -> OnboardResult:
    """Register a new project, then ingest it into the durable store.

    Returns the appended entry's ``CanonicalInput`` (or ``None`` if the source ref was
    already present — the ingest step is idempotent). Registration happens first so the
    project is discoverable even if the target path is missing at ingest time.
    """
    registered = register_project(name, path, registry_path=registry_path)
    store = ArtifactStore.from_log(store_path)  # rehydrate for source-ref dedup
    ingestor = Ingestor(store)
    artifact = ingestor.ingest_entry(ProjectEntry(name=name, path=path))
    return OnboardResult(name=name, path=path, registered=registered, artifact=artifact)
