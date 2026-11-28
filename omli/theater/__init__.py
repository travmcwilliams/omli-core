"""Negotiation theater — two LLM agents negotiate, the Mind mediates, every turn is captured.

A *mediated negotiation* layered on the same primitives as the rest of OMLi:

* Pack-driven (Primitive 1): the two agents, the Mind, the goal and the convergence
  thresholds all come from a theater pack. This package holds zero domain strings.
* Gate sandwich (Primitive 2): a deterministic gate runs before each model call, and a
  deterministic convergence gate — never the Mind — decides when the negotiation stops.
* Artifacts are the state machine (Primitives 3 & 4): each round writes the canonical
  chain ``CanonicalInput -> Spec -> DecisionRecord -> WorkResult -> OutcomeRecord`` to an
  append-only ``ArtifactStore``. The Mind frames the round in the Spec; Agent A speaks in
  the DecisionRecord; Agent B speaks in the WorkResult; the verdict is the OutcomeRecord.
  That JSONL log *is* the embedding-ready, turn-primary, hierarchical training corpus.

The captured corpus is graphed, not flat: ``links`` builds a sidecar mindmap of typed
context-routing edges between turns (and, across sessions, goal-lineage edges), so the
data is "related" and ready for an eventual vector-DB transformation.
"""

from omli.theater.config import TheaterConfig, load_theater
from omli.theater.goal import AgentGoalSource, Goal, GoalSource, HumanGoalSource
from omli.theater.session import SessionOutcome, run_session

__all__ = [
    "TheaterConfig",
    "load_theater",
    "Goal",
    "GoalSource",
    "HumanGoalSource",
    "AgentGoalSource",
    "SessionOutcome",
    "run_session",
]
