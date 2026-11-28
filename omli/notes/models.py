"""Immutable note model — the atomic unit of the OMLi note tool.

An OMLi note is an *atomic, concept-oriented* unit (Matuschak's Evergreen model;
see docs/design/notes-tool-methodology-and-evidence.md): one idea per note, a
distilled ("in your own words") restatement to force generative processing, and
typed links to other notes that reuse the mind-map's edge vocabulary.

Frozen dataclasses with symmetric to_dict/from_dict so a note round-trips through
JSON and its on-disk Markdown+frontmatter form unchanged (mirrors omli.mindmap.models).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

# The typed link vocabulary IS the mind map's — a note link is a mind-map edge, so
# notes and boards share one relationship model (no parallel taxonomy to keep in sync).
from omli.mindmap.models import EDGE_RELATIONS

# Note kinds: a plain atomic note, a dated capture surface, or a Map of Content
# (a curated hub whose body is links to other notes; renders as a board).
NOTE_KINDS: tuple[str, ...] = ("note", "daily", "moc")


@dataclass(frozen=True)
class NoteLink:
    """A typed, directed link from this note to another note (a backlink source)."""

    relation: str          # one of EDGE_RELATIONS
    target: str            # target note id
    label: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"relation": self.relation, "target": self.target, "label": self.label}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "NoteLink":
        relation = str(data.get("relation", "association"))
        if relation not in EDGE_RELATIONS:
            relation = "association"
        return cls(relation=relation, target=str(data.get("target", "")),
                   label=str(data.get("label", "")))


@dataclass(frozen=True)
class Note:
    id: str
    title: str
    body: str = ""
    distill: str = ""                  # generative-processing restatement (own words)
    cue: str = ""                      # optional self-test cue (Cornell-style recall)
    created: str = ""                  # ISO8601
    updated: str = ""                  # ISO8601
    project: str = ""                  # registry project this note is about (optional)
    kind: str = "note"                 # one of NOTE_KINDS
    links: tuple[NoteLink, ...] = ()
    tags: tuple[str, ...] = ()
    spaced_due: str = ""               # ISO date the note is next due to resurface
    entity: dict[str, Any] = field(default_factory=dict)   # AIMLi entity stamp
    meta: dict[str, Any] = field(default_factory=dict)

    # -- serialization ---------------------------------------------------------
    def frontmatter(self) -> dict[str, Any]:
        """Everything except the Markdown body — the YAML block persisted on disk."""
        return {
            "id": self.id,
            "title": self.title,
            "kind": self.kind,
            "project": self.project,
            "created": self.created,
            "updated": self.updated,
            "distill": self.distill,
            "cue": self.cue,
            "spaced_due": self.spaced_due,
            "tags": list(self.tags),
            "links": [lnk.to_dict() for lnk in self.links],
            "entity": dict(self.entity),
            "meta": dict(self.meta),
        }

    def to_dict(self) -> dict[str, Any]:
        d = self.frontmatter()
        d["body"] = self.body
        return d

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Note":
        kind = str(data.get("kind", "note"))
        if kind not in NOTE_KINDS:
            kind = "note"
        links = tuple(
            NoteLink.from_dict(lnk) for lnk in (data.get("links") or []) if isinstance(lnk, dict)
        )
        tags = tuple(str(t) for t in (data.get("tags") or []))
        return cls(
            id=str(data["id"]),
            title=str(data.get("title", "")),
            body=str(data.get("body", "")),
            distill=str(data.get("distill", "")),
            cue=str(data.get("cue", "")),
            created=str(data.get("created", "")),
            updated=str(data.get("updated", "")),
            project=str(data.get("project", "")),
            kind=kind,
            links=links,
            tags=tags,
            spaced_due=str(data.get("spaced_due", "")),
            entity=dict(data.get("entity") or {}),
            meta=dict(data.get("meta") or {}),
        )

    def searchable_text(self) -> str:
        """Title + distill + body + link labels — what the RAG indexes chunk."""
        parts = [self.title, self.distill, self.body]
        parts += [lnk.label for lnk in self.links if lnk.label]
        return "\n".join(p for p in parts if p)
