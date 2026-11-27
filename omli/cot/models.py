"""Immutable chain-of-thought model.

Mirrors omli.mindmap.models / omli.flow.models: frozen dataclasses with symmetric
to_dict/from_dict so a reasoning trace round-trips through JSON storage, the artifact
chain, and the HTTP/SSE layer unchanged.

A trace is a DECISION TREE: every node (except the root) names a ``parent_id``, and
``depth`` is the distance from the root. The page renders it growing downward, one
level per depth.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional

# The reasoning-step vocabulary. Kept small and typed on purpose — a downstream reader
# reconstructs the shape of the reasoning from these. ``question`` is the single root;
# the rest are interior/leaf steps. Mirrors omli.mindmap.models.RELATIONS (a module
# constant, not pack config: the engine's grammar, not a domain knob).
KINDS: tuple[str, ...] = (
    "question",     # the root: what we are reasoning about
    "observation",  # a fact / given the reasoning rests on
    "thought",      # an intermediate inference
    "option",       # a candidate path being weighed
    "decision",     # a choice made among options
    "conclusion",   # a terminal answer for a branch
)

ROOT_KIND = "question"
_KIND_SET = set(KINDS)


@dataclass(frozen=True)
class ThoughtNode:
    """One reasoning step in the tree."""

    id: str
    text: str
    kind: str = "thought"
    parent_id: Optional[str] = None       # None only for the root
    depth: int = 0                         # distance from the root (root = 0)
    status: str = "open"                   # "open" while reasoning, "final" for a leaf
    meta: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "text": self.text,
            "kind": self.kind,
            "parent_id": self.parent_id,
            "depth": self.depth,
            "status": self.status,
            "meta": dict(self.meta),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ThoughtNode":
        kind = str(data.get("kind", "thought"))
        if kind not in _KIND_SET:
            kind = "thought"
        parent = data.get("parent_id")
        return cls(
            id=str(data["id"]),
            text=str(data.get("text", "")),
            kind=kind,
            parent_id=str(parent) if parent is not None else None,
            depth=int(data.get("depth", 0)),
            status=str(data.get("status", "open")),
            meta=dict(data.get("meta") or {}),
        )


@dataclass(frozen=True)
class ThoughtTrace:
    """An immutable chain-of-thought run: the question plus its decision tree."""

    id: str
    question: str
    nodes: tuple[ThoughtNode, ...]
    provider: str = "echo"
    model: str = "stub-local"
    source: str = "offline"          # "model" when the model produced it, else "offline"
    conclusion: str = ""
    created_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "question": self.question,
            "provider": self.provider,
            "model": self.model,
            "source": self.source,
            "conclusion": self.conclusion,
            "created_at": self.created_at,
            "nodes": [n.to_dict() for n in self.nodes],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ThoughtTrace":
        return cls(
            id=str(data["id"]),
            question=str(data.get("question", "")),
            provider=str(data.get("provider", "echo")),
            model=str(data.get("model", "stub-local")),
            source=str(data.get("source", "offline")),
            conclusion=str(data.get("conclusion", "")),
            created_at=str(data.get("created_at", "")),
            nodes=tuple(ThoughtNode.from_dict(n) for n in data.get("nodes", [])),
        )
