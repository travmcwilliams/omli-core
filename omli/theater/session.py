"""Assemble and run a negotiation session from a pack + a goal source + the registry.

Wires the domain-free pieces together: resolve the three participants from the registry
(the pack names them only by ``model_id``), build the Mind, pull a goal from the source,
and run the canonical turn pump (Primitive 3 choreography) until the convergence gate fires
or the round bound is hit. The session's artifact log is the embedding-ready corpus; a
derived context-routing board is built at the end.

``run_chain`` is the Phase-3 path: it runs several sessions back-to-back, feeding each
session's verdict to the next via the goal source, and links the first round of each new
session back to the prior verdict so the whole chain is one connected, lineage-bearing graph.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional

from omli.artifacts.schema import Artifact, succeed
from omli.conversation.driver import run_conversation
from omli.models.provider import ProviderTable, default_provider_table
from omli.models.registry import ModelRegistry
from omli.theater.config import TheaterConfig
from omli.theater.goal import GoalSource
from omli.theater.links import context_board, lineage_edges
from omli.theater.mediator import Mediator
from omli.theater.predicate import converged, latest_convergence
from omli.theater.round import run_round

_AGENT = "Theater"


@dataclass(frozen=True)
class SessionOutcome:
    """The result of one negotiation session."""

    session_id: str
    goal_id: str
    rounds: int
    converged: bool
    stopped_reason: str  # "goal_reached" | "max_rounds" | "interrupted" | "no_goal"
    board_id: Optional[str] = None
    corpus_path: Optional[str] = None


def run_session(
    cfg: TheaterConfig,
    store: Any,
    *,
    registry: ModelRegistry,
    goal_source: GoalSource,
    session_id: str,
    providers: Optional[ProviderTable] = None,
    bus: Any = None,
    persist_board: bool = False,
    seed_predecessor: Optional[Artifact] = None,
    max_rounds: Optional[int] = None,
    context_a: Optional[Any] = None,
    context_b: Optional[Any] = None,
) -> SessionOutcome:
    """Run one negotiation to convergence, the round bound, or a human interrupt.

    ``context_a`` / ``context_b`` are optional per-seat live-retrieval providers passed through
    to each round, grounding a project-bound seat in its own corpus (see ``round.run_round``).
    """
    providers = providers if providers is not None else default_provider_table()
    goal = goal_source.next_goal(store)
    if goal is None:
        return SessionOutcome(session_id, "", 0, False, "no_goal")

    entry_a = registry.get(cfg.model_id("agent_a"))
    entry_b = registry.get(cfg.model_id("agent_b"))
    entry_mind = registry.get(cfg.model_id("mind"))
    reg_ver = registry.metadata.registry_version
    mediator = Mediator.from_block(cfg.participant("mind"), entry_mind, providers, reg_ver)

    def _round(round_index: int, last: Any) -> Artifact:
        prev = last if last is not None else (seed_predecessor if round_index == 0 else None)
        return run_round(
            cfg, store,
            mediator=mediator, agent_a=entry_a, agent_b=entry_b,
            providers=providers, registry_version=reg_ver, goal=goal,
            session_id=session_id, round_index=round_index, last=prev, bus=bus,
            context_a=context_a, context_b=context_b,
        )

    def _reached() -> bool:
        return converged(store, session_id)

    def _on_interrupt(round_index: int, last: Any) -> None:
        anchor = last
        if anchor is None:
            return
        partial = succeed(
            anchor, "OutcomeRecord",
            {
                "session_id": session_id, "status": "interrupted",
                "speaker": "mind", "role": "verdict",
                "content": "(interrupted by human)", "verdict": "(interrupted by human)",
                "goal_id": goal.id, "goal_text": goal.text,
                "stopped_after_round": round_index,
                "convergence": latest_convergence(store, session_id),
            },
            agent=_AGENT, pack_name=cfg.pack_id, pack_version=cfg.pack_version,
        )
        store.write(partial)
        if bus is not None:
            bus.emit("shipped", {"artifact": partial.id, "status": "interrupted"})

    bound = max_rounds if max_rounds is not None else cfg.max_rounds
    outcome = run_conversation(
        _round, _reached, bus=bus, max_rounds=bound,
        on_interrupt=_on_interrupt if cfg.human_interruptible else None,
    )

    board_id = context_board(store, session_id, persist=persist_board, name=f"Theater: {goal.text[:40]}")
    return SessionOutcome(
        session_id=session_id,
        goal_id=goal.id,
        rounds=outcome.rounds,
        converged=outcome.reached,
        stopped_reason=outcome.stopped_reason,
        board_id=board_id,
        corpus_path=str(getattr(store, "_path", "") or "") or None,
    )


def run_chain(
    cfg: TheaterConfig,
    store: Any,
    *,
    registry: ModelRegistry,
    goal_source: GoalSource,
    n_sessions: int,
    session_prefix: str = "chain",
    providers: Optional[ProviderTable] = None,
    bus: Any = None,
    persist_board: bool = False,
    seed_predecessor: Optional[Artifact] = None,
) -> list[SessionOutcome]:
    """Run up to ``n_sessions`` negotiations in sequence, each seeded by the previous verdict.

    The goal source decides whether the chain continues: an ``AgentGoalSource`` yields a goal
    derived from the latest converged outcome, so the chain ends naturally when the prior
    session did not converge (no verdict to build on). Each new session's first round links
    back to the prior verdict, recording the lineage in the store.
    """
    outcomes: list[SessionOutcome] = []
    seed: Optional[Artifact] = seed_predecessor
    for i in range(n_sessions):
        session_id = f"{session_prefix}-{i}"
        result = run_session(
            cfg, store, registry=registry, goal_source=goal_source,
            session_id=session_id, providers=providers, bus=bus,
            persist_board=persist_board, seed_predecessor=seed,
        )
        if result.stopped_reason == "no_goal":
            break
        outcomes.append(result)
        seed = _terminal_outcome(store, session_id)
        if seed is None:  # did not converge -> nothing to seed the next session with
            break
    return outcomes


def _terminal_outcome(store: Any, session_id: str) -> Optional[Artifact]:
    for art in reversed(store.by_kind("OutcomeRecord")):
        if art.payload.get("session_id") == session_id and art.payload.get("status") == "converged":
            return art
    return None


def lineage_board_edges(store: Any) -> int:
    """Count of cross-session lineage edges currently derivable (used by tests/inspection)."""
    return len(lineage_edges(store))
