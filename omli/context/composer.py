"""Context composition — pure, read-only assembly of a project's synced context.

The hub holds a SHARED base (`context/base.md`) plus an optional per-project overlay
(`context/projects/<name>.md`). Composition concatenates base + overlay and derives a
content hash (the "version"). Like git: same content -> same version, so a sync can be a
no-op when nothing changed. No project names live here — the name is passed in; the
registry (packs/projects.yaml) is the only place names map to paths.
"""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from pathlib import Path
from typing import List, Tuple

HUB_ENV = "AIMLI_HUB"


def hub_root() -> Path:
    """Resolve the OMLi hub root: $AIMLI_HUB if set, else this repo's root.

    The tool carries the hub location (this file lives at <hub>/omli/context/composer.py),
    so a project never has to hardcode where OMLi is.
    """
    env = os.environ.get(HUB_ENV)
    if env:
        return Path(env).expanduser().resolve()
    return Path(__file__).resolve().parents[2]


def context_dir(hub: Path | None = None) -> Path:
    return (hub or hub_root()) / "context"


def registry_path(hub: Path | None = None) -> Path:
    return (hub or hub_root()) / "packs" / "projects.yaml"


@dataclass(frozen=True)
class ComposedContext:
    """The assembled context for one project plus its content version."""

    project: str
    payload: str            # base + overlay, the body written to .aimli/context.md
    version: str            # short sha256 of payload — stable across identical content
    parts: Tuple[str, ...]  # which source files contributed (for reporting)


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8").rstrip() + "\n" if path.exists() else ""


def compose(project: str, ctx_dir: Path | None = None,
            project_dir: Path | str | None = None) -> ComposedContext:
    """Assemble base + per-project overlay into one versioned context body."""
    cdir = ctx_dir or context_dir()
    base = cdir / "base.md"
    overlay = cdir / "projects" / f"{project}.md"

    parts: List[str] = []
    sections: List[str] = []
    if base.exists():
        parts.append("base.md")
        sections.append(_read(base))
    if overlay.exists():
        parts.append(f"projects/{project}.md")
        sections.append(_read(overlay))
    if project_dir:
        try:
            from omli.notes.receipts import announce_line
            line = announce_line(project_dir)
        except Exception:
            line = ""
        if line:
            parts.append("note-drops")
            sections.append(line + "\n")

    payload = "\n".join(sections)
    version = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:12]
    return ComposedContext(project=project, payload=payload, version=version,
                           parts=tuple(parts))
