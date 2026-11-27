"""Immutable mind-map model (design-time only).

Mirrors omli.flow.models: frozen dataclasses with symmetric to_dict/from_dict
so a board round-trips through JSON storage and the HTTP layer unchanged.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from omli.mindmap.icon import icon_for

# The relationship vocabulary for edges between distant nodes. Kept small and
# typed on purpose — these are the associations a downstream reader (Claude)
# needs to reconstruct intent from a board.
RELATIONS: tuple[str, ...] = (
    "association",   # N:1 / loose data association
    "context",       # B gives background for A
    "dependency",    # A depends on / requires B
    "elaboration",   # B expands a detail of A
    "contradiction", # B tensions / conflicts with A
)

# The RAG-ladder dataflow edge. Kept OUT of RELATIONS on purpose: RELATIONS is
# joined verbatim into the idea-expansion prompts (see expand.py / recommend.py),
# so adding `flow` there would make the recommender suggest `flow` between ideas.
# Edges are validated against the union below; RELATIONS stays exactly the five
# idea relations.
FLOW: str = "flow"
EDGE_RELATIONS: tuple[str, ...] = RELATIONS + (FLOW,)

# Human-readable gloss for every edge relation, promoted from the comments above
# to data so the board payload can serve them (mini-card hovercards render these
# verbatim). Covers all of EDGE_RELATIONS — keep in lockstep when a relation is
# added.
RELATION_GLOSS: dict[str, str] = {
    "association": "N:1 / loose data association",
    "context": "B gives background for A",
    "dependency": "A depends on / requires B",
    "elaboration": "B expands a detail of A",
    "contradiction": "B tensions / conflicts with A",
    FLOW: "RAG-ladder dataflow: A's output feeds B",
}

# Node kinds. `idea` is user-typed, `generated` is a model/RAG suggestion the
# user accepted onto the board, `note` is a free-form custom annotation, `shape`
# is a sized DoDAF/flowchart shape drawn on the canvas, `image` is a pasted or
# dropped picture (its data URL lives in `meta.src`, read by the board interpreter).
# The RUNG_KINDS below are the typed rungs of a RAG pipeline ladder — each binds
# to a real catalog entry (a project corpus for `source`, a registry model for
# `agent`) via `meta`.
RUNG_KINDS: tuple[str, ...] = (
    "source",         # a corpus/database — meta.catalog_ref -> a projects.yaml project
    "context-group",  # a named set of upstream sources
    "retriever",      # meta.params: {k, query} — runs retrieve() over upstream roots
    "reranker",       # deterministic re-score/trim of upstream snippets
    "agent",          # a model — meta.catalog_ref -> a model_registry entry
    "prompt",         # a prompt-template contribution
    "output",         # the terminal artifact of the ladder
)
# `component` is a project part dragged in from the component palette — its
# origin/description ride MindNode.meta ({project, path, rel, kind, description}).
# `file` is any non-image file dropped onto the board (PDF/doc/data/media): its
# name/mime/size/ref + the classified AIMLi entity stamp ride MindNode.meta
# ({name, mime, size, ref, handling, method, text_preview, entity}). See omli.dump.
# `frame` is a Miro-style titled region (walkthrough order on MindNode.order).
KINDS: tuple[str, ...] = (
    "idea", "generated", "note", "text", "shape", "image", "component", "file",
    "frame",
) + RUNG_KINDS

# Ink overlay: paint (additive) and scratch (subtractive punch of an authored
# cover). Lives on the board, not on a node — frames may clip a stroke but the
# canvas itself is a legal surface. CLIP_BOARD is the unclipped / whole-board
# sentinel; any other clip value is a frame id.
STROKE_MODES: tuple[str, ...] = ("paint", "scratch")
CLIP_BOARD: str = "board"
_MAX_STROKE_POINTS = 4000
_MAX_WIDTH = 200.0
# Rainbow-board stacks: many coatings per surface, newest on top. Cap so a
# runaway client cannot bloat a draft.
MAX_LAYERS_PER_TARGET: int = 12
_MAX_LAYERS_PER_TARGET = MAX_LAYERS_PER_TARGET

# Tag hygiene: cap count + length so the board summary the model reads stays bounded,
# and so a runaway client can't bloat a node. Order-preserving, case-insensitive dedup.
_MAX_TAGS = 12
_MAX_TAG_LEN = 40


def clean_tags(raw: Any) -> tuple[str, ...]:
    """Normalize arbitrary tag input into a clean, deduped tuple of short strings."""
    if not raw:
        return ()
    if isinstance(raw, str):
        raw = [raw]
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        tag = str(item).strip()[:_MAX_TAG_LEN].strip()
        if not tag:
            continue
        key = tag.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(tag)
        if len(out) >= _MAX_TAGS:
            break
    return tuple(out)


@dataclass(frozen=True)
class MindNode:
    id: str
    text: str
    x: float
    y: float
    kind: str = "idea"
    glyph: str = ""          # short category word (e.g. "data", "risk", "question")
    icon: dict[str, Any] = field(default_factory=dict)  # deterministic SVG seed, or gallery ref
    shape: str = ""          # geometry for kind="shape" (process, decision, …)
    w: float = 0             # shape box width (world units); 0 for non-shape nodes
    h: float = 0             # shape box height (world units)
    order: int = 0           # walkthrough sequence for kind="frame"; unused otherwise
    meta: dict[str, Any] = field(default_factory=dict)
    # User labels linking the node to context or other applications. Free-form, plus the
    # typed forms "context:<project>" (context/projects/*) and "app:<target>"
    # (packs/bridge_targets.yaml). Kept a tuple so the frozen node stays hashable.
    tags: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        # Normalize tags to a clean tuple even on direct construction (frozen-safe).
        object.__setattr__(self, "tags", clean_tags(self.tags))

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "text": self.text,
            "x": self.x,
            "y": self.y,
            "kind": self.kind,
            "glyph": self.glyph,
            "icon": dict(self.icon),
            "shape": self.shape,
            "w": self.w,
            "h": self.h,
            "order": self.order,
            "meta": dict(self.meta),
            "tags": list(self.tags),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "MindNode":
        text = str(data.get("text", ""))
        glyph = str(data.get("glyph", ""))
        kind = str(data.get("kind", "idea"))
        if kind not in KINDS:
            kind = "idea"
        # Recompute the icon seed from text+glyph if the client did not send one,
        # so the visual is always deterministic and never absent.
        icon = data.get("icon") or icon_for(text, glyph)
        return cls(
            id=str(data["id"]),
            text=text,
            x=float(data.get("x", 0)),
            y=float(data.get("y", 0)),
            kind=kind,
            glyph=glyph,
            icon=dict(icon),
            shape=str(data.get("shape", "")),
            w=float(data.get("w", 0) or 0),
            h=float(data.get("h", 0) or 0),
            order=int(data.get("order", 0) or 0),
            meta=dict(data.get("meta") or {}),
            tags=clean_tags(data.get("tags")),
        )


@dataclass(frozen=True)
class MindEdge:
    id: str
    source: str
    target: str
    relation: str = "association"
    label: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "source": self.source,
            "target": self.target,
            "relation": self.relation,
            "label": self.label,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "MindEdge":
        relation = str(data.get("relation", "association"))
        if relation not in EDGE_RELATIONS:
            relation = "association"
        return cls(
            id=str(data["id"]),
            source=str(data["source"]),
            target=str(data["target"]),
            relation=relation,
            label=str(data.get("label", "")),
        )


def _clamp(val: Any, lo: float, hi: float, default: float) -> float:
    try:
        n = float(val)
    except (TypeError, ValueError):
        return default
    if n != n:  # NaN
        return default
    return max(lo, min(hi, n))


def _clip_of(raw: Any) -> str:
    clip = str(raw or "").strip() or CLIP_BOARD
    return clip[:64]


@dataclass(frozen=True)
class StrokePoint:
    """One world-space sample on an ink stroke. ``p`` is pointer pressure 0..1."""
    x: float
    y: float
    p: float = 1.0

    def to_dict(self) -> dict[str, Any]:
        return {"x": self.x, "y": self.y, "p": self.p}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "StrokePoint":
        return cls(
            x=float(data.get("x", 0) or 0),
            y=float(data.get("y", 0) or 0),
            p=_clamp(data.get("p", 1), 0.0, 1.0, 1.0),
        )


@dataclass(frozen=True)
class MindStroke:
    """A committed paint or scratch stroke. Point arrays are the source of truth."""
    id: str
    mode: str = "paint"
    points: tuple[StrokePoint, ...] = ()
    color: str = "#46b1ff"
    width: float = 12.0
    opacity: float = 1.0
    hardness: float = 0.85
    clip: str = CLIP_BOARD
    layer: str = ""
    t0: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "mode": self.mode,
            "points": [p.to_dict() for p in self.points],
            "color": self.color,
            "width": self.width,
            "opacity": self.opacity,
            "hardness": self.hardness,
            "clip": self.clip,
            "layer": self.layer,
            "t0": self.t0,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "MindStroke | None":
        sid = str(data.get("id") or "").strip()
        if not sid:
            return None
        mode = str(data.get("mode") or "paint")
        if mode not in STROKE_MODES:
            mode = "paint"
        raw_pts = data.get("points") or ()
        pts: list[StrokePoint] = []
        if isinstance(raw_pts, (list, tuple)):
            for item in raw_pts[:_MAX_STROKE_POINTS]:
                if isinstance(item, dict):
                    pts.append(StrokePoint.from_dict(item))
        color = str(data.get("color") or "#46b1ff").strip()[:32] or "#46b1ff"
        return cls(
            id=sid[:64],
            mode=mode,
            points=tuple(pts),
            color=color,
            width=_clamp(data.get("width", 12), 0.5, _MAX_WIDTH, 12.0),
            opacity=_clamp(data.get("opacity", 1), 0.0, 1.0, 1.0),
            hardness=_clamp(data.get("hardness", 0.85), 0.0, 1.0, 0.85),
            clip=_clip_of(data.get("clip")),
            layer=str(data.get("layer") or "").strip()[:64],
            t0=_clamp(data.get("t0", 0), 0.0, 1e16, 0.0),
        )


@dataclass(frozen=True)
class MindCover:
    """One coating in a scratch-off stack. ``target`` is ``board`` or a frame id.

    Several covers may share a target (rainbow-board layers). ``order`` is the
    stack position, lowest first; a new layer is always appended on top.
    Scratch strokes punch only the cover named in ``MindStroke.layer`` (legacy
    strokes with an empty layer punch the oldest cover on their clip).
    The remaining mask is derived, never stored.
    """
    id: str
    target: str = CLIP_BOARD
    fill: str = "#1b2738"
    photo: str = ""
    order: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "target": self.target,
            "fill": self.fill,
            "photo": self.photo,
            "order": self.order,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "MindCover | None":
        cid = str(data.get("id") or "").strip()
        if not cid:
            return None
        fill = str(data.get("fill") or "#1b2738").strip()[:32] or "#1b2738"
        photo = str(data.get("photo") or "")
        # Refuse leftover placeholder / non-url blobs so a board JSON never
        # carries an unbounded mystery string as an image src.
        if photo and not (photo.startswith("data:image/") or photo.startswith("/")
                          or photo.startswith("http://") or photo.startswith("https://")):
            photo = ""
        return cls(
            id=cid[:64],
            target=_clip_of(data.get("target")),
            fill=fill,
            photo=photo[:2_000_000],
            order=int(data.get("order", 0) or 0),
        )


def _parse_strokes(raw: Any) -> tuple[MindStroke, ...]:
    if not isinstance(raw, (list, tuple)):
        return ()
    out: list[MindStroke] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            continue
        stroke = MindStroke.from_dict(item)
        if stroke is None or stroke.id in seen:
            continue
        seen.add(stroke.id)
        out.append(stroke)
    return tuple(out)


def _parse_covers(raw: Any) -> tuple[MindCover, ...]:
    if not isinstance(raw, (list, tuple)):
        return ()
    out: list[MindCover] = []
    seen: set[str] = set()
    per_target: dict[str, int] = {}
    for item in raw:
        if not isinstance(item, dict):
            continue
        cover = MindCover.from_dict(item)
        if cover is None or cover.id in seen:
            continue
        n = per_target.get(cover.target, 0)
        if n >= _MAX_LAYERS_PER_TARGET:
            continue
        per_target[cover.target] = n + 1
        seen.add(cover.id)
        # Missing/zero order → encounter order on that surface (1-based).
        if cover.order <= 0:
            cover = MindCover(
                id=cover.id, target=cover.target, fill=cover.fill,
                photo=cover.photo, order=n + 1,
            )
        out.append(cover)
    return tuple(out)


@dataclass(frozen=True)
class MindMap:
    id: str
    name: str
    nodes: tuple[MindNode, ...]
    edges: tuple[MindEdge, ...]
    version: int = 1
    notes: str = ""
    # Optional registry id of the project this board was auto-generated from
    # (see omli.mindmap.project_map). Empty for hand-built boards. Design-time
    # only — lets the library group/filter boards by their source project.
    project: str = ""
    # Optional anchored canvas background config (design-time / rendering only).
    # Free-form dict owned by the canvas UI: {on, type: pattern|swimlanes|image,
    # pattern, color, opacity, lanes, dir, image}. The graphic is revealed only
    # through shape silhouettes (see warehouse/assets/js/mm-shapes.js). Purely a
    # visual choice — no domain semantics, so it stays an opaque dict here.
    background: dict[str, Any] = field(default_factory=dict)
    # World-space ink overlay. Empty on boards that never painted. Covers are
    # authored (never implied); strokes punch a cover when mode=scratch and
    # clip matches the cover's target.
    strokes: tuple[MindStroke, ...] = ()
    covers: tuple[MindCover, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "version": self.version,
            "notes": self.notes,
            "project": self.project,
            "background": dict(self.background),
            "strokes": [s.to_dict() for s in self.strokes],
            "covers": [c.to_dict() for c in self.covers],
            "nodes": [n.to_dict() for n in self.nodes],
            "edges": [e.to_dict() for e in self.edges],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "MindMap":
        bg = data.get("background")
        return cls(
            id=str(data["id"]),
            name=str(data.get("name", "Untitled map")),
            version=int(data.get("version", 1)),
            notes=str(data.get("notes", "")),
            project=str(data.get("project", "")),
            background=dict(bg) if isinstance(bg, dict) else {},
            strokes=_parse_strokes(data.get("strokes")),
            covers=_parse_covers(data.get("covers")),
            nodes=tuple(MindNode.from_dict(n) for n in data.get("nodes", [])),
            edges=tuple(MindEdge.from_dict(e) for e in data.get("edges", [])),
        )
