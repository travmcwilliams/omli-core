"""Tag Suggest Gate — the deterministic auto-apply / ask / drop router (Primitive 2).

The gate, never a model, decides what happens to a tag suggestion. Scoring is a
reproducible hint-overlap rule; an LLM may contribute a score through
``extra_scores`` (the model as *scorer*), but routing compares confidence to the
tag's own declared thresholds (registry data) and picks exactly one action:

- ``auto``  — confidence ≥ ``auto_apply.confidence_threshold``: stamp the
  already-approved tag on the item (a gate decision on an item, not a vocabulary
  change — needs no per-instance approval).
- ``ask``   — in ``[ask_below, threshold)``: queue for the human. A tag with no
  ``auto_apply`` policy can only ever reach this action — no policy, no autonomy.
- ``drop``  — below ``ask_below`` (or no signal): silently nothing.

Only ``active`` tags whose ``applies_to`` covers the item kind participate. The
registry is read-only here; learning (proposing new hints/thresholds) is the
Reflector's, and promotion a human's (Primitive 5).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping, Optional, Tuple

from omli.tags.schema import Tag, TagRegistry

# Confidence formula: matched hints / min(len(hints), _SATURATION) — a tag with many
# hints shouldn't need them all; four independent hint matches saturate confidence.
_SATURATION = 4

# A tag without an auto_apply policy still asks when there's real signal.
_DEFAULT_ASK_FLOOR = 0.25

ACTIONS = ("auto", "ask", "drop")


@dataclass(frozen=True)
class TagDecision:
    """One routed suggestion: what tag, how confident, and what the gate decided."""

    tag_id: str
    confidence: float
    action: str


def hint_confidence(text: str, tag: Tag) -> float:
    """Deterministic overlap score in [0, 1]: matched hints over a saturating base."""
    hay = (text or "").lower()
    if not hay or not tag.match_hints:
        return 0.0
    matched = sum(1 for h in tag.match_hints if h and h.lower() in hay)
    base = max(1, min(len(tag.match_hints), _SATURATION))
    return min(1.0, matched / base)


def route(tag: Tag, confidence: float) -> str:
    """The three-way decision, from the tag's own declared policy."""
    if tag.auto_apply is None:
        return "ask" if confidence >= _DEFAULT_ASK_FLOOR else "drop"
    if confidence >= tag.auto_apply.confidence_threshold:
        return "auto"
    if confidence >= tag.auto_apply.ask_below:
        return "ask"
    return "drop"


def context_scores(context: str, registry: TagRegistry) -> dict[str, float]:
    """Rank-only scores for approved tags, from retrieval NEIGHBOR text.

    ``context`` is the concatenated titles/snippets of items retrieval found near the
    one being tagged — text that often literally contains the tag_ids humans already
    approved on those neighbors. Retrieval may only RANK tags that already exist in
    the registry (Primitive 5): every score is capped strictly below the tag's own
    auto-apply threshold, so neighbor evidence can lift a tag into the *ask* band and
    order the suggestion seed, but can never auto-stamp an item off someone else's
    text — and it can never introduce a tag the registry doesn't hold, because only
    registry tags are scored at all.
    """
    hay = (context or "").lower()
    if not hay:
        return {}
    out: dict[str, float] = {}
    for tag in registry.tags.values():
        if tag.status != "active":
            continue
        score = hint_confidence(hay, tag)
        if tag.tag_id.lower() in hay:      # a neighbor is already tagged with it
            score = max(score, 0.75)
        if score <= 0.0:
            continue
        cap = (tag.auto_apply.confidence_threshold - 0.01) if tag.auto_apply else 0.5
        out[tag.tag_id] = round(min(score, max(cap, 0.0)), 4)
    return out


def suggest_tags(
    text: str,
    registry: TagRegistry,
    *,
    item_kind: Optional[str] = None,
    extra_scores: Optional[Mapping[str, float]] = None,
) -> Tuple[TagDecision, ...]:
    """Route every eligible tag for one item's text. Drops are omitted from the result.

    ``extra_scores`` lets a model (or any scorer) raise a tag's confidence; scores
    merge by max so a model can never *suppress* a deterministic hint match — and the
    gate still owns the action.
    """
    extra = extra_scores or {}
    decisions = []
    for tag in registry.tags.values():
        if tag.status != "active":
            continue
        if item_kind is not None and item_kind not in tag.applies_to:
            continue
        confidence = max(hint_confidence(text, tag), float(extra.get(tag.tag_id, 0.0)))
        action = route(tag, confidence)
        if action == "drop":
            continue
        decisions.append(TagDecision(tag.tag_id, round(confidence, 4), action))
    decisions.sort(key=lambda d: d.confidence, reverse=True)
    return tuple(decisions)
