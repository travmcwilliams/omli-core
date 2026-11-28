"""Immutable flow graph model (design-time only)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class FlowNode:
    id: str
    type: str
    x: float
    y: float
    label: str = ""
    params: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "type": self.type,
            "x": self.x,
            "y": self.y,
            "label": self.label,
            "params": dict(self.params),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> FlowNode:
        return cls(
            id=str(data["id"]),
            type=str(data["type"]),
            x=float(data.get("x", 0)),
            y=float(data.get("y", 0)),
            label=str(data.get("label", "")),
            params=dict(data.get("params") or {}),
        )


@dataclass(frozen=True)
class FlowEdge:
    id: str
    source: str
    target: str
    source_port: str = "out"
    target_port: str = "in"

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "source": self.source,
            "target": self.target,
            "source_port": self.source_port,
            "target_port": self.target_port,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> FlowEdge:
        return cls(
            id=str(data["id"]),
            source=str(data["source"]),
            target=str(data["target"]),
            source_port=str(data.get("source_port", "out")),
            target_port=str(data.get("target_port", "in")),
        )


@dataclass(frozen=True)
class FlowGraph:
    id: str
    name: str
    nodes: tuple[FlowNode, ...]
    edges: tuple[FlowEdge, ...]
    version: int = 1
    notes: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "version": self.version,
            "notes": self.notes,
            "nodes": [n.to_dict() for n in self.nodes],
            "edges": [e.to_dict() for e in self.edges],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> FlowGraph:
        return cls(
            id=str(data["id"]),
            name=str(data.get("name", "Untitled flow")),
            version=int(data.get("version", 1)),
            notes=str(data.get("notes", "")),
            nodes=tuple(FlowNode.from_dict(n) for n in data.get("nodes", [])),
            edges=tuple(FlowEdge.from_dict(e) for e in data.get("edges", [])),
        )