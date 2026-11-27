"""Project palette source — the projects OMLi knows, for the honeycomb picker.

Each project OMLi has scoped (a hub roadmap under context/projects/*) becomes one hex
cell: a deterministic generative icon, its completion + a health band, and the list of
its capabilities (the roadmap sprints) so the canvas can expand a project into nodes.

Reuses the existing roadmap loader (Primitive 1: the plan-of-record is structured data),
so nothing here hardcodes a project name or restates a roadmap.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Optional

from omli.mindmap.icon import icon_for
from omli.viz.roadmap import load_roadmap

_REPO = Path(__file__).resolve().parents[2]


def _health_band(stats: dict[str, Any], scoped: bool) -> str:
    """A coarse, deterministic health label from roadmap stats (no run-event coupling)."""
    if not scoped:
        return "unscoped"
    pct = stats.get("pct", 0)
    blocked = stats.get("blocked", 0)
    if blocked and pct < 50:
        return "at-risk"
    if pct >= 80:
        return "strong"
    if pct >= 40:
        return "steady"
    return "early"


def _capabilities(roadmap: dict[str, Any]) -> list[dict[str, Any]]:
    """The project's parts the canvas can spawn as nodes — one per roadmap sprint."""
    out: list[dict[str, Any]] = []
    for i, sp in enumerate(roadmap.get("sprints", []) or []):
        reqs = sp.get("requirements", []) or []
        out.append({
            "id": f"sprint-{i}",
            "title": sp.get("name", "Sprint"),
            "status": sp.get("status", "todo"),
            "goal": sp.get("goal", ""),
            "req_count": len(reqs),
        })
    return out


def list_projects(root: Optional[str | Path] = None) -> list[dict[str, Any]]:
    """Every scoped project as a palette cell, sorted by id.

    Each: {id, name, icon, scoped, completion, health, capability_count, total_reqs,
           capabilities:[{id, title, status, goal, req_count}]}.
    """
    base = Path(root) if root is not None else _REPO
    proj_dir = base / "context" / "projects"
    if not proj_dir.exists():
        return []
    ids = sorted({p.name[: -len(".roadmap.yaml")] for p in proj_dir.glob("*.roadmap.yaml")})
    out: list[dict[str, Any]] = []
    for pid in ids:
        roadmap = load_roadmap(pid, hub=base)
        stats = roadmap.get("stats", {})
        scoped = roadmap.get("source") not in (None, "none")
        out.append({
            "id": pid,
            "name": pid.replace("-", " "),
            "icon": icon_for(pid, "goal"),
            "scoped": scoped,
            "completion": stats.get("pct", 0),
            "health": _health_band(stats, scoped),
            "capability_count": stats.get("sprints", 0),
            "total_reqs": stats.get("total", 0),
            "capabilities": _capabilities(roadmap),
        })
    return out
