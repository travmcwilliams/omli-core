"""Sprint lifecycle tracking — the thin state layer on top of the roadmap plan.

The plan-of-record stays the hub roadmap YAML (`context/projects/<proj>.roadmap.yaml`,
read by `omli.viz.roadmap`). This package adds only what the roadmap can't express: the
*lifecycle* of a sprint (planned -> active -> done -> retro) as an append-only event log,
plus a board view that composes the roadmap's requirements with that phase.

Append-only (Primitive 4): phase changes are events, never edits. Registry-driven
(Primitive 1): projects are named only by the registry, never hardcoded here.
"""

from __future__ import annotations

from omli.sprints.store import PHASES, SprintPhase, SprintStore, board_view

__all__ = ["PHASES", "SprintPhase", "SprintStore", "board_view"]
