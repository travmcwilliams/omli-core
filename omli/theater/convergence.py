"""The convergence gate — a deterministic, pack-thresholded stop signal (Primitive 2).

The Mind frames and negotiates, but it is *never* the last decision-maker on whether the
negotiation is done. This module is the cheap rule that decides: it measures lexical
agreement between the two agents' most recent turns and, once enough rounds have passed
and agreement clears the pack's floor, reports ``converged``. Stdlib only, no model call.

The metric is deliberately simple and swappable (the agreement floor and minimum-round
count are pack data). It also exposes ``disagreement`` so the link layer can type an
edge between two turns as a contradiction when the agents are far apart.
"""

from __future__ import annotations

import re
from typing import Any, Mapping, Sequence

_WORD = re.compile(r"[a-zA-Z][a-zA-Z0-9_]{2,}")
_STOP = {
    "the", "and", "for", "with", "that", "this", "from", "are", "was", "not",
    "but", "you", "your", "all", "can", "has", "have", "its", "into", "over",
    "per", "via", "out", "use", "any", "one", "two", "new", "would", "will",
    "should", "could", "than", "then", "them", "they", "their", "what", "which",
}


def tokens(text: str) -> set[str]:
    """Lowercased content tokens (stopwords dropped) — the unit of lexical agreement."""
    return {w.lower() for w in _WORD.findall(text or "") if w.lower() not in _STOP}


def agreement(a: str, b: str) -> float:
    """Jaccard overlap of the content tokens of two turns, in [0, 1]."""
    ta, tb = tokens(a), tokens(b)
    if not ta or not tb:
        return 0.0
    inter = len(ta & tb)
    union = len(ta | tb)
    return inter / union if union else 0.0


def assess_convergence(
    last_a: str,
    last_b: str,
    *,
    n_rounds: int,
    thresholds: Mapping[str, float],
) -> dict[str, Any]:
    """Decide whether the negotiation has converged, from the latest A/B turns.

    ``thresholds`` (pack data): ``min_rounds`` (default 1) and ``min_agreement`` (default
    0.0 — agreement is reported but not required, so a fixed-length run still terminates
    cleanly on ``max_rounds``).
    """
    min_rounds = int(thresholds.get("min_rounds", 1))
    min_agreement = float(thresholds.get("min_agreement", 0.0))
    score = round(agreement(last_a, last_b), 4)
    converged = n_rounds >= min_rounds and score >= min_agreement
    return {
        "converged": converged,
        "agreement": score,
        "disagreement": round(1.0 - score, 4),
        "n_rounds": n_rounds,
        "min_rounds": min_rounds,
        "min_agreement": min_agreement,
    }


def trend(scores: Sequence[float]) -> float:
    """Net change in agreement across a run (>0 = converging, <0 = diverging)."""
    if len(scores) < 2:
        return 0.0
    return round(scores[-1] - scores[0], 4)
