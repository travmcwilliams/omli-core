"""Goals — what the two agents negotiate toward, and where that goal comes from.

A goal is supplied by a human now, but the type is designed so an *agent* can emit one
later: ``Goal.origin_kind`` records who proposed it and ``parent_goal_id`` records the
goal it descends from. That makes "agents acting on goals from agents" a config swap
(use ``AgentGoalSource`` instead of ``HumanGoalSource``), not a rewrite — and the lineage
becomes a cross-session context-routing edge (see ``omli.theater.links``).

``GoalSource`` is the seam: ``next_goal(store)`` returns the next goal to run, or None
when the source is exhausted. A human source yields its one configured goal once; an
agent source derives the next goal from the latest converged outcome in the store
(Primitive 3 — the store is the only state it reads).
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from typing import Any, Mapping, Optional, Protocol


def _goal_id(text: str, parent_goal_id: Optional[str]) -> str:
    """A stable id for a goal (no clock/RNG — derived from its content + lineage)."""
    h = hashlib.sha256(f"{parent_goal_id or ''}\x00{text}".encode("utf-8")).hexdigest()
    return "goal-" + h[:16]


@dataclass(frozen=True)
class Goal:
    """An immutable negotiation goal, carrying its provenance and lineage."""

    text: str
    success_criteria: Mapping[str, float] = field(default_factory=dict)
    origin_kind: str = "human"  # "human" | "agent"
    origin_source: str = "human"  # e.g. "pack:<id>" or "session:<id>"
    parent_goal_id: Optional[str] = None
    id: str = ""

    def __post_init__(self) -> None:
        if not self.text.strip():
            raise ValueError("a goal needs non-empty text")
        if not self.id:
            object.__setattr__(self, "id", _goal_id(self.text, self.parent_goal_id))

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "text": self.text,
            "origin_kind": self.origin_kind,
            "origin_source": self.origin_source,
            "parent_goal_id": self.parent_goal_id,
            "success_criteria": dict(self.success_criteria),
        }


class GoalSource(Protocol):
    """Where the next goal comes from. Implementations read only the store (Primitive 3)."""

    def next_goal(self, store: Any) -> Optional[Goal]:
        ...


class HumanGoalSource:
    """A human-supplied goal (from the pack or the CLI). Yields its goal exactly once."""

    def __init__(
        self,
        text: str,
        success_criteria: Mapping[str, float],
        *,
        source: str = "human",
    ) -> None:
        self._goal = Goal(
            text=text,
            success_criteria=dict(success_criteria),
            origin_kind="human",
            origin_source=source,
        )
        self._emitted = False

    def next_goal(self, store: Any) -> Optional[Goal]:
        if self._emitted:
            return None
        self._emitted = True
        return self._goal


class AgentGoalSource:
    """Derive the next goal from the latest converged outcome the store already holds.

    This is the "agents act on goals from agents" path: a prior negotiation's verdict
    (an OutcomeRecord) becomes the seed for the next one, with ``parent_goal_id`` set so
    the lineage is recorded. It reads the store alone and consumes each outcome once, so
    a chain runner can call it per session without re-using a verdict.
    """

    def __init__(
        self,
        success_criteria: Mapping[str, float],
        *,
        source_prefix: str = "session",
    ) -> None:
        self._criteria = dict(success_criteria)
        self._source_prefix = source_prefix
        self._consumed: set[str] = set()

    def next_goal(self, store: Any) -> Optional[Goal]:
        outcome = self._latest_unconsumed_outcome(store)
        if outcome is None:
            return None
        self._consumed.add(outcome.id)
        payload = dict(outcome.payload)
        session_id = str(payload.get("session_id", ""))
        prior_goal_id = payload.get("goal_id")
        summary = str(payload.get("verdict") or payload.get("status") or "").strip()
        prior_goal_text = str(payload.get("goal_text", "")).strip()
        text = (
            f"Continue the negotiation. Prior outcome: {summary}. "
            f"Original objective still stands: {prior_goal_text}"
        ).strip()
        return Goal(
            text=text,
            success_criteria=self._criteria,
            origin_kind="agent",
            origin_source=f"{self._source_prefix}:{session_id}",
            parent_goal_id=prior_goal_id,
        )

    def _latest_unconsumed_outcome(self, store: Any) -> Any:
        outcomes = [
            a
            for a in store.by_kind("OutcomeRecord")
            if a.id not in self._consumed
            and a.payload.get("status") == "converged"
        ]
        return outcomes[-1] if outcomes else None
