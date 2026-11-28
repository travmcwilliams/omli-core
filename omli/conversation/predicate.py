"""Store-derived stop condition (Primitive 3).

"Is the conversation's goal reached?" must be answerable from the artifact store alone —
not a status field, not the driver's memory. Each round stamps its verification metrics
into a WorkResult payload under `conversation_id`; the goal is reached when the latest such
WorkResult reports `verified: true`. Nothing here mutates anything; it is a pure read.
"""

from __future__ import annotations

from typing import Any, Optional


def _rounds(store, conversation_id: str) -> "list[Any]":
    """WorkResults belonging to this conversation, in store (append) order."""
    return [
        a
        for a in store.by_kind("WorkResult")
        if a.payload.get("conversation_id") == conversation_id
        and isinstance(a.payload.get("verification"), dict)
    ]


def latest_verification(store, conversation_id: str) -> "Optional[dict[str, Any]]":
    """The most recent round's verification metrics, or None if no round has produced any."""
    rounds = _rounds(store, conversation_id)
    if not rounds:
        return None
    return dict(rounds[-1].payload["verification"])


def goal_reached(store, conversation_id: str) -> bool:
    """True iff the latest round in this conversation verified successfully.

    The verification gate (`verify_series`) has already applied the pack's thresholds and
    written its boolean verdict into the payload, so this stays a thresholds-free read.
    """
    latest = latest_verification(store, conversation_id)
    return bool(latest and latest.get("verified") is True)
