"""Assemble a runnable conversation from a pack + two producers.

Wires the three domain-free pieces together: the round-runner (one gated pass), the
store-derived predicate (are we done?), and the turn pump (loop until done / interrupted).
The stopping policy comes entirely from the pack — instance #1 sets it unbounded with no
auto stall guard, so the human interrupt below is the only escalation path (Primitive 5).
"""

from __future__ import annotations

from typing import Optional

from omli.artifacts.schema import Artifact, succeed
from omli.conversation.config import ConversationConfig
from omli.conversation.driver import ConversationOutcome, run_conversation
from omli.conversation.predicate import goal_reached, latest_verification
from omli.conversation.round import Producer, run_round


def start_conversation(
    cfg: ConversationConfig,
    store,
    produce_candidate: Producer,
    produce_reference: Producer,
    *,
    conversation_id: str,
    bus=None,
) -> ConversationOutcome:
    """Run the conversation to completion (goal reached, bound hit, or human interrupt)."""

    state: dict[str, Optional[Artifact]] = {"last": None}

    def _round(round_index: int, last: Optional[Artifact]) -> Artifact:
        work = run_round(
            cfg, store,
            conversation_id=conversation_id, round_index=round_index, last=last,
            produce_candidate=produce_candidate, produce_reference=produce_reference,
            bus=bus,
        )
        state["last"] = work
        return work

    def _reached() -> bool:
        return goal_reached(store, conversation_id)

    def _on_interrupt(round_index: int, last: Optional[Artifact]) -> None:
        # Honest partial close-out: record where the unbounded loop was stopped by hand.
        anchor = last or state["last"]
        if anchor is None:
            return
        partial = succeed(
            anchor, "OutcomeRecord",
            {
                "conversation_id": conversation_id, "status": "interrupted",
                "stopped_after_round": round_index,
                "verification": latest_verification(store, conversation_id),
            },
            agent="Conversation", pack_name=cfg.pack_id, pack_version=cfg.pack_version,
        )
        store.write(partial)
        if bus is not None:
            bus.emit("shipped", {"artifact": partial.id, "status": "interrupted"})

    return run_conversation(
        _round, _reached,
        bus=bus,
        max_rounds=cfg.max_rounds,
        on_interrupt=_on_interrupt if cfg.human_interruptible else None,
    )
