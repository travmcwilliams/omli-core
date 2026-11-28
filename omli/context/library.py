"""Context library — list and open any hub-composed context document from the floor.

A "hub-composed context document" is what a project actually receives: the shared
``context/base.md`` concatenated with that project's overlay ``context/projects/<name>.md``
(see ``composer.compose``). This module is the read side of the floor's Context Library: it
enumerates the composable documents and opens one full-text.

Pure and read-only (Primitives 3/5 in spirit): it never writes, never calls a model, and
holds no state — every answer is derived on demand from the files under ``context/``. It is
Layer B tooling over hub context, not an OMLi artifact.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional

from omli.context.composer import ComposedContext, compose, context_dir


@dataclass(frozen=True)
class LibraryEntry:
    """One listable context document (metadata only — no full body)."""

    id: str               # the project id (== overlay filename stem)
    title: str            # human label
    parts: tuple[str, ...]  # source files that compose this document
    version: str          # content hash of the composed body (matches compose())
    bytes: int            # size of the composed body

    def to_dict(self) -> dict:
        return {"id": self.id, "title": self.title, "parts": list(self.parts),
                "version": self.version, "bytes": self.bytes}


def _overlay_ids(ctx_dir: Path) -> List[str]:
    """Project ids that have a top-level overlay ``projects/<id>.md``.

    Only ``<id>.md`` counts — sub-documents like ``<id>.system.md`` / ``<id>.srs.md`` (dotted
    stems) and non-markdown siblings (``<id>.roadmap.yaml``) are excluded, and nested dirs
    (``projects/proposals/``, ``projects/ventures/``) are not descended into. Sorted for a
    stable listing.
    """
    proj_dir = ctx_dir / "projects"
    if not proj_dir.exists():
        return []
    ids = []
    for md in proj_dir.glob("*.md"):
        stem = md.name[:-3]  # strip ".md"
        if "." in stem:      # e.g. "my-app.system" -> a sub-document, not the overlay
            continue
        ids.append(stem)
    return sorted(ids)


def list_documents(hub: Optional[Path] = None) -> List[LibraryEntry]:
    """List every hub-composed context document available to open from the floor."""
    ctx = context_dir(hub)
    entries: List[LibraryEntry] = []
    for pid in _overlay_ids(ctx):
        composed = compose(pid, ctx)
        entries.append(LibraryEntry(
            id=pid,
            title=pid,
            parts=composed.parts,
            version=composed.version,
            bytes=len(composed.payload.encode("utf-8")),
        ))
    return entries


class DocumentNotFound(KeyError):
    """The requested context document id has no overlay under context/projects/."""


def read_document(doc_id: str, hub: Optional[Path] = None) -> ComposedContext:
    """Open one hub-composed context document full-text (base + that project's overlay).

    Raises ``DocumentNotFound`` if the id is not a listable document, so the caller can
    return a clean 404 rather than serving base.md for an unknown project.
    """
    ctx = context_dir(hub)
    if doc_id not in _overlay_ids(ctx):
        raise DocumentNotFound(doc_id)
    return compose(doc_id, ctx)
