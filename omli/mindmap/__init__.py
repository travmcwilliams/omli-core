"""Mind-map canvas — a design-time ideation board for OMLi.

A blank canvas the user types ideas into. Each idea becomes a node with a
procedurally generated icon. Clicking a node expands it into three related
ideas, drawn from a local model (Ollama) grounded in OMLi's own corpus
(lexical RAG). Distant nodes can be linked with typed relationships. A
finished board exports to a Claude-ready spec/prompt.

Like `omli.flow`, this lives BESIDE the gated artifact chain, not inside it:
it is a design-time tool, so it persists plain JSON under var/ rather than
writing immutable artifacts. The one model call (idea expansion) goes through
the existing model seam and degrades to a deterministic offline expansion when
no model is reachable, so the canvas never hard-fails.
"""

from omli.mindmap.models import (
    CLIP_BOARD,
    MAX_LAYERS_PER_TARGET,
    EDGE_RELATIONS,
    FLOW,
    KINDS,
    RELATION_GLOSS,
    RELATIONS,
    RUNG_KINDS,
    STROKE_MODES,
    MindCover,
    MindEdge,
    MindMap,
    MindNode,
    MindStroke,
    StrokePoint,
)
from omli.mindmap.icon import icon_for

__all__ = [
    "MindCover", "MindEdge", "MindMap", "MindNode", "MindStroke", "StrokePoint",
    "RELATIONS", "RELATION_GLOSS", "EDGE_RELATIONS", "FLOW", "KINDS",
    "RUNG_KINDS", "STROKE_MODES", "CLIP_BOARD", "MAX_LAYERS_PER_TARGET",
    "icon_for",
]
