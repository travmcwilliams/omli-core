"""Store-derived predicates — every "are we done?" answer comes from the store (Primitive 3).

The pump asks ``converged`` whether the negotiation has reached a terminal OutcomeRecord;
``latest_convergence`` exposes the most recent round's metrics for the UI and the verdict.
Both are pure reads — no agent memory, no coordinator state.
"""

from __future__ import annotations

from typing import Any, Optional


def converged(store: Any, session_id: str) -> bool:
    """True once a terminal OutcomeRecord with status 'converged' exists for this session."""
    return any(
        a.payload.get("session_id") == session_id and a.payload.get("status") == "converged"
        for a in store.by_kind("OutcomeRecord")
    )


def latest_convergence(store: Any, session_id: str) -> Optional[dict]:
    """The convergence metrics from the most recent round of this session, if any."""
    works = [a for a in store.by_kind("WorkResult") if a.payload.get("session_id") == session_id]
    if not works:
        return None
    metrics = works[-1].payload.get("convergence")
    return dict(metrics) if isinstance(metrics, dict) else None
