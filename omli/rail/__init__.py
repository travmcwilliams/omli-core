"""omli.rail — the generic Rigor Rail chain engine (headless).

One ``run_rail`` call is one traversal of the artifact chain: it walks a pack's ordered
lifecycle stages, gates each with the deterministic ``omli.rigor`` library (Primitive 2),
and records the walk as an append-only, provenance-stamped artifact chain (Primitives 3 &
4). ``replay_state`` reconstructs the accumulated analysis-state from the store alone,
proving the state lives in the chain, not in a status field or a coordinator.

Zero domain strings live here (Primitive 1): stage names come from the pack, facts are a
generic caller-supplied dict.

Public API:
    run_rail(canonical_input, stage_facts, store, *, rules, bus=None) -> RailRun
    replay_state(store, root_id) -> dict
    RailRun(status, root_id, stage_ids, outcome_id, blocked_stage, blocked_violations)
    RAIL_AGENT
"""

from __future__ import annotations

from .chain import RAIL_AGENT, RailRun, replay_state, run_rail

__all__ = [
    "RAIL_AGENT",
    "RailRun",
    "replay_state",
    "run_rail",
]
