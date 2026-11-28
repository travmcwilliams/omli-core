"""Prioritize Up-Next pool cards by severity, time-sensitivity, and risk.

A pure scoring rubric over the suggestion cards that ``omli/viz/suggest.py`` emits
(each carries a ``tag`` plus free-text ``title``/``why`` and an optional 1-3
``priority``). Each card gets three 0..3 sub-scores and a 0..100 composite
``total``; the pool sorts by ``total`` descending so the Mind works the most
consequential, most urgent, riskiest items first.

No prior severity/time/risk rubric existed in the repo — this formalizes it. The
tag → base-score table is the backbone; momentum / stale-commit cards scale their
time-sensitivity by how many days the repo has been idle (parsed from the text).
"""

from __future__ import annotations

import re
from typing import Any, Optional

# (severity, time_sensitivity, risk) base per suggestion tag, each on a 0..3 scale.
_TAG_BASE: dict[str, tuple[int, int, int]] = {
    "blocked":  (3, 2, 3),   # stalls everything downstream — top severity + risk
    "plan":     (3, 1, 3),   # no roadmap at all — high severity/risk, not urgent
    "doing":    (2, 2, 1),   # already in flight — finish it
    "sprint":   (2, 2, 1),   # sprint close-out / start next sprint
    "momentum": (1, 3, 2),   # stale repo — urgency scales with idle days
    "todo":     (1, 1, 1),   # fresh open work
    "context":  (1, 1, 2),   # hub-context hygiene — low severity, some risk if unsynced
}
_DEFAULT_BASE = (1, 1, 1)

# Composite weights. Need not sum to 1 — normalized in score().
W_SEVERITY = 0.40
W_TIME = 0.35
W_RISK = 0.25

_DAYS_RE = re.compile(r"(\d+)\s*day")


def _clamp3(v: int) -> int:
    return max(0, min(3, v))


def _stale_days(card: dict[str, Any]) -> Optional[int]:
    """Pull a 'N days' count out of the card text (momentum cards carry one)."""
    for key in ("title", "why"):
        m = _DAYS_RE.search(str(card.get(key, "")))
        if m:
            return int(m.group(1))
    return None


def score(card: dict[str, Any]) -> dict[str, Any]:
    """Return ``{severity, time_sensitivity, risk, total}`` for a suggestion card."""
    tag = str(card.get("tag", "")).lower()
    sev, time_s, risk = _TAG_BASE.get(tag, _DEFAULT_BASE)

    # priority 1 (most urgent in suggest.py) nudges severity up; 3 nudges it down.
    pri = card.get("priority")
    if pri == 1:
        sev += 1
    elif pri == 3:
        sev -= 1

    # stale-repo cards: the longer idle, the more time-sensitive.
    days = _stale_days(card)
    if days is not None:
        if days >= 30:
            time_s = 3
        elif days >= 14:
            time_s = max(time_s, 2)

    sev, time_s, risk = _clamp3(sev), _clamp3(time_s), _clamp3(risk)
    wsum = W_SEVERITY + W_TIME + W_RISK
    composite = (W_SEVERITY * sev + W_TIME * time_s + W_RISK * risk) / (3 * wsum)
    return {"severity": sev, "time_sensitivity": time_s, "risk": risk,
            "total": round(100 * composite)}


def prioritize(cards: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return shallow copies of `cards` with a ``scores`` field, sorted by total desc.

    The sort is stable, so cards with equal totals keep their incoming order
    (which is already priority-ranked by suggest.py).
    """
    scored: list[dict[str, Any]] = []
    for c in cards:
        d = dict(c)
        d["scores"] = score(c)
        scored.append(d)
    scored.sort(key=lambda c: c["scores"]["total"], reverse=True)
    return scored
