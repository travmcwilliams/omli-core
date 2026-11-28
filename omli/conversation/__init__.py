"""Conversation — a bounded-by-the-human, choreographed dialogue between two platforms.

A "conversation" here is NOT a chat loop and NOT an orchestrator (Primitive 3). It is a
driver that pumps *rounds*, where each round is one pass through the canonical artifact
chain (CanonicalInput -> Spec -> DecisionRecord -> WorkResult -> OutcomeRecord) — the
exact pipeline the bridge already runs. Successive rounds link back to one another through
provenance, so the whole dialogue is one append-only DAG in the artifact store.

"Is the goal reached?" is answered from the store alone (`predicate.goal_reached`), never
from a status field or agent memory. The driver holds zero domain logic: what a round does
and when the goal is met come from a config pack (Primitive 1).
"""

from __future__ import annotations

from omli.conversation.config import ConversationConfig, load_conversation
from omli.conversation.driver import ConversationOutcome, run_conversation
from omli.conversation.predicate import goal_reached, latest_verification
from omli.conversation.round import run_round
from omli.conversation.series import load_series
from omli.conversation.start import start_conversation
from omli.conversation.verify import verify_series

__all__ = [
    "ConversationConfig",
    "load_conversation",
    "ConversationOutcome",
    "run_conversation",
    "run_round",
    "start_conversation",
    "load_series",
    "goal_reached",
    "latest_verification",
    "verify_series",
]
