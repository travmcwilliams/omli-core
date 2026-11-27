"""The turn pump — runs conversation rounds until the goal is reached (or a human stops it).

This is choreography, not orchestration (Primitive 3). The driver holds NO domain logic
and NO workflow-state field: it asks a store-derived predicate "are we done?", and if not,
asks an injected `run_round` callable to perform the next round (which writes its own
artifacts through the normal gated chain). It never decides *what* a round does.

Stopping policy is deliberately the caller's (here, the pack's) choice:

* `max_rounds=None` is truly unbounded — the loop runs until the predicate is satisfied.
  There is no automatic stall guard, so an unreachable goal will loop until interrupted.
  That risk is accepted explicitly by the conversation pack and recorded in its policy.
* The loop is always **human-interruptible**: a KeyboardInterrupt unwinds cleanly, invokes
  the optional `on_interrupt` finalizer (e.g. to write an honest partial OutcomeRecord),
  and returns. The human is the escalation path (Primitive 5) in place of an auto guard.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Optional

# A round runner takes (round_index, last_result) and returns this round's result. It is
# responsible for all artifact writes; the driver only sequences calls.
RunRound = Callable[[int, Any], Any]
# A predicate takes nothing and reads the store it was bound to; True == goal reached.
Reached = Callable[[], bool]


@dataclass(frozen=True)
class ConversationOutcome:
    """Why the pump stopped, and how far it got."""

    rounds: int
    reached: bool
    stopped_reason: str  # "goal_reached" | "interrupted" | "max_rounds"
    last: Any = None


def run_conversation(
    run_round: RunRound,
    reached: Reached,
    *,
    bus=None,
    max_rounds: Optional[int] = None,
    on_interrupt: Optional[Callable[[int, Any], None]] = None,
) -> ConversationOutcome:
    """Pump rounds until `reached()` is true (or `max_rounds`, or a KeyboardInterrupt)."""

    def emit(name: str, **payload: Any) -> None:
        if bus is not None:
            bus.emit(name, payload)

    round_index = 0
    last: Any = None
    while True:
        if reached():
            emit("conversation_done", rounds=round_index, reason="goal_reached")
            return ConversationOutcome(round_index, True, "goal_reached", last)
        if max_rounds is not None and round_index >= max_rounds:
            emit("conversation_done", rounds=round_index, reason="max_rounds")
            return ConversationOutcome(round_index, False, "max_rounds", last)

        emit("conversation_round", round=round_index)
        try:
            last = run_round(round_index, last)
        except KeyboardInterrupt:
            if on_interrupt is not None:
                on_interrupt(round_index, last)
            emit("conversation_interrupted", rounds=round_index)
            return ConversationOutcome(round_index, False, "interrupted", last)
        round_index += 1
